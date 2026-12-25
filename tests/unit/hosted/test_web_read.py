"""Inferrail Web Read: a paid per-page reader. These prove what it sells and that a buyer pays
only for a delivered page: the x402 offer, delivery and receipt, no settlement on any refusal,
address safety (SSRF) and robots.txt, and that mounting it can't take Hosted down."""

from __future__ import annotations

import importlib.util
import sys
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

pytest.importorskip("x402")
pytest.importorskip("eth_account")

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _x402_fake_facilitator import (  # noqa: E402
    FakeFacilitator,
    decode_payment_required,
    settle_failure,
    sign_payment,
)
from eth_account import Account  # noqa: E402
from x402.http.utils import (  # noqa: E402
    decode_payment_signature_header,
    encode_payment_signature_header,
)

ROOT = Path(__file__).resolve().parents[3]
PAY_TO = "0x" + "7" * 40
ARTICLE = """<html><head><title>Agent payments</title></head><body>
<nav>Home | Pricing | Login</nav>
<main><h1>Paying per call</h1><p>Agents pay for results, not subscriptions.</p>
<ul><li>Fast</li><li>Verifiable</li></ul></main>
<footer>Copyright</footer><script>track()</script></body></html>"""


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


svc = _load("web_read_service", ROOT / "hosted" / "web_read" / "service.py")
fetch = sys.modules["web_read_fetch"]


def _site(routes: dict[str, httpx.Response]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        r = routes.get(f"{request.url.host}{request.url.path}")
        if r is None:
            return httpx.Response(404)
        return httpx.Response(r.status_code, headers=r.headers, content=r.content)

    return httpx.MockTransport(handler)


async def _public_dns(host: str, port: int) -> list[str]:
    return {"internal.test": ["10.0.0.5"], "localhost": ["127.0.0.1"]}.get(host, ["93.184.216.34"])


def _client(tmp_path: Path, routes: dict[str, httpx.Response], fac: FakeFacilitator):
    settings = svc.Settings(
        pay_to=PAY_TO, resource_url="http://testserver/v1/page", data_dir=tmp_path,
        operator_token="op-token",
    )  # fmt: skip
    reader = fetch.Fetcher(settings.user_agent, transport=_site(routes), resolve=_public_dns)
    return TestClient(svc.create_app(settings, facilitator=fac, fetcher=reader))


def _paid(c: TestClient, url: str):
    unpaid = c.post("/v1/page", json={"url": url})
    assert unpaid.status_code == 402
    signed = sign_payment(decode_payment_required(unpaid))
    return c.post("/v1/page", json={"url": url}, headers={"PAYMENT-SIGNATURE": signed.header})


HTML = {"content-type": "text/html; charset=utf-8"}
ROBOTS_OK = httpx.Response(200, text="User-agent: *\nAllow: /\n")


def test_unpaid_probe_without_a_body_gets_the_exact_offer(tmp_path):
    c = _client(tmp_path, {}, FakeFacilitator())
    r = c.post("/v1/page")  # catalog probes send no body
    assert r.status_code == 402
    req = decode_payment_required(r)
    (accept,) = req.accepts
    assert accept.amount == "2000" and accept.pay_to == PAY_TO  # $0.002 in USDC units
    assert req.resource.url == "http://testserver/v1/page"


def test_a_paid_read_delivers_markdown_with_a_receipt_and_settles_once(tmp_path):
    fac = FakeFacilitator()
    site = {"news.test/robots.txt": ROBOTS_OK,
            "news.test/a": httpx.Response(200, text=ARTICLE, headers=HTML)}  # fmt: skip
    c = _client(tmp_path, site, fac)
    r = _paid(c, "https://news.test/a")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["title"] == "Agent payments"
    assert "# Paying per call" in body["content_markdown"]
    assert "- Fast" in body["content_markdown"]
    assert "Login" not in body["content_markdown"] and "track()" not in body["content_markdown"]
    assert body["receipt"]["payment_ref"] and body["receipt"]["price_usd"] == "0.002"
    assert len(fac.calls_to("settle")) == 1
    stats = c.get("/v1/operator/stats", headers={"Authorization": "Bearer op-token"}).json()
    assert stats["settled_reads"] == 1 and Decimal(stats["revenue_usd"]) == Decimal("0.002")


@pytest.mark.parametrize(
    ("url", "site", "status", "code"),
    [
        ("https://news.test/private", {"news.test/robots.txt": httpx.Response(
            200, text="User-agent: *\nDisallow: /private\n")}, 422, "disallowed_by_robots_txt"),
        ("https://news.test/missing", {"news.test/robots.txt": ROBOTS_OK}, 422, "upstream_status"),
        ("https://news.test/img", {"news.test/robots.txt": ROBOTS_OK, "news.test/img":
            httpx.Response(200, content=b"\x89PNG", headers={"content-type": "image/png"})},
         422, "unsupported_content_type"),
        ("https://news.test/big", {"news.test/robots.txt": ROBOTS_OK, "news.test/big":
            httpx.Response(200, content=b"x" * 2_000_001, headers=HTML)}, 422, "too_large"),
        ("http://internal.test/admin", {}, 422, "non_public_address"),
        ("http://localhost/", {}, 422, "non_public_address"),
        ("http://127.0.0.1/", {}, 422, "non_public_address"),
        ("https://news.test:8443/", {}, 422, "unsupported_url"),
        ("file:///etc/passwd", {}, 422, "unsupported_url"),
        ("https://news.test/hop", {"news.test/robots.txt": ROBOTS_OK, "news.test/hop":
            httpx.Response(302, headers={"location": "http://internal.test/meta"})},
         422, "non_public_address"),
        # A JavaScript-only page: a title and scripts, no text. Billing it would charge for nothing.
        ("https://news.test/app", {"news.test/robots.txt": ROBOTS_OK, "news.test/app":
            httpx.Response(200, headers=HTML, text="<html><head><title>App</title><script>"
                           "boot()</script></head><body><div id=root></div></body></html>")},
         422, "no_readable_content"),
        ("https://news.test/empty.txt", {"news.test/robots.txt": ROBOTS_OK, "news.test/empty.txt":
            httpx.Response(200, text="  \n", headers={"content-type": "text/plain"})},
         422, "no_readable_content"),
    ],
)  # fmt: skip
def test_a_refused_read_is_never_charged(tmp_path, url, site, status, code):
    fac = FakeFacilitator()
    c = _client(tmp_path, site, fac)
    static = {"http://localhost/", "http://127.0.0.1/", "https://news.test:8443/",
              "file:///etc/passwd"}  # fmt: skip
    if url in static:
        # Certain from the URL alone: refused free, before any offer, so no payment is signed.
        r = c.post("/v1/page", json={"url": url})
        assert r.status_code == status and r.json()["preflight"] is True
    else:
        r = _paid(c, url)
    assert r.status_code == status, r.text
    assert r.json()["error"] == code and r.json()["charged"] is False
    assert fac.calls_to("settle") == []


def test_robots_server_error_means_disallowed(tmp_path):
    fac = FakeFacilitator()
    site = {"down.test/robots.txt": httpx.Response(503),
            "down.test/a": httpx.Response(200, text=ARTICLE, headers=HTML)}  # fmt: skip
    r = _paid(_client(tmp_path, site, fac), "https://down.test/a")
    assert r.json()["error"] == "disallowed_by_robots_txt" and fac.calls_to("settle") == []


def test_operator_stats_need_the_token(tmp_path):
    c = _client(tmp_path, {}, FakeFacilitator())
    assert c.get("/v1/operator/stats").status_code == 401


def test_settings_guard_mainnet_and_price():
    base = {"READ_PAY_TO": PAY_TO, "READ_RESOURCE_URL": "https://x/read/v1/page"}
    with pytest.raises(RuntimeError, match="READ_MAINNET_APPROVED"):
        svc.Settings.from_env({**base, "READ_NETWORK": "eip155:8453"})
    with pytest.raises(RuntimeError, match="between"):
        svc.Settings.from_env({**base, "READ_PRICE_USD": "0.0001"})
    assert svc.Settings.from_env(base).price_usd == "0.002"


# -- a retry never pays twice -------------------------------------------------------------------
# Standard x402 clients sign a fresh authorization when they retry after a lost response
# (x402-foundation/x402#3438). The same wallet asking for the same page again inside the recovery
# window must get the paid result back without a second settlement or a second fetch.


def _counting_site(routes: dict[str, httpx.Response]) -> tuple[httpx.MockTransport, list[str]]:
    seen: list[str] = []
    inner = _site(routes)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.url.host}{request.url.path}")
        return inner.handle_request(request)

    return httpx.MockTransport(handler), seen


def _recovering_client(tmp_path: Path, fac: FakeFacilitator, recovery_s: int = 600):
    transport, seen = _counting_site(
        {"news.test/robots.txt": ROBOTS_OK,
         "news.test/a": httpx.Response(200, text=ARTICLE, headers=HTML)}
    )  # fmt: skip
    settings = svc.Settings(
        pay_to=PAY_TO, resource_url="http://testserver/v1/page", data_dir=tmp_path,
        operator_token="op-token", recovery_s=recovery_s,
    )  # fmt: skip
    reader = fetch.Fetcher(settings.user_agent, transport=transport, resolve=_public_dns)
    return TestClient(svc.create_app(settings, facilitator=fac, fetcher=reader)), seen


def _buy(c: TestClient, body: dict, account=None):
    unpaid = c.post("/v1/page", json=body)
    assert unpaid.status_code == 402
    signed = sign_payment(decode_payment_required(unpaid), account)
    return c.post("/v1/page", json=body, headers={"PAYMENT-SIGNATURE": signed.header}), signed


def test_a_retry_with_a_fresh_signature_gets_the_paid_page_without_paying_again(tmp_path):
    fac = FakeFacilitator()
    c, seen = _recovering_client(tmp_path, fac)
    buyer = Account.create()
    body = {"url": "https://news.test/a", "request_id": "job-7"}
    first, _ = _buy(c, body, buyer)
    assert first.status_code == 200 and len(fac.calls_to("settle")) == 1
    pages_fetched = seen.count("news.test/a")

    retry, signed = _buy(c, body, buyer)  # the response was lost; the client signs again
    assert retry.status_code == 200, retry.text
    assert retry.headers["x-inferrail-recovered"] == "1"
    assert retry.json()["content_sha256"] == first.json()["content_sha256"]
    assert retry.json()["receipt"]["payment_ref"] == first.json()["receipt"]["payment_ref"]
    assert retry.json()["receipt"]["recovered"] is True
    assert len(fac.calls_to("settle")) == 1  # the second signature was never settled
    assert all(call.nonce != signed.nonce for call in fac.calls)  # nor even verified
    assert seen.count("news.test/a") == pages_fetched  # and the page wasn't fetched again
    stats = c.get("/v1/operator/stats", headers={"Authorization": "Bearer op-token"}).json()
    assert stats["settled_reads"] == 1 and stats["funnel"]["recovered"] == 1


def test_resending_the_same_payment_returns_the_page_and_settles_once(tmp_path):
    fac = FakeFacilitator()
    c, _ = _recovering_client(tmp_path, fac)
    body = {"url": "https://news.test/a"}
    first, signed = _buy(c, body)
    again = c.post("/v1/page", json=body, headers={"PAYMENT-SIGNATURE": signed.header})
    assert again.status_code == 200 and again.headers["x-inferrail-recovered"] == "1"
    assert len(fac.calls_to("settle")) == 1


@pytest.mark.parametrize(
    "second",
    [
        {"url": "https://news.test/a", "request_id": "job-8"},  # a new request id is a new read
        {"url": "https://news.test/a?v=2", "request_id": "job-7"},  # so is a different page
    ],
)
def test_a_different_request_is_a_new_paid_read(tmp_path, second):
    fac = FakeFacilitator()
    c, _ = _recovering_client(tmp_path, fac)
    buyer = Account.create()
    _buy(c, {"url": "https://news.test/a", "request_id": "job-7"}, buyer)
    r, _ = _buy(c, second, buyer)
    assert r.status_code == 200 and "x-inferrail-recovered" not in r.headers
    assert len(fac.calls_to("settle")) == 2


def test_another_wallet_cannot_recover_someone_elses_page(tmp_path):
    fac = FakeFacilitator()
    c, _ = _recovering_client(tmp_path, fac)
    body = {"url": "https://news.test/a", "request_id": "job-7"}
    _, original = _buy(c, body)
    r, _ = _buy(c, body)  # same request, different wallet: an ordinary paid read
    assert "x-inferrail-recovered" not in r.headers and len(fac.calls_to("settle")) == 2

    # A header that claims the first payer but is signed by someone else isn't recovered either.
    unpaid = c.post("/v1/page", json=body)
    forged = sign_payment(decode_payment_required(unpaid)).payload.model_copy(deep=True)
    forged.payload["authorization"]["from"] = original.payer
    header = encode_payment_signature_header(forged)
    r = c.post("/v1/page", json=body, headers={"PAYMENT-SIGNATURE": header})
    assert "x-inferrail-recovered" not in r.headers


def test_an_unsettled_read_is_not_recoverable(tmp_path):
    fac = FakeFacilitator(settle_outcomes=[settle_failure()])
    c, _ = _recovering_client(tmp_path, fac)
    buyer = Account.create()
    body = {"url": "https://news.test/a", "request_id": "job-7"}
    first, _ = _buy(c, body, buyer)
    assert first.status_code != 200  # settlement failed, so nothing was sold
    retry, _ = _buy(c, body, buyer)
    assert retry.status_code == 200 and "x-inferrail-recovered" not in retry.headers
    assert len(fac.calls_to("settle")) == 2


def test_after_the_window_the_page_is_deleted_and_a_read_is_paid_again(tmp_path, monkeypatch):
    fac = FakeFacilitator()
    c, _ = _recovering_client(tmp_path, fac, recovery_s=60)
    buyer = Account.create()
    body = {"url": "https://news.test/a", "request_id": "job-7"}
    _buy(c, body, buyer)
    later = svc.time.time() + 61
    monkeypatch.setattr(svc.time, "time", lambda: later)
    r, _ = _buy(c, body, buyer)
    assert "x-inferrail-recovered" not in r.headers and len(fac.calls_to("settle")) == 2
    import sqlite3

    rows = (
        sqlite3.connect(tmp_path / "web_read.sqlite3")
        .execute("SELECT result IS NULL FROM reads ORDER BY created_at")
        .fetchall()
    )
    assert rows[0] == (1,)  # the expired page content is gone from the ledger


def test_an_expired_page_is_deleted_by_any_later_request(tmp_path, monkeypatch):
    c, _ = _recovering_client(tmp_path, FakeFacilitator(), recovery_s=60)
    _buy(c, {"url": "https://news.test/a"})
    later = svc.time.time() + 61
    monkeypatch.setattr(svc.time, "time", lambda: later)
    c.post("/v1/page")  # an unrelated catalog probe
    import sqlite3

    (kept,) = (
        sqlite3.connect(tmp_path / "web_read.sqlite3")
        .execute("SELECT COUNT(*) FROM reads WHERE result IS NOT NULL")
        .fetchone()
    )
    assert kept == 0


def test_a_retry_that_arrives_while_the_first_is_settling_waits_and_is_not_charged(tmp_path):
    import asyncio

    release = asyncio.Event()

    async def slow_settle(_payload):
        await release.wait()

    fac = FakeFacilitator(on_settle=slow_settle)
    c, _ = _recovering_client(tmp_path, fac)
    buyer = Account.create()
    body = {"url": "https://news.test/a", "request_id": "job-7"}
    required = decode_payment_required(c.post("/v1/page", json=body))
    first, second = sign_payment(required, buyer), sign_payment(required, buyer)

    async def run():
        transport = httpx.ASGITransport(app=c.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as a:
            one = asyncio.create_task(
                a.post("/v1/page", json=body, headers={"PAYMENT-SIGNATURE": first.header})
            )
            while not fac.calls_to("settle"):  # the first payment is now settling
                await asyncio.sleep(0.01)
            two = asyncio.create_task(
                a.post("/v1/page", json=body, headers={"PAYMENT-SIGNATURE": second.header})
            )
            await asyncio.sleep(0.05)
            assert not two.done()  # the retry waits for the first instead of paying
            release.set()
            return await one, await two

    r1, r2 = asyncio.run(run())
    assert r1.status_code == 200 and r2.status_code == 200
    assert r2.headers["x-inferrail-recovered"] == "1"
    assert len(fac.calls_to("settle")) == 1


def test_the_funnel_separates_price_checks_from_payments_without_recording_payloads(tmp_path):
    fac = FakeFacilitator(verify_invalid_reason=None)
    c, _ = _recovering_client(tmp_path, fac)
    crawler = {"User-Agent": "x402scan-bot/1.0"}
    c.post("/v1/page", headers=crawler)  # a catalog probe: a price check, not a purchase
    c.post("/v1/page", json={"url": "https://news.test/a"}, headers=crawler)
    agent = {"User-Agent": "python-httpx/0.28"}
    unpaid = c.post("/v1/page", json={"url": "https://news.test/a"}, headers=agent)
    signed = sign_payment(decode_payment_required(unpaid))
    paid = c.post("/v1/page", json={"url": "https://news.test/a"},
                  headers={**agent, "PAYMENT-SIGNATURE": signed.header})  # fmt: skip
    assert paid.status_code == 200
    bad = c.post("/v1/page", json={"url": "https://news.test/a"},
                 headers={**agent, "PAYMENT-SIGNATURE": "not-a-payment"})  # fmt: skip
    assert bad.status_code == 402
    c.post("/v1/page", json={"url": "http://localhost/"},
           headers={**agent, "PAYMENT-SIGNATURE": sign_payment(
               decode_payment_required(unpaid)).header})  # fmt: skip

    f = c.get("/v1/operator/stats", headers={"Authorization": "Bearer op-token"}).json()["funnel"]
    assert f["challenge"] == 3 and f["payment_attempt"] == 3 and f["payment_rejected"] == 1
    assert f["settled_reads"] == 1 and f["refused"] == 1
    assert f["by_client"]["x402scan"] == {"challenge": 2}
    assert f["by_client"]["python"]["payment_attempt"] == 3
    import sqlite3

    codes = {row[0] for row in sqlite3.connect(tmp_path / "web_read.sqlite3").execute(
        "SELECT code FROM events")}  # fmt: skip
    assert not any("news.test" in code or "localhost" in code for code in codes)  # no URLs


def test_recovery_can_be_turned_off(tmp_path):
    fac = FakeFacilitator()
    c, _ = _recovering_client(tmp_path, fac, recovery_s=0)
    buyer = Account.create()
    body = {"url": "https://news.test/a", "request_id": "job-7"}
    _buy(c, body, buyer)
    r, _ = _buy(c, body, buyer)
    assert "x-inferrail-recovered" not in r.headers and len(fac.calls_to("settle")) == 2


def test_recovery_window_is_bounded():
    base = {"READ_PAY_TO": PAY_TO, "READ_RESOURCE_URL": "https://x/read/v1/page"}
    assert svc.Settings.from_env(base).recovery_s == 600
    with pytest.raises(RuntimeError, match="READ_RECOVERY_S"):
        svc.Settings.from_env({**base, "READ_RECOVERY_S": "86400"})


# -- mounted next to Hosted on the shared origin ---------------------------------------------------
cohost = _load("budget_gateway_cohost_wr", ROOT / "hosted" / "budget_gateway" / "cohost.py")


def _combined(tmp_path: Path, env: dict[str, str]):
    trial_mod, hosted_mod = cohost.load_modules()
    hosted_settings = hosted_mod.Settings.from_env(
        {"BG_DATA_DIR": str(tmp_path / "hosted"), "BG_MOUNT_PREFIX": "/hosted",
         "BG_PUBLIC_BASE_URL": "http://testserver/hosted", "BG_X402_PAY_TO": "0x" + "9" * 40}
    )  # fmt: skip
    web_read = cohost.web_read_from_env(hosted_settings, env)
    return cohost.create_combined_app(
        tmp_path / "trial", hosted_settings, facilitator=FakeFacilitator(),
        modules=(trial_mod, hosted_mod), web_read=web_read,
    ), web_read  # fmt: skip


def test_mounted_on_the_origin_and_listed_for_catalogs(tmp_path):
    app, web_read = _combined(tmp_path, {"READ_PAY_TO": PAY_TO})
    assert web_read is not None
    with TestClient(app) as c:
        doc = c.get("/openapi.json").json()
        op = doc["paths"]["/read/v1/page"]["post"]
        assert op["security"] == [] and op["x-payment-info"]["price"]["amount"] == "0.002"
        r = c.post("/read/v1/page")
        assert r.status_code == 402
        assert decode_payment_required(r).resource.url == "http://testserver/read/v1/page"
        assert c.get("/hosted/health").status_code == 200
        # The origin now sells two things; its listing says so.
        # Catalogs that search only an origin's title and URL find it by the task.
        title = "Inferrail: web page to markdown and checks for agents"
        assert doc["info"]["title"] == title
        assert "Web Read" in doc["info"]["description"]
        assert "/read/v1/page" in doc["info"]["x-guidance"]
        assert f"<title>{title}</title>" in c.get("/").text


def test_the_listed_request_contract_has_plain_types(tmp_path):
    # Catalogs that route tasks read required fields and types from the schema; an `anyOf`
    # property made one of them record the contract as partial, with no required field.
    app, _ = _combined(tmp_path, {"READ_PAY_TO": PAY_TO})
    with TestClient(app) as c:
        op = c.get("/openapi.json").json()["paths"]["/read/v1/page"]["post"]
        listed = op["requestBody"]["content"]["application/json"]["schema"]
        bazaar = decode_payment_required(c.post("/read/v1/page")).extensions["bazaar"]
        for schema in (listed, bazaar["schema"]["properties"]["input"]["properties"]["body"]):
            assert schema["required"] == ["url"]
            assert {name: prop["type"] for name, prop in schema["properties"].items()} == {
                "url": "string", "request_id": "string",
            }  # fmt: skip
    assert svc.PageRequest.model_validate({"url": "https://a.example", "request_id": None})


@pytest.mark.parametrize(
    "env",
    [
        {"READ_PAY_TO": "0x" + "9" * 40},  # Hosted's own address
        {"READ_PAY_TO": PAY_TO, "SEARCH_PAY_TO": PAY_TO},  # Search's address
        {"READ_PAY_TO": PAY_TO, "READ_NETWORK": "eip155:8453"},  # mainnet without approval
    ],
)
def test_a_bad_web_read_config_leaves_it_unmounted_and_hosted_up(tmp_path, env):
    app, web_read = _combined(tmp_path, env)
    assert web_read is None
    with TestClient(app) as c:
        assert c.post("/read/v1/page").status_code == 404
        assert c.get("/hosted/health").status_code == 200
        assert "/read/v1/page" not in c.get("/openapi.json").json()["paths"]


def test_unset_means_not_mounted(tmp_path):
    app, web_read = _combined(tmp_path, {})
    assert web_read is None


def _get_client(tmp_path: Path, fac: FakeFacilitator, allow_get: bool = True):
    transport, seen = _counting_site(
        {"news.test/robots.txt": ROBOTS_OK,
         "news.test/a": httpx.Response(200, text=ARTICLE, headers=HTML)}
    )  # fmt: skip
    settings = svc.Settings(
        pay_to=PAY_TO, resource_url="http://testserver/v1/page", data_dir=tmp_path,
        operator_token="op-token", allow_get=allow_get,
    )  # fmt: skip
    reader = fetch.Fetcher(settings.user_agent, transport=transport, resolve=_public_dns)
    return TestClient(svc.create_app(settings, facilitator=fac, fetcher=reader)), seen


def _buy_get(c: TestClient, params: dict, account=None):
    unpaid = c.get("/v1/page", params=params)
    assert unpaid.status_code == 402
    signed = sign_payment(decode_payment_required(unpaid), account)
    return c.get("/v1/page", params=params, headers={"PAYMENT-SIGNATURE": signed.header}), signed


def test_get_is_off_unless_the_operator_turns_it_on(tmp_path):
    c, _ = _get_client(tmp_path, FakeFacilitator(), allow_get=False)
    assert c.get("/v1/page", params={"url": "https://news.test/a"}).status_code == 405
    assert "GET " not in c.get("/llms.txt").text
    assert svc.Settings.from_env({"READ_PAY_TO": PAY_TO, "READ_RESOURCE_URL": "http://x/v1/page"}
                                 ).allow_get is False  # fmt: skip


def test_an_unpaid_get_probe_gets_the_same_offer_and_nothing_is_fetched(tmp_path):
    c, seen = _get_client(tmp_path, FakeFacilitator())
    for params in ({}, {"url": "https://news.test/a"}):  # index probes often send no query
        r = c.get("/v1/page", params=params)
        assert r.status_code == 402
        (accept,) = decode_payment_required(r).accepts
        assert accept.amount == "2000" and accept.pay_to == PAY_TO
    assert seen == []  # a crawler or prefetch can't make us read (or charge for) anything
    assert "GET http://testserver/v1/page?url=" in c.get("/llms.txt").text
    assert r.headers["cache-control"] == "no-store"


def test_a_paid_get_delivers_settles_once_and_a_retry_never_pays_twice(tmp_path):
    fac = FakeFacilitator()
    c, seen = _get_client(tmp_path, fac)
    buyer = Account.create()
    params = {"url": "https://news.test/a", "request_id": "job-9"}
    first, _ = _buy_get(c, params, buyer)
    assert first.status_code == 200, first.text
    assert "# Paying per call" in first.json()["content_markdown"]
    assert first.json()["receipt"]["request_id"] == "job-9"
    assert len(fac.calls_to("settle")) == 1

    retry, _ = _buy_get(c, params, buyer)  # lost response; the client signs again
    assert retry.status_code == 200 and retry.headers["x-inferrail-recovered"] == "1"
    assert first.headers["cache-control"] == retry.headers["cache-control"] == "no-store"
    assert len(fac.calls_to("settle")) == 1 and seen.count("news.test/a") == 1


def test_a_refused_or_malformed_get_is_never_charged(tmp_path):
    fac = FakeFacilitator()
    c, _ = _get_client(tmp_path, fac)
    refused = c.get("/v1/page", params={"url": "http://localhost/"})  # refused before any offer
    assert refused.status_code == 422 and refused.json()["charged"] is False
    unpaid = c.get("/v1/page")
    signed = sign_payment(decode_payment_required(unpaid))
    missing = c.get("/v1/page", headers={"PAYMENT-SIGNATURE": signed.header})
    assert missing.status_code == 422 and missing.json()["charged"] is False
    assert fac.calls_to("settle") == []


@pytest.mark.parametrize(
    ("status", "answer"),
    [(401, 422), (403, 422), (404, 422), (410, 422), (451, 422),  # the site's answer: don't retry
     (408, 502), (429, 502), (500, 502), (503, 502)],  # the site failing for now: may retry
)  # fmt: skip
def test_a_target_site_error_is_never_charged_as_the_offer_says(tmp_path, status, answer):
    # The offer (DESCRIPTION, MPP_DESCRIPTION) promises that a blocked, missing or failing page
    # costs nothing; any target status >= 400 must be refused and never settled. A 4xx is the
    # site's answer about the page the caller chose (422); 5xx, 408 and 429 are upstream
    # failures (502).
    fac = FakeFacilitator()
    site = {"news.test/robots.txt": ROBOTS_OK, "news.test/x": httpx.Response(status, text="no")}
    r = _paid(_client(tmp_path, site, fac), "https://news.test/x")
    assert r.status_code == answer and r.json() == {
        "error": "upstream_status", "detail": str(status), "charged": False,
    }  # fmt: skip
    assert fac.calls_to("settle") == []
    assert "403, 404, 5xx" in svc.DESCRIPTION and "403, 404 or 5xx" in svc.MPP_DESCRIPTION


@pytest.mark.parametrize(
    ("failure", "answer", "code"),
    [(httpx.ReadTimeout("slow"), 504, "timeout"),
     (httpx.ConnectError("refused"), 502, "fetch_failed")],
)  # fmt: skip
def test_a_site_that_times_out_or_cannot_be_reached_is_an_upstream_failure_and_free(
    tmp_path, failure, answer, code
):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        raise failure

    fac = FakeFacilitator()
    settings = svc.Settings(pay_to=PAY_TO, resource_url="http://testserver/v1/page",
                            data_dir=tmp_path, operator_token="op-token")  # fmt: skip
    reader = fetch.Fetcher(settings.user_agent, transport=httpx.MockTransport(handler),
                           resolve=_public_dns)  # fmt: skip
    c = TestClient(svc.create_app(settings, facilitator=fac, fetcher=reader))
    r = _paid(c, "https://news.test/x")
    assert r.status_code == answer and r.json()["error"] == code
    assert r.json()["charged"] is False and fac.calls_to("settle") == []
    assert r.headers["cache-control"] == "no-store"


def test_the_published_contract_lists_every_refusal_status(tmp_path):
    app, _ = _combined(tmp_path, {"READ_PAY_TO": PAY_TO})
    with TestClient(app) as c:
        responses = c.get("/openapi.json").json()["paths"]["/read/v1/page"]["post"]["responses"]
        assert {"402", "422", "502", "504"} <= set(responses)
        guide = c.get("/read/llms.txt").text
        assert "504 {error: timeout}" in guide and "the site answered 4xx" in guide
        assert "no_readable_content" in guide


@pytest.mark.parametrize("mpp", [False, True])
def test_an_agent_that_only_knows_the_origin_finds_the_services_from_llms_txt(tmp_path, mpp):
    # Registries and 402s give agents the origin; /llms.txt at its root must lead them to each
    # service's guide and the contract, with the live price and rails.
    pytest.importorskip("mpp.methods.tempo") if mpp else None
    env = {"READ_PAY_TO": PAY_TO, **({"READ_MPP_CHAIN_ID": "42431"} if mpp else {})}
    app, web_read = _combined(tmp_path, env)
    with TestClient(app) as c:
        r = c.get("/llms.txt")
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
        text = r.text
        assert "http://testserver/read/llms.txt" in text
        assert "http://testserver/hosted/llms.txt" in text
        assert "http://testserver/openapi.json" in text
        assert f"${web_read[1].price_usd}" in text
        rails = "x402 on Base and MPP on Tempo" if mpp else "x402 on Base"
        assert rails in text and rails in c.get("/openapi.json").json()["info"]["description"]
        # one-line adoption from the agent wallets buyers already hold
        assert "npx agentcash add http://testserver" in text and "npx awal x402 pay" in text
        assert "npm i @inferrail/ai-sdk-tools" in text and "inferrailTools({ fetch })" in text
        assert 'href="/llms.txt"' in c.get("/").text


def test_a_hosted_only_origin_does_not_advertise_web_read(tmp_path):
    app, _ = _combined(tmp_path, {})
    with TestClient(app) as c:
        text = c.get("/llms.txt").text
        assert "Web Read" not in text and "http://testserver/hosted/llms.txt" in text


def test_the_api_catalog_points_catalogs_at_the_openapi_description(tmp_path):
    # RFC 9727 /.well-known/api-catalog, in the exact shape Mercator's catalog reads; the
    # OpenAPI it names must stay reachable with Web Read's x-payment-info.
    app, _ = _combined(tmp_path, {"READ_PAY_TO": PAY_TO})
    with TestClient(app) as c:
        r = c.get("/.well-known/api-catalog")
        assert r.status_code == 200
        assert r.headers["content-type"].split(";")[0] == "application/linkset+json"
        assert r.json() == {
            "linkset": [
                {
                    "anchor": "http://testserver",
                    "service-desc": [
                        {
                            "href": "http://testserver/openapi.json",
                            "type": "application/vnd.oai.openapi+json",
                        }
                    ],
                }
            ]
        }
        doc = c.get("/openapi.json").json()
        payment = doc["paths"]["/read/v1/page"]["post"]["x-payment-info"]
        assert payment["price"] == {"mode": "fixed", "currency": "USD", "amount": "0.002"}
        assert c.post("/read/v1/page").status_code == 402  # the paid route still answers


def test_the_listed_operation_has_an_id_and_a_request_example_that_validates(tmp_path):
    # Catalogs build their first call from the request example and match tasks against it;
    # the example must be a request the schema accepts, and asking with it gets a priced 402.
    app, _ = _combined(tmp_path, {"READ_PAY_TO": PAY_TO})
    with TestClient(app) as c:
        op = c.get("/openapi.json").json()["paths"]["/read/v1/page"]["post"]
        assert op["operationId"] == "readPage"
        example = op["requestBody"]["content"]["application/json"]["example"]
        svc.PageRequest.model_validate(example)
        assert c.post("/read/v1/page", json=example).status_code == 402


def test_catalogs_can_match_the_task_not_just_the_brand(tmp_path):
    # Routers match a short task phrase against summary, description and tags; a long summary
    # became one unmatched alias. Keep the summary a task phrase and the tasks tagged.
    app, _ = _combined(tmp_path, {"READ_PAY_TO": PAY_TO})
    with TestClient(app) as c:
        doc = c.get("/openapi.json").json()
        op = doc["paths"]["/read/v1/page"]["post"]
        # Paid listings agents find are phrased as "scrape a web page"; keep markdown in the phrase.
        summary = op["summary"].lower()
        assert summary.startswith("scrape a web page") and "markdown" in summary
        assert len(op["summary"]) <= 80
        assert {"web page to markdown", "url to markdown"} <= set(op["tags"])
        assert "$0.002 per delivered page" in op["description"] and len(op["description"]) < 400
        assert "get" not in doc["paths"]["/read/v1/page"]  # GET off: not listed
        info = doc["info"]["description"]
        # Agent clients (AgentCash's MCP instructions, its installed SKILL.md) use this verbatim
        # as the tool description: tasks and prices first, short, Hosted last.
        assert info.startswith("Pay-per-call tools for agents, charged only on delivery. "
                               "Inferrail Web Read: public web pages")  # fmt: skip
        assert len(info) <= 600 and info.index("Hosted") > info.index("Web Read")
        assert "/hosted/v1/chat/completions" not in info  # the how-to lives in x-guidance


def test_an_enabled_get_is_listed_with_the_same_price_and_answers_402(tmp_path):
    app, _ = _combined(tmp_path, {"READ_PAY_TO": PAY_TO, "READ_ALLOW_GET": "1"})
    with TestClient(app) as c:
        path = c.get("/openapi.json").json()["paths"]["/read/v1/page"]
        assert path["get"]["x-payment-info"] == path["post"]["x-payment-info"]
        assert path["get"]["operationId"] == "readPageGet"
        url = next(p for p in path["get"]["parameters"] if p["name"] == "url")
        assert url["required"] is True
        assert c.get("/read/v1/page", params={"url": url["example"]}).status_code == 402


extract = sys.modules["web_read_extract"]


def test_a_data_table_is_a_markdown_table():
    html = """<main><table><caption>Plans</caption><tr><th>Plan</th><th>Price</th></tr>
    <tr><td>Basic</td><td>$5 | month</td></tr><tr><td>Pro<td>$20</table></main>"""
    _, md = extract.html_to_markdown(html)
    assert md == (
        "Plans\n\n| Plan | Price |\n| --- | --- |\n| Basic | $5 \\| month |\n| Pro | $20 |"
    )


def test_a_layout_table_keeps_its_cells_as_blocks():
    # Whole pages built from tables must not collapse into one table row.
    html = "<body><table><tr><td><h2>Story</h2><p>First.</p></td><td><p>Side</p></td></tr></table>"
    _, md = extract.html_to_markdown(html)
    assert md == "## Story\n\nFirst.\n\nSide"


def test_links_resolve_to_absolute_urls_an_agent_can_follow():
    html = """<main><p><a href="/a">root</a> <a href="b/c">relative</a> <a href="#top">top</a>
    <a href="mailto:x@y.z">mail</a> <a href="https://other.test/">abs</a></p></main>"""
    _, md = extract.html_to_markdown(html, "https://news.test/dir/page")
    assert "[root](https://news.test/a)" in md and "[relative](https://news.test/dir/b/c)" in md
    assert "[abs](https://other.test/)" in md and "top" in md and "](#top)" not in md
    assert "mailto:" not in md and "mail" in md
    _, based = extract.html_to_markdown('<base href="https://cdn.test/x/"><a href="y">y</a>')
    assert based == "[y](https://cdn.test/x/y)"


def test_a_paid_page_links_resolve_against_its_final_url(tmp_path):
    page = (
        '<main><h1>Moved</h1><p>See <a href="next">next</a> and <a href="/top">top</a>.</p></main>'
    )
    site = {
        "news.test/robots.txt": ROBOTS_OK,
        "news.test/old": httpx.Response(301, headers={"location": "https://news.test/new/here"}),
        "news.test/new/here": httpx.Response(200, text=page, headers=HTML),
    }
    r = _paid(_client(tmp_path, site, FakeFacilitator()), "https://news.test/old")
    assert r.status_code == 200 and r.json()["final_url"] == "https://news.test/new/here"
    md = r.json()["content_markdown"]
    assert "[next](https://news.test/new/next)" in md and "[top](https://news.test/top)" in md


def test_one_paragraph_per_cell_is_still_a_data_table():
    html = (
        "<table><tr><th><p>Op</p></th><th><p>Result</p></th></tr>"
        "<tr><td><p>x or y</p></td><td><p>x</p></td></tr></table>"
    )
    assert extract.html_to_markdown(html)[1] == "| Op | Result |\n| --- | --- |\n| x or y | x |"


def _failed(c: TestClient) -> dict:
    s = c.get("/v1/operator/stats", headers={"Authorization": "Bearer op-token"}).json()
    return s["funnel"]["attempt_failed"]


def test_a_rejected_x402_payment_records_the_protocol_reason(tmp_path):
    fac = FakeFacilitator(verify_invalid_reason="insufficient_funds")
    c, _ = _recovering_client(tmp_path, fac)
    body = {"url": "https://news.test/a"}
    signed = sign_payment(decode_payment_required(c.post("/v1/page", json=body)))
    r = c.post("/v1/page", json=body, headers={"PAYMENT-SIGNATURE": signed.header})
    assert r.status_code == 402
    assert _failed(c) == {"x402:insufficient_funds": 1}


def test_a_reused_x402_payment_records_why_it_was_refused(tmp_path):
    fac = FakeFacilitator()
    c, _ = _recovering_client(tmp_path, fac, recovery_s=0)
    body = {"url": "https://news.test/a"}
    signed = sign_payment(decode_payment_required(c.post("/v1/page", json=body)))
    assert (
        c.post("/v1/page", json=body, headers={"PAYMENT-SIGNATURE": signed.header}).status_code
        == 200
    )
    again = c.post("/v1/page", json=body, headers={"PAYMENT-SIGNATURE": signed.header})
    assert again.status_code == 402
    assert _failed(c) == {"x402:invalid_exact_evm_nonce_already_used": 1}


def test_failure_reasons_are_codes_only_and_paid_reads_record_none(tmp_path):
    fac = FakeFacilitator(verify_invalid_reason=None)
    c, _ = _recovering_client(tmp_path, fac)
    _buy(c, {"url": "https://news.test/a"})
    r = c.post("/v1/page", json={"url": "https://news.test/a"},
               headers={"PAYMENT-SIGNATURE": "not-a-payment"})  # fmt: skip
    assert r.status_code == 402
    failed = _failed(c)
    assert sum(failed.values()) == 1
    (code,) = failed
    assert code.startswith("x402:") and len(code) <= 53
    assert set(code) <= set("abcdefghijklmnopqrstuvwxyz0123456789_:")


def test_an_undecodable_payment_signature_is_explained_and_named(tmp_path):
    # The x402 server reads an undecodable PAYMENT-SIGNATURE as no payment and answers a bare
    # "Payment required"; the buyer is told what was wrong instead, keeps the offer, pays nothing.
    fac = FakeFacilitator()
    c, _ = _recovering_client(tmp_path, fac)
    secret = "c2lnbmF0dXJlOjB4ZGVhZGJlZWY" + "!"  # an undecodable header holding a fake secret
    r = c.post("/v1/page", json={"url": "https://news.test/a"},
               headers={"PAYMENT-SIGNATURE": secret})  # fmt: skip
    assert r.status_code == 402
    assert r.json()["error"] == "payment_signature_undecodable" and r.json()["charged"] is False
    assert "x402Version 2" in r.json()["detail"] and secret not in r.text
    assert decode_payment_required(r)  # the offer is still there to pay
    (code,) = _failed(c)
    assert code.startswith("x402:signature_undecodable_") and "c2ln" not in code.lower()
    body = {"url": "https://news.test/a"}
    good = sign_payment(decode_payment_required(c.post("/v1/page", json=body)))
    ok = c.post("/v1/page", json=body, headers={"PAYMENT-SIGNATURE": good.header})
    assert ok.status_code == 200  # a valid signature is unaffected


def test_an_x402_v1_payload_gets_the_offer_and_the_reason_not_a_500(tmp_path):
    # x402 2.22.0 decodes a v1 payload in PAYMENT-SIGNATURE, then fails with a 500 while matching
    # it. The buyer gets the offer instead, is told why, and nothing is charged.
    import base64
    import json

    fac = FakeFacilitator()
    c, _ = _recovering_client(tmp_path, fac)
    secret = "0x" + "ab" * 65  # a fake signature that must not reach the response or the log
    v1 = {"x402Version": 1, "scheme": "exact", "network": "base",
          "payload": {"signature": secret, "authorization": {
              "from": "0x1", "to": "0x2", "value": "2000", "validAfter": "0",
              "validBefore": "9999999999", "nonce": "0x00"}}}  # fmt: skip
    header = base64.b64encode(json.dumps(v1).encode()).decode()
    body = {"url": "https://news.test/a"}
    r = c.post("/v1/page", json=body, headers={"PAYMENT-SIGNATURE": header})
    assert r.status_code == 402
    assert r.json()["error"] == "payment_version_unsupported" and r.json()["charged"] is False
    assert "x402Version 2" in r.json()["detail"] and secret not in r.text
    assert decode_payment_required(r)  # the offer is there to pay
    assert _failed(c) == {"x402:payload_version_1": 1}
    s = c.get("/v1/operator/stats", headers={"Authorization": "Bearer op-token"}).json()
    assert s["funnel"]["payment_attempt"] >= 1 and s["funnel"]["payment_rejected"] >= 1
    good = sign_payment(decode_payment_required(c.post("/v1/page", json=body)))
    ok = c.post("/v1/page", json=body, headers={"PAYMENT-SIGNATURE": good.header})
    assert ok.status_code == 200  # a v2 payment is unaffected
    c.get("/", headers={"PAYMENT-SIGNATURE": header})  # not a page: counts as nothing
    assert _failed(c) == {"x402:payload_version_1": 1}


def test_reason_folding_is_bounded_and_payload_free():
    reason = svc._reason
    assert (
        reason("x402", "No matching payment requirements")
        == "x402:no_matching_payment_requirements"
    )
    assert reason("mpp", None) == "mpp:unknown"
    assert reason("mpp", "ä<script>" + "x" * 200).startswith("mpp:script_x")
    assert len(reason("mpp", "y" * 500)) == len("mpp:") + 48


def test_a_refused_x402_page_is_a_failed_attempt_not_a_sale(tmp_path):
    fac = FakeFacilitator(verify_invalid_reason=None)
    c, _ = _recovering_client(tmp_path, fac)
    unpaid = c.post("/v1/page", json={"url": "https://news.test/a"})
    signed = sign_payment(decode_payment_required(unpaid))
    r = c.post("/v1/page", json={"url": "http://localhost/"},
               headers={"PAYMENT-SIGNATURE": signed.header})  # fmt: skip
    assert r.status_code == 422 and r.json()["charged"] is False
    assert _failed(c) == {"x402:http_422": 1}


def _settle_with_extensions(ext):
    from _x402_fake_facilitator import settle_success

    def _ok(payload, requirements):
        return settle_success(payload, requirements).model_copy(update={"extension_responses": ext})

    return _ok


@pytest.mark.parametrize(
    ("ext", "status"),
    [
        ({"bazaar": {"status": "rejected", "rejectedReason": "metadata policy"}}, "rejected"),
        ({"bazaar": {"status": "success"}}, "success"),
        ({"other": {"status": "success"}}, "not_submitted"),
        (None, "absent"),
        ({"bazaar": "weird"}, "unknown"),
    ],
)
def test_the_facilitators_discovery_index_status_is_counted_per_settlement(tmp_path, ext, status):
    """The CDP facilitator says in EXTENSION-RESPONSES whether it catalogued the resource in its
    Bazaar. The status is counted (operator stats) and kept on the settled event; the sale is
    unaffected whatever the facilitator says."""
    fac = FakeFacilitator(settle_outcomes=[_settle_with_extensions(ext)])
    site = {"news.test/robots.txt": ROBOTS_OK,
            "news.test/a": httpx.Response(200, text=ARTICLE, headers=HTML)}  # fmt: skip
    c = _client(tmp_path, site, fac)
    r = _paid(c, "https://news.test/a")
    assert r.status_code == 200, r.text
    assert len(fac.calls_to("settle")) == 1
    stats = c.get("/v1/operator/stats", headers={"Authorization": "Bearer op-token"}).json()
    assert stats["settled_reads"] == 1
    assert stats["events"].get(f"bazaar_index:{status}") == 1


def test_bazaar_status_parsing_is_bounded():
    long = {"bazaar": {"status": "REJECTED", "rejectedReason": "x" * 999}}
    assert svc._bazaar_status(long) == ("rejected", "x" * 200)
    assert svc._bazaar_status({"bazaar": {"status": "teleported"}}) == ("unknown", None)
    assert svc._bazaar_status({"bazaar": {"status": "processing"}}) == ("processing", None)


def test_the_offer_carries_a_raster_service_icon_for_discovery_indexes(tmp_path):
    """The CDP Bazaar shows `resource.iconUrl` and counts it toward listing quality (PNG, JPEG,
    WebP or GIF; SVG is rejected)."""
    c = _client(tmp_path, {}, FakeFacilitator())
    req = decode_payment_required(c.post("/v1/page", json={"url": "https://news.test/a"}))
    assert req.resource.icon_url == svc.DEFAULT_ICON_URL
    assert req.resource.icon_url.startswith("https://") and req.resource.icon_url.endswith(".png")


def test_icon_url_from_env_can_be_removed_or_replaced_but_not_svg_or_http():
    base = {"READ_PAY_TO": PAY_TO, "READ_RESOURCE_URL": "https://x.test/v1/page"}
    assert svc.Settings.from_env(base).icon_url == svc.DEFAULT_ICON_URL
    assert svc.Settings.from_env({**base, "READ_ICON_URL": ""}).icon_url is None
    other = "https://cdn.test/icon.webp"
    assert svc.Settings.from_env({**base, "READ_ICON_URL": other}).icon_url == other
    for bad in ("http://cdn.test/icon.png", "https://cdn.test/icon.svg", "icon.png"):
        with pytest.raises(RuntimeError):
            svc.Settings.from_env({**base, "READ_ICON_URL": bad})


@pytest.mark.parametrize("mcp", [False, True])
def test_the_guides_name_the_mcp_tool_only_when_it_is_mounted(tmp_path, mcp):
    pytest.importorskip("mcp")
    env = {"READ_PAY_TO": PAY_TO, **({"READ_MCP": "1"} if mcp else {})}
    app, _ = _combined(tmp_path, env)
    with TestClient(app) as c:  # runs the co-host lifespan (which starts the MCP sessions)
        guide, origin = c.get("/read/llms.txt").text, c.get("/llms.txt").text
        assert ("http://testserver/read/mcp/" in guide) is mcp
        assert ("read_page" in guide) is mcp
        assert ("`read_page` at `http://testserver/read/mcp/`" in origin) is mcp
        x_guidance = c.get("/openapi.json").json()["info"]["x-guidance"]
        assert ("read_page at http://testserver/read/mcp/" in x_guidance) is mcp
        init = c.post(
            "/read/mcp/",
            headers={"accept": "application/json, text/event-stream",
                     "content-type": "application/json"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-11-25", "capabilities": {},
                "clientInfo": {"name": "t", "version": "1"}}},
        )  # fmt: skip
        if mcp:
            assert init.status_code == 200
            assert init.json()["result"]["serverInfo"]["name"] == "inferrail-web-read"
        else:
            assert init.status_code == 404


def _strip_discovery(header: str) -> str:
    """The same signed payment as a client that doesn't echo extensions or resource sends it."""
    payload = decode_payment_signature_header(header)
    return encode_payment_signature_header(
        payload.model_copy(update={"extensions": None, "resource": None})
    )


@pytest.mark.parametrize("client_echoes", [False, True])
def test_the_settle_call_always_carries_bazaar_discovery_metadata(tmp_path, client_echoes):
    """The CDP facilitator indexes a resource only when the settlement carries
    paymentPayload.extensions.bazaar and paymentPayload.resource; production showed
    `not_submitted` for a client that doesn't echo them. Web Read supplies what is missing and
    never replaces what the buyer sent."""
    seen: list = []
    fac = FakeFacilitator(on_settle=lambda payload: seen.append(payload))
    site = {"news.test/robots.txt": ROBOTS_OK,
            "news.test/a": httpx.Response(200, text=ARTICLE, headers=HTML)}  # fmt: skip
    c = _client(tmp_path, site, fac)
    unpaid = c.post("/v1/page", json={"url": "https://news.test/a"})
    signed = sign_payment(decode_payment_required(unpaid)).header
    header = signed if client_echoes else _strip_discovery(signed)
    sent = decode_payment_signature_header(header)
    assert bool(sent.extensions) is client_echoes
    r = c.post(
        "/v1/page", json={"url": "https://news.test/a"}, headers={"PAYMENT-SIGNATURE": header}
    )
    assert r.status_code == 200, r.text
    (settled,) = seen
    bazaar = (settled.extensions or {}).get("bazaar")
    assert bazaar and bazaar["info"]["input"]["method"] == "POST"
    assert settled.resource is not None and settled.resource.url == "http://testserver/v1/page"
    assert settled.payload == sent.payload  # the signed authorization is untouched
    events = c.get("/v1/operator/stats", headers={"Authorization": "Bearer op-token"}).json()[
        "events"
    ]
    expected = "bazaar_supplied:none" if client_echoes else "bazaar_supplied:extension+resource"
    assert events.get(expected) == 1
    if client_echoes:
        assert settled.extensions == sent.extensions and settled.resource == sent.resource


def test_robots_cache_is_bounded(monkeypatch):
    import asyncio

    monkeypatch.setattr(fetch, "ROBOTS_MAX", 3)
    site = {f"o{i}.test/robots.txt": ROBOTS_OK for i in range(5)}
    reader = fetch.Fetcher("t", transport=_site(site), resolve=_public_dns)

    async def visit():
        for i in range(5):
            assert await reader._allowed(f"https://o{i}.test/page")

    asyncio.run(visit())
    assert list(reader._robots) == ["https://o2.test", "https://o3.test", "https://o4.test"]


# -- the read-only reporting credential (INFERRAIL_STATS_TOKEN) --------------------------------

STATS_TOKEN = "s" * 40


def _client_with_stats_token(tmp_path: Path, fac: FakeFacilitator):
    site = {"news.test/robots.txt": ROBOTS_OK,
            "news.test/a": httpx.Response(200, text=ARTICLE, headers=HTML)}  # fmt: skip
    settings = svc.Settings(pay_to=PAY_TO, resource_url="http://testserver/v1/page",
                            data_dir=tmp_path, operator_token="op-token",
                            stats_token=STATS_TOKEN)  # fmt: skip
    reader = fetch.Fetcher(settings.user_agent, transport=_site(site), resolve=_public_dns)
    return TestClient(svc.create_app(settings, facilitator=fac, fetcher=reader))


def test_the_reporting_token_reads_counts_but_never_wallet_addresses(tmp_path):
    c = _client_with_stats_token(tmp_path, FakeFacilitator())
    assert _paid(c, "https://news.test/a").status_code == 200
    full = c.get("/v1/operator/stats", headers={"Authorization": "Bearer op-token"}).json()
    assert len(full["reads_by_payer"]) == 1  # the operator still sees the breakdown
    r = c.get("/v1/operator/stats", headers={"Authorization": f"Bearer {STATS_TOKEN}"})
    assert r.status_code == 200
    report = r.json()
    assert "reads_by_payer" not in report
    assert report["settled_reads"] == 1 and report["distinct_payers"] == 1
    assert "funnel" in report and "by_channel" in report["funnel"]
    payer = next(iter(full["reads_by_payer"]))
    assert payer.lower() not in r.text.lower()


def test_the_reporting_token_opens_nothing_else(tmp_path):
    c = _client_with_stats_token(tmp_path, FakeFacilitator())
    auth = {"Authorization": f"Bearer {STATS_TOKEN}"}
    assert c.get("/v1/operator/rejections", headers=auth).status_code in (401, 404)
    assert c.get("/v1/operator/stats", headers={"Authorization": "Bearer wrong"}).status_code == 401


@pytest.mark.parametrize("value", ["", "short", "op-token-op-token-op-token-op-token-x"])
def test_a_weak_or_shared_reporting_token_is_ignored(value):
    env = {"BG_OPERATOR_TOKEN": "op-token-op-token-op-token-op-token-x",
           "INFERRAIL_STATS_TOKEN": value}
    assert svc._stats_token(env) is None
    assert svc._stats_token({**env, "INFERRAIL_STATS_TOKEN": STATS_TOKEN}) == STATS_TOKEN


def test_the_reporting_token_is_never_a_key_seed():
    import re

    root = Path(__file__).resolve().parents[3] / "hosted"
    uses = [p for p in root.rglob("*.py") if "INFERRAIL_STATS_TOKEN" in p.read_text()]
    assert [p.name for p in uses] == ["service.py"]
    src = (root / "web_read" / "service.py").read_text()
    assert len(re.findall(r"INFERRAIL_STATS_TOKEN", src)) == 2  # the docstring and the one read



# -- free preflight: a certain refusal before any offer, without contacting anyone ---------------


def test_a_host_known_to_refuse_by_robots_is_refused_free_before_the_offer(tmp_path):
    fac = FakeFacilitator()
    site = {"news.test/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: /private\n"),
            "news.test/a": httpx.Response(200, text=ARTICLE, headers=HTML)}  # fmt: skip
    c = _client(tmp_path, site, fac)
    # Unknown host: the ordinary offer (nothing is fetched for unpaid traffic).
    assert c.post("/v1/page", json={"url": "https://news.test/private"}).status_code == 402
    assert _paid(c, "https://news.test/a").status_code == 200  # a paid read caches robots.txt
    # Now known: the same refusal the paid read would give, free and before any 402.
    r = c.post("/v1/page", json={"url": "https://news.test/private/x"})
    assert r.status_code == 422 and r.json() == {
        "error": "disallowed_by_robots_txt", "detail": "https://news.test/private/x",
        "charged": False, "preflight": True}  # fmt: skip
    assert r.headers["cache-control"] == "no-store"
    assert c.post("/v1/page", json={"url": "https://news.test/b"}).status_code == 402  # allowed
    stats = c.get("/v1/operator/stats", headers={"Authorization": "Bearer op-token"}).json()
    assert stats["settled_reads"] == 1


def test_unpaid_preflight_never_contacts_anyone(tmp_path):
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, text="User-agent: *\nDisallow: /\n")

    async def no_dns(host: str, port: int) -> list[str]:
        raise AssertionError("unpaid traffic must not resolve names")

    settings = svc.Settings(pay_to=PAY_TO, resource_url="http://testserver/v1/page",
                            data_dir=tmp_path, operator_token="op-token")  # fmt: skip
    reader = fetch.Fetcher(settings.user_agent, transport=httpx.MockTransport(handler),
                           resolve=no_dns)  # fmt: skip
    c = TestClient(svc.create_app(settings, facilitator=FakeFacilitator(), fetcher=reader))
    for url in ("https://news.test/a", "https://other.test/", "http://10.0.0.1/", "ftp://x/"):
        c.post("/v1/page", json={"url": url})
    assert seen == []


def test_a_signed_payment_skips_preflight_so_the_attempt_is_accounted(tmp_path):
    fac = FakeFacilitator()
    c = _client(tmp_path, {}, fac)
    signed = sign_payment(decode_payment_required(c.post("/v1/page")))  # the bare offer
    r = c.post("/v1/page", json={"url": "http://localhost/"},
               headers={"PAYMENT-SIGNATURE": signed.header})  # fmt: skip
    assert r.status_code == 422 and "preflight" not in r.json()
    assert fac.calls_to("settle") == []


def test_firecrawl_formats_return_firecrawls_shape_and_the_default_is_unchanged(tmp_path):
    site = {"news.test/robots.txt": ROBOTS_OK,
            "news.test/a": httpx.Response(200, text=ARTICLE, headers=HTML)}  # fmt: skip
    fac = FakeFacilitator()
    c = _client(tmp_path, site, fac)
    plain = _paid(c, "https://news.test/a").json()
    assert "success" not in plain and "data" not in plain and "content_markdown" in plain
    # Code written for Firecrawl sends its own fields; ours ignores the ones it doesn't use.
    body = {"url": "https://news.test/a", "formats": ["markdown"], "onlyMainContent": True,
            "request_id": "fc-1"}  # fmt: skip
    unpaid = c.post("/v1/page", json=body)
    assert unpaid.status_code == 402
    signed = sign_payment(decode_payment_required(unpaid))
    r = c.post("/v1/page", json=body, headers={"PAYMENT-SIGNATURE": signed.header})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["success"] is True and "# Paying per call" in out["data"]["markdown"]
    meta = out["data"]["metadata"]
    assert meta["title"] == "Agent payments" and meta["statusCode"] == 200
    assert meta["sourceURL"] == "https://news.test/a" and meta["url"] == "https://news.test/a"
    assert "content_markdown" not in out  # the page is not sent twice
    assert out["receipt"]["price_usd"] == "0.002"
    assert out["content_sha256"] == plain["content_sha256"]
    assert len(fac.calls_to("settle")) == 2


def test_a_firecrawl_retry_recovers_the_same_shape_without_paying_again(tmp_path):
    fac = FakeFacilitator()
    c, _ = _recovering_client(tmp_path, fac)
    buyer = Account.create()
    body = {"url": "https://news.test/a", "request_id": "fc-7", "formats": ["markdown"]}
    first, _ = _buy(c, body, buyer)
    assert first.status_code == 200 and first.json()["success"] is True
    retry, _ = _buy(c, body, buyer)
    assert retry.status_code == 200 and retry.headers["x-inferrail-recovered"] == "1"
    assert retry.json()["data"]["markdown"] == first.json()["data"]["markdown"]
    assert len(fac.calls_to("settle")) == 1


@pytest.mark.parametrize("formats", [["html"], ["markdown", "html"], ["screenshot"]])
def test_firecrawl_formats_we_dont_serve_are_refused_and_never_charged(tmp_path, formats):
    fac = FakeFacilitator()
    c = _client(tmp_path, {}, fac)
    body = {"url": "https://news.test/a", "formats": formats}
    signed = sign_payment(decode_payment_required(c.post("/v1/page", json=body)))
    r = c.post("/v1/page", json=body, headers={"PAYMENT-SIGNATURE": signed.header})
    assert r.status_code == 422, r.text
    assert "formats" in r.text and not fac.calls_to("settle")  # verified at most, never settled


def test_a_retry_in_the_other_shape_is_a_new_read_never_the_wrong_shape(tmp_path):
    fac = FakeFacilitator()
    c, _ = _recovering_client(tmp_path, fac)
    buyer = Account.create()
    plain, _ = _buy(c, {"url": "https://news.test/a", "request_id": "j-1"}, buyer)
    fc, _ = _buy(c, {"url": "https://news.test/a", "request_id": "j-1", "formats": ["markdown"]},
                 buyer)  # fmt: skip
    assert "content_markdown" in plain.json() and fc.json()["success"] is True
    assert "x-inferrail-recovered" not in fc.headers and len(fac.calls_to("settle")) == 2


def test_a_get_can_ask_for_firecrawls_shape(tmp_path):
    settings = svc.Settings(pay_to=PAY_TO, resource_url="http://testserver/v1/page",
                            data_dir=tmp_path, allow_get=True)  # fmt: skip
    site = {"news.test/robots.txt": ROBOTS_OK,
            "news.test/a": httpx.Response(200, text=ARTICLE, headers=HTML)}  # fmt: skip
    reader = fetch.Fetcher(settings.user_agent, transport=_site(site), resolve=_public_dns)
    c = TestClient(svc.create_app(settings, facilitator=FakeFacilitator(), fetcher=reader))
    q = {"url": "https://news.test/a", "formats": "markdown"}
    signed = sign_payment(decode_payment_required(c.get("/v1/page", params=q)))
    r = c.get("/v1/page", params=q, headers={"PAYMENT-SIGNATURE": signed.header})
    assert r.status_code == 200, r.text
    assert "# Paying per call" in r.json()["data"]["markdown"]


def test_formats_never_reaches_the_published_or_echoed_schema(tmp_path):
    assert "formats" not in svc.PageRequest.model_json_schema()["properties"]
    c = _client(tmp_path, {}, FakeFacilitator())
    assert '"formats": ["markdown"]' in c.get("/llms.txt").text


def test_the_x402_manifest_lists_each_paid_route_of_the_openapi_description(tmp_path):
    # x402scan's fallback discovery document: {"version": 1, "resources": [absolute URLs]}.
    app, _ = _combined(tmp_path, {"READ_PAY_TO": PAY_TO})
    with TestClient(app) as c:
        r = c.get("/.well-known/x402")
        assert r.status_code == 200 and r.headers["access-control-allow-origin"] == "*"
        assert c.get("/.well-known/x402.json").json() == r.json()
        body = r.json()
        assert body["version"] == 1 and "http://testserver/read/v1/page" in body["resources"]
        paths = c.get("/openapi.json").json()["paths"]
        for url in body["resources"]:
            path = url.removeprefix("http://testserver")
            assert path in paths and "{" not in path
            assert any("x-payment-info" in op for op in paths[path].values())
            # every listed route answers an unpaid request with a payment offer, not a 404
            if "post" in paths[path] and path == "/read/v1/page":
                assert c.post(path, json={"url": "https://example.com/"}).status_code == 402


def test_robots_allows_everything_and_points_at_the_descriptions(tmp_path):
    app, _ = _combined(tmp_path, {"READ_PAY_TO": PAY_TO})
    with TestClient(app) as c:
        r = c.get("/robots.txt")
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
        assert r.text.startswith("User-agent: *\nAllow: /\n")
        assert "http://testserver/.well-known/x402" in r.text
        assert "Disallow" not in r.text
