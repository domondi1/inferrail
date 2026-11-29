"""Inferrail Robust Read: the cheapest legitimate method that returns a source's content, with the
method reported. Official interfaces have fixed hosts; policy refusals are never escalated;
every refusal is free; Web Read is unchanged."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

pytest.importorskip("x402")

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _x402_fake_facilitator import (  # noqa: E402
    FakeFacilitator,
    decode_payment_required,
    sign_payment,
)

PAY_TO = "0x" + "7" * 40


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
robust = _load("web_read_robust", ROOT / "hosted" / "web_read" / "robust.py")

ARTICLE = ("<html><head><title>T</title></head><body><main><p>" + "word " * 60
           + "</p></main></body></html>")
SPA = ("<html><head><script type='application/ld+json'>"
       + json.dumps({"@type": "NewsArticle", "headline": "Embedded",
                     "articleBody": "text " * 120}) + "</script></head><body><div id=root></div>"
       "</body></html>")  # fmt: skip
NPM_DOC = {"name": "zod", "version": "4.1.0", "description": "Schema validation",
           "license": "MIT", "homepage": "https://zod.dev", "keywords": ["schema"],
           "repository": {"url": "git+https://github.com/colinhacks/zod.git"},
           "dependencies": {}}  # fmt: skip
SE_Q = {"items": [{"title": "What does yield do?", "body": "<p>Question body</p>",
                   "link": "https://stackoverflow.com/q/231767", "answer_count": 1}]}  # fmt: skip
SE_A = {"items": [{"body": "<p>Answer body</p>", "score": 42, "is_accepted": True}]}


class Reader:
    """Web Read's reader stand-in: serves fixed HTML or refuses with a code."""

    def __init__(self, html=ARTICLE, refuse=None):
        self.html, self.refuse, self.urls = html, refuse, []

    async def fetch(self, url):
        self.urls.append(url)
        if self.refuse:
            raise svc.fetch.Refused(self.refuse, "nope")
        return SimpleNamespace(final_url=url, body=self.html.encode(), encoding="utf-8",
                               content_type="text/html")  # fmt: skip


def api(seen, routes=None, status=200):
    routes = routes or {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        for prefix, body in routes.items():
            if str(request.url).startswith(prefix):
                return httpx.Response(status, json=body)
        return httpx.Response(404, json={})

    return httpx.MockTransport(handler)


def adapters(seen, routes=None, status=200, key=None):
    return robust.Adapters("InferrailReader/test", transport=api(seen, routes, status),
                           stackexchange_key=key,
                           html_to_markdown=svc.extract.html_to_markdown)  # fmt: skip


async def _read(url, reader, a, renderer=None):
    events = []
    status, row = await robust.robust_read(svc, reader, a, url, lambda k, c: events.append((k, c)),
                                           renderer)  # fmt: skip
    return status, row, events


# -- parsing: buyer input never chooses a host -----------------------------------------------------


@pytest.mark.parametrize("url,name", [
    ("https://www.npmjs.com/package/zod", "zod"),
    ("https://npmjs.com/package/@types/node/v/20.0.0", "@types/node"),
    ("https://www.npmjs.com/package/Zod", "zod"),
    ("https://www.npmjs.com/package/..", None),
    ("https://www.npmjs.com/package/a%2F..%2Fb", None),
    ("https://www.npmjs.com/package/x@evil.example", None),
    ("https://npmjs.com.evil.example/package/zod", None),
    ("https://example.com/package/zod", None),
])  # fmt: skip
def test_npm_names_are_validated(url, name):
    assert robust.npm_package(url) == name


@pytest.mark.parametrize("url,found", [
    ("https://stackoverflow.com/questions/231767/what-does-yield-do", ("stackoverflow", 231767)),
    ("https://superuser.com/q/12", ("superuser", 12)),
    ("https://unix.stackexchange.com/questions/5/x", ("unix", 5)),
    ("https://stackoverflow.com/users/1/x", None),
    ("https://stackoverflow.com.evil.example/questions/1", None),
    ("https://evil.example/questions/1", None),
])  # fmt: skip
def test_stack_exchange_questions_are_validated(url, found):
    assert robust.se_question(url) == found


# -- escalation order ------------------------------------------------------------------------


async def test_npm_uses_the_registry_and_never_the_blocked_page():
    seen, reader = [], Reader(refuse="upstream_status")
    a = adapters(seen, {"https://registry.npmjs.org/zod/latest": NPM_DOC})
    status, row, _ = await _read("https://www.npmjs.com/package/zod", reader, a)
    assert status == 200 and row["method"] == "official_api" and row["complete"] is False
    assert "Schema validation" in row["content_markdown"] and "MIT" in row["content_markdown"]
    assert row["source"]["api"] == "registry.npmjs.org"
    assert reader.urls == [] and {u.host for u in seen} == {"registry.npmjs.org"}


async def test_stack_overflow_keeps_the_licence_and_attribution():
    seen = []
    a = adapters(seen, {"https://api.stackexchange.com/2.3/questions/231767/answers": SE_A,
                        "https://api.stackexchange.com/2.3/questions/231767?": SE_Q})
    url = "https://stackoverflow.com/questions/231767/what-does-yield-do"
    status, row, _ = await _read(url, Reader(refuse="upstream_status"), a)
    assert status == 200 and row["method"] == "official_api" and row["complete"] is True
    md = row["content_markdown"]
    assert "Question body" in md and "Accepted answer" in md
    assert row["source"]["license"] == "CC BY-SA 4.0"
    assert "stackoverflow.com/q/231767" in row["source"]["attribution"]
    assert {u.host for u in seen} == {"api.stackexchange.com"}


async def test_an_api_failure_falls_back_to_the_reader():
    seen = []
    a = adapters(seen, {}, status=503)
    reader = Reader()
    status, row, events = await _read("https://www.npmjs.com/package/zod", reader, a)
    assert status == 200 and row["method"] == "http" and row["complete"] is True
    assert reader.urls and ("robust", "official_api_failed") in events


async def test_an_ordinary_page_is_a_plain_read():
    status, row, _ = await _read("https://news.example/a", Reader(), adapters([]))
    assert status == 200 and row["method"] == "http" and row["source"] is None


async def test_embedded_article_text_rescues_a_javascript_only_page():
    status, row, _ = await _read("https://spa.example/a", Reader(html=SPA), adapters([]))
    assert status == 200 and row["method"] == "embedded_jsonld" and row["complete"] is False
    assert row["title"] == "Embedded" and row["word_count"] >= robust.EMBEDDED_MIN_WORDS


async def test_thin_embedded_text_is_not_sold():
    thin = SPA.replace("text " * 120, "short")
    status, row, _ = await _read("https://spa.example/a", Reader(html=thin), adapters([]))
    assert status == 422 and row["error"] == "no_readable_content"


@pytest.mark.parametrize("code", sorted(robust.POLICY_REFUSALS - {"invalid_request"}))
async def test_policy_refusals_are_never_escalated(code):
    calls = []

    async def renderer(url):
        calls.append(url)
        return 200, {"content_markdown": "x"}

    status, row, _ = await _read("https://a.example/", Reader(refuse=code), adapters([]), renderer)
    assert status in (422, 502) and row["error"] == code and calls == []


async def test_a_configured_renderer_is_the_last_resort():
    async def renderer(url):
        return 200, robust._row(url, url, "R", "rendered " * 50, "render", True, None, 10)

    status, row, _ = await _read("https://spa.example/b", Reader(refuse="upstream_status"),
                                 adapters([]), renderer)  # fmt: skip
    assert status == 200 and row["method"] == "render"


async def test_unkeyed_stack_exchange_use_stays_inside_the_daily_allowance():
    seen = []
    a = adapters(seen, {"https://api.stackexchange.com/2.3/questions/1/answers": SE_A,
                        "https://api.stackexchange.com/2.3/questions/1?": SE_Q})
    a._se_day = (__import__("time").strftime("%Y-%m-%d", __import__("time").gmtime()),
                 robust.STACKEXCHANGE_DAILY_UNKEYED)
    with pytest.raises(LookupError):
        await a.stackexchange("https://stackoverflow.com/q/1", "stackoverflow", 1)
    assert seen == []  # no call made once the allowance is used


# -- sold like every other task -------------------------------------------------------------------


def _app(tmp_path, reader, a):
    settings = svc.Settings(pay_to=PAY_TO, resource_url="http://testserver/v1/read",
                            data_dir=tmp_path, price_usd="0.009")  # fmt: skip
    task = robust.robust_task(svc, b"0" * 32, reader=reader, adapters=a)
    return TestClient(svc.create_app(settings, task=task, facilitator=FakeFacilitator()))


def test_paid_x402_read_quotes_0_009_and_reports_the_method(tmp_path):
    seen = []
    c = _app(tmp_path, Reader(refuse="upstream_status"),
             adapters(seen, {"https://registry.npmjs.org/zod/latest": NPM_DOC}))
    body = {"url": "https://www.npmjs.com/package/zod", "request_id": "r1"}
    unpaid = c.post("/v1/read", json=body)
    assert unpaid.status_code == 402
    offer = decode_payment_required(unpaid)
    assert offer.accepts[0].amount == "9000"  # $0.009 in USDC base units
    paid = c.post("/v1/read", json=body, headers={"PAYMENT-SIGNATURE": sign_payment(offer).header})
    assert paid.status_code == 200, paid.text
    assert paid.json()["method"] == "official_api" and paid.json()["receipt"]["price_usd"]


def test_a_refused_robust_read_is_free(tmp_path):
    c = _app(tmp_path, Reader(refuse="disallowed_by_robots_txt"), adapters([]))
    body = {"url": "https://a.example/x"}
    offer = decode_payment_required(c.post("/v1/read", json=body))
    r = c.post("/v1/read", json=body, headers={"PAYMENT-SIGNATURE": sign_payment(offer).header})
    assert r.status_code == 422 and r.json()["charged"] is False and "receipt" not in r.json()


def test_the_guide_says_when_to_use_which_product(tmp_path):
    c = _app(tmp_path, Reader(), adapters([]))
    guide = c.get("/llms.txt").text
    assert "$0.009 per delivered result" in guide and "Web Read ($0.002)" in guide
    assert "method" in guide and "complete" in guide


def test_cohost_mounts_robust_read_only_when_configured(tmp_path):
    cohost = _load("budget_gateway_cohost_robust", ROOT / "hosted" / "budget_gateway" / "cohost.py")

    class Hosted:
        public_base_url = "https://h.test/hosted"
        x402_network = "eip155:84532"
        x402_pay_to = "0x" + "1" * 40
        data_dir = str(tmp_path / "hosted")

    assert cohost.robust_read_from_env(Hosted, env={}) is None
    env = {"ROBUST_PAY_TO": PAY_TO, "ROBUST_X402": "1", "ROBUST_RETRY_SECRET": "r" * 32}
    _, settings = cohost.robust_read_from_env(Hosted, env=env)
    assert settings.resource_url == "https://h.test/robust/v1/read"
    assert settings.price_usd == "0.009"
    op = cohost._robust_paths(settings)["/robust/v1/read"]["post"]
    assert op["x-payment-info"]["price"]["amount"] == "0.009"
    clash = {**env, "ROBUST_X402_PAY_TO": "0x" + "2" * 40, "READ_PAY_TO": "0x" + "2" * 40}
    assert cohost.robust_read_from_env(Hosted, env=clash) is None  # an address another x402 uses


async def test_the_render_budget_bounds_daily_renderer_spend_whatever_the_outcome():
    calls = []

    async def renderer(url):
        calls.append(url)
        return 422, {"error": "bot_check", "charged": False}  # refused: free to the buyer

    budget = robust.RenderBudget(renderer, daily_max=2)
    for _ in range(4):
        status, row, _ = await _read("https://walled.example/", Reader(refuse="upstream_status"),
                                     adapters([]), budget)  # fmt: skip
        assert status in (422, 502) and row["error"] == "upstream_status"  # the reader's own
    assert len(calls) == 2 and budget.used == 2
    budget._day = "1970-01-01"  # a new UTC day resets the count
    await budget("https://walled.example/")
    assert budget.used == 1 and len(calls) == 3


def test_robust_read_mounts_without_rendering_when_no_renderer_or_a_zero_budget(tmp_path):
    cohost = _load("budget_gateway_cohost_robust0",
                   ROOT / "hosted" / "budget_gateway" / "cohost.py")  # fmt: skip

    class Hosted:
        public_base_url = "https://h.test/hosted"
        x402_network = "eip155:84532"
        x402_pay_to = "0x" + "1" * 40
        data_dir = str(tmp_path / "hosted")

    env = {"ROBUST_PAY_TO": PAY_TO, "ROBUST_X402": "1", "ROBUST_RETRY_SECRET": "r" * 32,
           "READ_RENDERER_APIFY_TOKEN": "t", "ROBUST_RENDER_DAILY_MAX": "0"}  # fmt: skip
    assert cohost.robust_read_from_env(Hosted, env=env) is not None  # mounts, renders nothing


async def test_a_page_too_large_for_the_reader_goes_to_the_renderer_bounded():
    async def renderer(url):
        row = robust._row(url, url, "Big", "word " * 100, "render", False, None, 10)
        return 200, {**row, "truncated_at": 200_000}

    status, row, _ = await _read("https://big.example/changelog", Reader(refuse="too_large"),
                                 adapters([]), renderer)  # fmt: skip
    assert status == 200 and row["method"] == "render" and row["complete"] is False


def test_only_fixable_refusals_are_renderable():
    assert "too_large" in robust.RENDERABLE
    assert not robust.RENDERABLE & robust.POLICY_REFUSALS


class PolicyReader(Reader):
    """A reader whose robots.txt disallows one path; public-address checks use the real code."""

    def __init__(self, disallowed: str, **kw):
        super().__init__(**kw)
        self.disallowed, self.checked = disallowed, []

    async def _allowed(self, url):
        self.checked.append(url)
        return self.disallowed not in url


@pytest.mark.parametrize("final,ok", [
    ("https://shop.example/allowed/page", True),
    ("https://shop.example/private/listing", False),  # robots.txt disallows the redirect target
    ("http://127.0.0.1/admin", False),  # a private address
])  # fmt: skip
async def test_a_rendered_redirect_is_held_to_the_readers_policy(final, ok, monkeypatch):
    async def public(url, resolve=None):
        if "127.0.0.1" in url:
            raise svc.fetch.Refused("non_public_address", "127.0.0.1")

    monkeypatch.setattr(svc.fetch, "_check_host", public)

    async def renderer(url):
        return 200, robust._row(url, final, "R", "rendered " * 60, "render", True, None, 10)

    reader = PolicyReader("/private/", refuse="upstream_status")
    status, row, _ = await _read("https://shop.example/start", reader, adapters([]), renderer)
    if ok:
        assert status == 200 and row["method"] == "render"
    else:
        assert status == 422 and row["error"] == "disallowed_by_robots_txt" and not row["charged"]


async def test_the_redirect_policy_check_fails_closed(monkeypatch):
    async def broken(url, resolve=None):
        raise RuntimeError("dns down")

    monkeypatch.setattr(svc.fetch, "_check_host", broken)

    async def renderer(url):
        return 200, robust._row(url, "https://other.example/", "R", "x " * 60, "render", True,
                                None, 10)  # fmt: skip

    status, row, _ = await _read("https://shop.example/start", Reader(refuse="upstream_status"),
                                 adapters([]), renderer)  # fmt: skip
    assert status == 422 and row["error"] == "disallowed_by_robots_txt"


def _hint_app(status, body, content_type="application/json"):
    from starlette.applications import Starlette
    from starlette.responses import Response
    from starlette.routing import Route

    def page(request):
        raw = json.dumps(body).encode() if not isinstance(body, bytes) else body
        return Response(raw, status_code=status, media_type=content_type)

    return Starlette(routes=[Route("/v1/page", page, methods=["GET", "POST"]),
                             Route("/credits/v1/page", page, methods=["POST"])])  # fmt: skip


def _hinted(status, body, path="/v1/page", content_type="application/json"):
    cohost = _load("budget_gateway_cohost_hint", ROOT / "hosted" / "budget_gateway" / "cohost.py")
    settings = SimpleNamespace(price_usd="0.009", x402=False, mpp=True)
    wrapped = cohost._RobustHint(_hint_app(status, body, content_type), settings, "https://h.test")
    return TestClient(wrapped).post(path, json={"url": "https://a.test/"})


@pytest.mark.parametrize("code", ["upstream_status", "no_readable_content", "bot_check"])
def test_a_refusal_robust_read_may_fix_names_it_with_its_price(code):
    r = _hinted(422, {"error": code, "detail": "d", "charged": False})
    assert r.status_code == 422
    alt = r.json()["alternative"]
    assert alt["url"] == "https://h.test/robust/v1/read" and alt["price_usd"] == "0.009"
    assert alt["paid_over"] == "MPP on Tempo"
    # The refusal itself is unchanged.
    assert r.json()["error"] == code and r.json()["charged"] is False
    assert int(r.headers["content-length"]) == len(r.content)


@pytest.mark.parametrize(("status", "body"), [
    (422, {"error": "disallowed_by_robots_txt", "charged": False}),  # policy: never escalated
    (422, {"error": "non_public_address", "charged": False}),
    (402, {"error": "payment_required", "charged": False}),
    (200, {"content_markdown": "x"}),
    (502, {"error": "upstream_status", "charged": True}),  # never claims a charged answer is free
])  # fmt: skip
def test_other_answers_pass_through_unchanged(status, body):
    r = _hinted(status, body)
    assert r.status_code == status and r.json() == body


def test_non_json_and_other_routes_are_untouched():
    r = _hinted(422, b"not json", content_type="text/plain")
    assert r.status_code == 422 and r.content == b"not json"
    r = _hinted(422, {"error": "bot_check", "charged": False}, path="/credits/v1/page")
    assert "alternative" not in r.json()  # credit buyers keep their own route


def test_the_origin_summary_and_guidance_name_robust_read():
    cohost = _load("budget_gateway_cohost_summary",
                   ROOT / "hosted" / "budget_gateway" / "cohost.py")  # fmt: skip
    hosted = SimpleNamespace(free_runs_per_month=100)
    robust_settings = SimpleNamespace(price_usd="0.009", x402=False, mpp=True)
    state = SimpleNamespace(hosted_settings=hosted, discovery_paths=[lambda: {}],
                            robust_settings=robust_settings)  # fmt: skip
    title, text = cohost._origin_summary(SimpleNamespace(state=state))
    assert "Inferrail Robust Read" in text and "$0.009 per delivered result" in text
    assert "MPP on Tempo" in text
