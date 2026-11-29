"""The Apify-backed renderer for Robust Read: a rendered page is judged with Web Read's own rules
(extraction, bot-check detection, minimum text, size cap), and anything it can't deliver is an
uncharged refusal that never retries around a bot wall."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import httpx
import pytest

pytest.importorskip("x402")

ROOT = Path(__file__).resolve().parents[3]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


svc = sys.modules.get("web_read_service") or _load(
    "web_read_service", ROOT / "hosted" / "web_read" / "service.py"
)
ar = _load("web_read_apify_renderer", ROOT / "hosted" / "web_read" / "apify_renderer.py")

ARTICLE = ("<html><head><title>Changelog</title></head><body><main><h1>Changelog</h1>"
           + "".join(f"<p>Release {i}: we shipped faster sync, better search and fixes.</p>"
                     for i in range(40))
           + "</main></body></html>")  # fmt: skip
CLOUDFLARE = ("<html><head><title>Just a moment...</title></head><body><script>"
              "window._cf_chl_opt = {cvId: '3'};</script></body></html>")  # fmt: skip


def renderer(rows=None, status=200, calls=None, **kw):
    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request)
        if status != 200:
            return httpx.Response(status, json={"error": {"type": "x"}})
        return httpx.Response(201, json=rows if rows is not None else [])

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return ar.ApifyRenderer(svc, "apify_api_TEST", "dJCGnyIPaa6Uf8wXJ", client=client, **kw)


def run(r, url="https://linear.app/changelog"):
    return asyncio.run(r(url))


def page(**kw):
    return {"url": "https://linear.app/changelog", "final_url": "https://linear.app/changelog",
            "status": 200, "title": "Changelog", "html": ARTICLE, "html_bytes": len(ARTICLE),
            "html_truncated": False, **kw}  # fmt: skip


def test_a_rendered_page_becomes_a_web_read_row():
    calls: list[httpx.Request] = []
    status, row = run(renderer([page()], calls=calls))
    assert status == 200
    assert "Release 0" in row["content_markdown"]
    assert row["word_count"] > 100 and row["complete"] is True and "truncated_at" not in row
    for key in ("url", "final_url", "title", "content_sha256", "fetched_at", "metadata", "bytes"):
        assert key in row
    req = calls[0]
    assert req.url.path == "/v2/acts/dJCGnyIPaa6Uf8wXJ/run-sync-get-dataset-items"
    assert req.headers["authorization"] == "Bearer apify_api_TEST"
    assert "token" not in str(req.url)  # never in the URL
    assert json.loads(req.content)["url"] == "https://linear.app/changelog"


def test_long_pages_are_capped_and_marked_incomplete():
    status, row = run(renderer([page()], max_chars=500))
    assert status == 200 and len(row["content_markdown"]) == 500
    assert row["complete"] is False and row["truncated_at"] == 500
    status, row = run(renderer([page(html_truncated=True)]))
    assert status == 200 and row["complete"] is False  # the Actor cut the HTML


def test_bot_walls_and_errors_are_refused_never_retried():
    calls: list[httpx.Request] = []
    status, row = run(renderer([page(status=403, html=CLOUDFLARE, title="Just a moment...")],
                               calls=calls))  # fmt: skip
    assert status == 422 and row["error"] == "bot_check" and row["charged"] is False
    assert len(calls) == 1  # one attempt, no retry
    status, row = run(renderer([page(status=200, html=CLOUDFLARE)]))
    assert status == 422 and row["error"] == "bot_check"
    status, row = run(renderer([page(status=404, html="<p>gone</p>")]))
    assert status == 422 and row["error"] == "upstream_status"
    status, row = run(renderer([page(html="<html><body><p>Hi</p></body></html>")]))
    assert status == 422 and row["error"] == "no_readable_content"


def test_address_refusals_and_renderer_outages():
    status, row = run(renderer([{"url": "http://10.0.0.1/", "error": "non_public_address"}]))
    assert status == 422 and row["error"] == "non_public_address"
    status, row = run(renderer([{"url": "x", "error": "render_failed", "detail": "Timeout"}]))
    assert status == 502 and row["error"] == "render_failed"
    assert run(renderer(status=500))[1]["error"] == "renderer_unavailable"
    assert run(renderer([]))[1]["error"] == "renderer_unavailable"


def test_off_unless_both_settings_are_present():
    assert ar.from_env(svc, {}) is None
    assert ar.from_env(svc, {"READ_RENDERER_APIFY_TOKEN": "t"}) is None
    r = ar.from_env(svc, {"READ_RENDERER_APIFY_TOKEN": "t", "READ_RENDERER_ACTOR": "a",
                          "READ_RENDERER_MAX_CHARS": "1000"})  # fmt: skip
    assert r is not None and r.max_chars == 1000
    with pytest.raises(ValueError):
        ar.ApifyRenderer(svc, "", "a")
