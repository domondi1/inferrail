"""Firecrawl's scrape endpoints on the origin (POST /v1/scrape, /v2/scrape, and the same under
/read), for code written against a Firecrawl client: its api_url pointed here, an Inferrail
workspace key as its API key. What must hold:
- each call becomes exactly one keyed Web Read ({"url", "formats": ["markdown"]} on
  /read/credits/v1/page) with the caller's own headers: no other way to be charged;
- Firecrawl's other options are ignored; any format but markdown is refused before anything is
  read or charged;
- errors keep the route's own fields and add Firecrawl's success: false and a readable error;
- the routes exist only when Web Read's credits rail does (a key is the only way to pay here).
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("x402")
pytest.importorskip("eth_account")

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_one_dollar_bundle import build as build  # noqa: E402,F401  (a fixture)


def _cohost():
    return sys.modules["budget_gateway_cohost"]


class _Inner:
    """Stands in for the app: records what it was asked, answers with a fixed response."""

    def __init__(self, status: int, payload: dict) -> None:
        self.status, self.payload, self.calls = status, payload, []

    async def __call__(self, scope, receive, send):
        body = (await receive())["body"]
        self.calls.append((scope["path"], dict(scope["headers"]), json.loads(body)))
        out = json.dumps(self.payload).encode()
        await send({"type": "http.response.start", "status": self.status,
                    "headers": [(b"content-type", b"application/json"),
                                (b"x-inferrail-recovered", b"1")]})  # fmt: skip
        await send({"type": "http.response.body", "body": out})


def _call(app, body: bytes, method: str = "POST", auth: bytes = b"Bearer irw_k"):
    sent: list = []
    got = iter([{"type": "http.request", "body": body, "more_body": False}])

    async def receive():
        return next(got)

    async def send(m):
        sent.append(m)

    length = str(len(body)).encode()
    scope = {"type": "http", "method": method, "path": "/v2/scrape", "raw_path": b"/v2/scrape",
             "query_string": b"",
             "headers": [(b"authorization", auth), (b"content-length", length)]}  # fmt: skip
    asyncio.run(app(scope, receive, send))
    start = sent[0]
    return start["status"], dict(start["headers"]), json.loads(sent[1]["body"])


SDK_V2 = {"url": "https://example.com/", "onlyMainContent": True, "removeBase64Images": True,
          "fastMode": False, "blockAds": True, "storeInCache": True, "maxAge": 14400000,
          "formats": ["markdown"], "mobile": False, "origin": "python-sdk@4.63.0"}  # fmt: skip


def test_a_scrape_is_one_keyed_web_read_in_firecrawls_shape(build):  # noqa: F811
    build("load")
    ok = {"success": True, "data": {"markdown": "# Hi", "metadata": {"title": "T"}}}
    inner = _Inner(200, ok)
    status, headers, out = _call(_cohost()._FirecrawlScrape(inner), json.dumps(SDK_V2).encode())
    assert status == 200 and out == ok
    assert headers[b"x-inferrail-recovered"] == b"1"  # the route's own headers pass through
    ((path, sent_headers, body),) = inner.calls
    assert path == "/read/credits/v1/page"
    assert body == {"url": "https://example.com/", "formats": ["markdown"]}  # options dropped
    assert sent_headers[b"authorization"] == b"Bearer irw_k"
    assert sent_headers[b"content-length"] == str(len(json.dumps(body))).encode()


def test_without_formats_the_answer_is_still_firecrawls_shape(build):  # noqa: F811
    build("load")
    inner = _Inner(200, {"success": True, "data": {"markdown": "x"}})
    _call(_cohost()._FirecrawlScrape(inner), b'{"url": "https://example.com/"}')
    assert inner.calls[0][2]["formats"] == ["markdown"]


@pytest.mark.parametrize("formats", [["html"], ["markdown", "screenshot"], "markdown", [{"t": 1}]])
def test_other_formats_are_refused_before_anything_is_read(build, formats):  # noqa: F811
    build("load")
    inner = _Inner(200, {})
    status, _, out = _call(_cohost()._FirecrawlScrape(inner),
                           json.dumps({"url": "https://example.com/", "formats": formats}).encode())
    assert status == 400 and out["success"] is False and out["charged"] is False
    assert not inner.calls


@pytest.mark.parametrize("body", [b"", b"not json", b'{"url": 7}', b"[]"])
def test_a_request_without_a_url_is_refused_before_anything_is_read(build, body):  # noqa: F811
    build("load")
    inner = _Inner(200, {})
    status, _, out = _call(_cohost()._FirecrawlScrape(inner), body)
    assert status == 400 and out["success"] is False and not inner.calls


def test_errors_keep_their_fields_and_say_success_false(build):  # noqa: F811
    build("load")
    refused = {"error": "upstream_status", "detail": "the site answered 404", "charged": False}
    status, _, out = _call(_cohost()._FirecrawlScrape(_Inner(422, refused)),
                           b'{"url": "https://example.com/x"}')  # fmt: skip
    assert status == 422 and out["success"] is False
    assert out["error"] == "the site answered 404" and out["code"] == "upstream_status"
    assert out["charged"] is False and out["detail"] == "the site answered 404"


def test_only_post(build):  # noqa: F811
    build("load")
    status, _, out = _call(_cohost()._FirecrawlScrape(_Inner(200, {})), b"", method="GET")
    assert status == 405 and out["success"] is False


@pytest.mark.parametrize("path", ["/v1/scrape", "/v2/scrape", "/read/v1/scrape", "/read/v2/scrape"])
def test_on_the_origin_a_scrape_without_a_key_costs_nothing_and_says_how(build, path):  # noqa: F811
    app = build("keyless", READ_CREDITS="1")
    with TestClient(app) as c:
        r = c.post(path, json=SDK_V2)
    assert r.status_code == 401, r.text
    out = r.json()
    assert out["success"] is False and out["charged"] is False
    assert out["code"] == "workspace_key_required" and "Bearer irw_" in out["error"]


def test_no_credits_rail_no_scrape_routes(build, monkeypatch):  # noqa: F811
    monkeypatch.setenv("READ_CREDITS", "0")
    app = build("nocredits")
    with TestClient(app) as c:
        assert c.post("/v2/scrape", json=SDK_V2).status_code in (404, 405)


def test_the_origin_guide_names_the_firecrawl_endpoints_only_with_credits(build, monkeypatch):  # noqa: F811
    with TestClient(build("guide", READ_CREDITS="1")) as c:
        assert "/v2/scrape" in c.get("/llms.txt").text
    monkeypatch.setenv("READ_CREDITS", "0")
    with TestClient(build("noguide")) as c:
        assert "/v2/scrape" not in c.get("/llms.txt").text


def test_a_request_over_64_kib_is_refused_before_anything_is_read(build):  # noqa: F811
    build("load")
    inner = _Inner(200, {})
    big = json.dumps({"url": "https://example.com/", "pad": "x" * 70_000}).encode()
    status, _, out = _call(_cohost()._FirecrawlScrape(inner), big)
    assert status == 413 and out["success"] is False and not inner.calls


def test_the_callers_request_id_is_kept_and_max_age_zero_asks_for_a_fresh_read(build):  # noqa: F811
    build("load")
    inner = _Inner(200, {"success": True})
    app = _cohost()._FirecrawlScrape(inner)
    _call(app, b'{"url": "https://example.com/", "request_id": "job-1"}')
    _call(app, b'{"url": "https://example.com/", "maxAge": 0}')
    _call(app, b'{"url": "https://example.com/", "maxAge": 0}')
    _call(app, b'{"url": "https://example.com/", "maxAge": 14400000}')
    ids = [body.get("request_id") for _, _, body in inner.calls]
    assert ids[0] == "job-1"
    assert ids[1].startswith("fresh-") and ids[2].startswith("fresh-") and ids[1] != ids[2]
    assert ids[3] is None  # a cached copy is fine: the stored result of an earlier scrape


def test_a_validation_error_reads_as_text_and_a_conflict_says_what_to_do(build):  # noqa: F811
    build("load")
    invalid = {"detail": [{"msg": "Input should be a valid URL", "loc": ["body", "url"]}]}
    _, _, out = _call(_cohost()._FirecrawlScrape(_Inner(422, invalid)), b'{"url": "x"}')
    assert out["error"] == "Input should be a valid URL"
    busy = {"error": "in_progress", "detail": "this request is being delivered"}
    status, _, out = _call(_cohost()._FirecrawlScrape(_Inner(409, busy)), b'{"url": "x"}')
    assert status == 409 and "maxAge: 0" in out["error"] and out["code"] == "in_progress"


def test_an_internal_error_still_answers_in_firecrawls_shape(build):  # noqa: F811
    build("load")

    async def broken(scope, receive, send):
        raise RuntimeError("boom")

    status, _, out = _call(_cohost()._FirecrawlScrape(broken), b'{"url": "https://e.com/"}')
    assert status == 500 and out == {"success": False, "error": "internal error"}
