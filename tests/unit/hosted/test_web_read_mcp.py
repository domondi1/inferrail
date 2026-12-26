"""Web Read's paid MCP tool, driven over real MCP streamable HTTP (JSON-RPC).

Proves: the tool is listed with its input schema; an unpaid call returns the x402
PaymentRequired (same network, payTo and price as the HTTP route); a call paid with the x402
MCP transport (`_meta["x402/payment"]`, signed by the SDK's buyer client) delivers the page,
settles once and is recorded in the ledger; the same payment presented again is never fetched
or settled twice; a refused page cancels the payment; and nothing is mounted by default.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

pytest.importorskip("x402")
pytest.importorskip("eth_account")
pytest.importorskip("mcp")

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _x402_fake_facilitator import FakeFacilitator  # noqa: E402
from eth_account import Account  # noqa: E402
from mcp.types import LATEST_PROTOCOL_VERSION  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.routing import Mount  # noqa: E402
from x402.client import x402ClientSync  # noqa: E402
from x402.mcp import MCP_PAYMENT_META_KEY, MCP_PAYMENT_RESPONSE_META_KEY  # noqa: E402
from x402.mechanisms.evm.exact import ExactEvmScheme  # noqa: E402
from x402.schemas import PaymentRequired  # noqa: E402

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
fetch = sys.modules["web_read_fetch"]
PAY_TO = "0x" + "7" * 40
ARTICLE = (
    "<html><head><title>T</title></head><body>"
    "<main><h1>Hello</h1><p>World.</p></main></body></html>"
)
SITE = {
    "news.test/robots.txt": httpx.Response(200, text="User-agent: *\nAllow: /\n"),
    "news.test/a": httpx.Response(200, text=ARTICLE, headers={"content-type": "text/html"}),
}
HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def _site() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        r = SITE.get(f"{request.url.host}{request.url.path}")
        return (
            httpx.Response(404)
            if r is None
            else httpx.Response(r.status_code, headers=r.headers, content=r.content)
        )

    return httpx.MockTransport(handler)


async def _dns(host: str, port: int) -> list[str]:
    return ["93.184.216.34"]


@contextlib.contextmanager
def _server(
    tmp_path: Path, fac: FakeFacilitator, mcp: bool = True, credits: Any = None, **extra: str
):
    env = {
        "READ_PAY_TO": PAY_TO, "READ_RESOURCE_URL": "http://testserver/v1/page",
        "READ_DATA_DIR": str(tmp_path), "BG_OPERATOR_TOKEN": "op-token",
    }  # fmt: skip
    env |= extra
    if mcp:
        env["READ_MCP"] = "1"
    settings = svc.Settings.from_env(env)
    reader = fetch.Fetcher(settings.user_agent, transport=_site(), resolve=_dns)
    web = svc.create_app(settings, facilitator=fac, fetcher=reader, credits=credits)

    @contextlib.asynccontextmanager
    async def lifespan(_app):  # what the co-host does for the mounted tool
        if web.state.mcp is None:
            yield
            return
        async with web.state.mcp.session_manager.run():
            yield

    host = Starlette(routes=[Mount("/", app=web)], lifespan=lifespan)
    with TestClient(host) as c:
        yield c, web


def _rpc(c: TestClient, method: str, params: dict[str, Any] | None = None, id_: int = 1) -> Any:
    message = {"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}
    r = c.post("/mcp/", headers=HEADERS, json=message)
    assert r.status_code == 200, r.text
    body = r.json()
    assert "error" not in body, body
    return body["result"]


def _init(c: TestClient) -> dict[str, Any]:
    return _rpc(c, "initialize", {
        "protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {},
        "clientInfo": {"name": "test-agent", "version": "1"},
    })  # fmt: skip


def _call(
    c: TestClient, args: dict[str, Any], meta: dict[str, Any] | None = None
) -> dict[str, Any]:
    params: dict[str, Any] = {"name": "read_page", "arguments": args}
    if meta:
        params["_meta"] = meta
    return _rpc(c, "tools/call", params, id_=2)


def _payment_required(result: dict[str, Any]) -> PaymentRequired:
    sc = result.get("structuredContent")
    data = (
        sc if isinstance(sc, dict) and "accepts" in sc else json.loads(result["content"][0]["text"])
    )
    return PaymentRequired.model_validate(data)


def _pay(required: PaymentRequired, account: Any = None) -> dict[str, Any]:
    buyer = x402ClientSync()
    buyer.register(required.accepts[0].network, ExactEvmScheme(signer=account or Account.create()))
    payload = buyer.create_payment_payload(required)
    return {MCP_PAYMENT_META_KEY: payload.model_dump(by_alias=True, exclude_none=True)}


def _stats(c: TestClient) -> dict[str, Any]:
    return c.get("/v1/operator/stats", headers={"Authorization": "Bearer op-token"}).json()


def test_nothing_is_mounted_by_default(tmp_path):
    with _server(tmp_path, FakeFacilitator(), mcp=False) as (c, web):
        assert web.state.mcp is None
        assert c.post("/mcp/", headers=HEADERS, json={"jsonrpc": "2.0", "id": 1,
                      "method": "initialize", "params": {}}).status_code == 404  # fmt: skip


def test_the_tool_is_listed_with_its_input_schema(tmp_path):
    with _server(tmp_path, FakeFacilitator()) as (c, _):
        init = _init(c)
        assert init["serverInfo"]["name"] == "inferrail-web-read"
        (tool,) = _rpc(c, "tools/list")["tools"]
        assert tool["name"] == "read_page"
        assert "url" in tool["inputSchema"]["properties"]
        assert tool["inputSchema"]["required"] == ["url"]
        assert tool["title"] == "Inferrail Web Read"
        # A delivered page can use a payment or credits: never announced as read-only.
        hints = tool["annotations"]
        assert (hints["readOnlyHint"], hints["destructiveHint"], hints["openWorldHint"]) == (
            False, False, True)  # fmt: skip


def test_an_unpaid_call_gets_the_same_offer_as_the_http_route(tmp_path):
    fac = FakeFacilitator()
    with _server(tmp_path, fac) as (c, _):
        _init(c)
        result = _call(c, {"url": "https://news.test/a"})
        assert result["isError"] is True
        (accept,) = _payment_required(result).accepts
        assert (accept.network, accept.pay_to, accept.amount) == (svc.TESTNET, PAY_TO, "2000")
        assert fac.calls_to("settle") == []
        assert _stats(c)["settled_reads"] == 0


def test_a_paid_call_delivers_settles_once_and_is_recorded(tmp_path):
    fac = FakeFacilitator()
    with _server(tmp_path, fac) as (c, _):
        _init(c)
        required = _payment_required(_call(c, {"url": "https://news.test/a"}))
        result = _call(c, {"url": "https://news.test/a", "request_id": "r1"}, _pay(required))
        assert result.get("isError") in (False, None), result
        page = result["structuredContent"]
        assert "# Hello" in page["content_markdown"]
        assert page["receipt"]["price_usd"] == "0.002" and page["receipt"]["request_id"] == "r1"
        assert MCP_PAYMENT_RESPONSE_META_KEY in (result.get("_meta") or {})
        assert len(fac.calls_to("settle")) == 1
        stats = _stats(c)
        assert stats["settled_reads"] == 1 and stats["revenue_usd"] == "0.002"


def test_the_same_payment_twice_is_never_fetched_or_settled_twice(tmp_path):
    fac = FakeFacilitator()
    with _server(tmp_path, fac) as (c, _):
        _init(c)
        required = _payment_required(_call(c, {"url": "https://news.test/a"}))
        meta = _pay(required)
        first = _call(c, {"url": "https://news.test/a"}, meta)
        assert first.get("isError") in (False, None)
        _call(c, {"url": "https://news.test/a"}, meta)  # replayed payment
        assert len(fac.settled_nonces) == 1
        assert _stats(c)["settled_reads"] == 1


def test_a_refused_page_cancels_the_payment(tmp_path):
    fac = FakeFacilitator()
    with _server(tmp_path, fac) as (c, _):
        _init(c)
        required = _payment_required(_call(c, {"url": "https://news.test/missing"}))
        result = _call(c, {"url": "https://news.test/missing"}, _pay(required))
        assert result["isError"] is True
        assert fac.calls_to("settle") == []
        assert _stats(c)["settled_reads"] == 0


class _CdpLike400(FakeFacilitator):
    """Answers verify the way the CDP facilitator does for an unfunded payment: HTTP 400, which
    the SDK's HTTP client raises as ValueError (observed in production, 2026-11-20)."""

    async def verify(self, payload, requirements):  # type: ignore[override]
        raise ValueError(
            'Facilitator verify failed (400): {"invalidMessage":"contract call failed",'
            '"invalidReason":"insufficient_funds","isValid":false,"payer":"0xabc"}'
        )


class _SettleDown(FakeFacilitator):
    async def settle(self, payload, requirements):  # type: ignore[override]
        raise ValueError("Facilitator settle failed (503): upstream unavailable")


def test_a_facilitator_400_on_verify_is_a_payment_refusal_with_its_reason_not_an_error(tmp_path):
    fac = _CdpLike400()
    with _server(tmp_path, fac) as (c, _):
        _init(c)
        required = _payment_required(_call(c, {"url": "https://news.test/a"}))
        result = _call(c, {"url": "https://news.test/a"}, _pay(required))
        assert result["isError"] is True
        assert "Internal Server Error" not in json.dumps(result)
        refused = _payment_required(result)
        assert refused.error == "insufficient_funds"
        assert refused.accepts  # the buyer can pay again with a funded wallet
        stats = _stats(c)
        assert stats["settled_reads"] == 0
        assert stats["events"].get("payment_attempt:mcp") == 1
        assert stats["events"].get("payment_rejected:mcp") == 1
        assert stats["events"].get("attempt_failed:mcp:insufficient_funds") == 1


def test_a_facilitator_outage_at_settlement_is_reported_not_an_internal_error(tmp_path):
    fac = _SettleDown()
    with _server(tmp_path, fac) as (c, _):
        _init(c)
        required = _payment_required(_call(c, {"url": "https://news.test/a"}))
        result = _call(c, {"url": "https://news.test/a"}, _pay(required))
        assert result["isError"] is True
        assert "Internal Server Error" not in json.dumps(result)
        assert _stats(c)["settled_reads"] == 0  # delivered but not settled: never counted as a sale


def test_a_paid_mcp_call_is_counted_as_an_mcp_payment_attempt(tmp_path):
    with _server(tmp_path, FakeFacilitator()) as (c, _):
        _init(c)
        required = _payment_required(_call(c, {"url": "https://news.test/a"}))
        _call(c, {"url": "https://news.test/a"}, _pay(required))
        events = _stats(c)["events"]
        assert events.get("payment_attempt:mcp") == 1 and "payment_rejected:mcp" not in events


def test_the_mcp_settle_call_carries_the_tools_discovery_metadata(tmp_path):
    seen: list = []
    fac = FakeFacilitator(on_settle=lambda payload: seen.append(payload))
    with _server(tmp_path, fac) as (c, _):
        _init(c)
        required = _payment_required(_call(c, {"url": "https://news.test/a"}))
        meta = _pay(required)
        meta[MCP_PAYMENT_META_KEY].pop("extensions", None)  # a client that doesn't echo them
        meta[MCP_PAYMENT_META_KEY].pop("resource", None)
        result = _call(c, {"url": "https://news.test/a"}, meta)
        assert result.get("isError") in (False, None), result
        (settled,) = seen
        assert settled.resource is not None and settled.resource.url == "mcp://tool/read_page"
        bazaar = (settled.extensions or {}).get("bazaar")
        assert bazaar and bazaar["info"]["input"]["toolName"] == "read_page"


def _status_on(c: TestClient, host: str) -> int:
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    return c.post("/mcp/", headers={**HEADERS, "host": host}, json=message).status_code


def test_an_extra_hostname_is_refused_until_it_is_configured(tmp_path):
    with _server(tmp_path, FakeFacilitator()) as (c, _):
        assert _status_on(c, "testserver") == 200
        assert _status_on(c, "api.example.test") == 421


def test_a_configured_hostname_sells_the_same_offer_and_settles_once(tmp_path):
    fac = FakeFacilitator()
    with _server(tmp_path, fac, PUBLIC_EXTRA_HOSTS=" API.example.test ") as (c, _):
        assert _status_on(c, "testserver") == 200
        assert _status_on(c, "other.example.test") == 421
        c.headers["host"] = "api.example.test"
        _init(c)
        required = _payment_required(_call(c, {"url": "https://news.test/a"}))
        assert str(required.resource.url) == "mcp://tool/read_page"  # no hostname in the offer
        meta = _pay(required)
        paid = _call(c, {"url": "https://news.test/a", "request_id": "r"}, meta)
        assert paid.get("isError") is not True
        c.headers["host"] = "testserver"  # the same payment on the other hostname
        _call(c, {"url": "https://news.test/a", "request_id": "r"}, meta)
        assert _stats(c)["settled_reads"] == 1
        assert len(fac.calls_to("settle")) == 1


def test_a_malformed_extra_hostname_is_left_out_and_never_stops_the_service(tmp_path, caplog):
    bad = ["https://api.a.test", "api.a.test/x", "*", "*.a.test", "api.a.test:443", "localhost",
           "api a.test", "api.a.test;b.a.test", "a..test", "api.a.test.", "10.0.0.1",
           "é.test"]  # fmt: skip
    hosts = ",".join([*bad, "ok.a.test"])
    with _server(tmp_path, FakeFacilitator(), PUBLIC_EXTRA_HOSTS=hosts) as (c, _):
        assert _status_on(c, "testserver") == 200 and _status_on(c, "ok.a.test") == 200
        assert _status_on(c, "api.a.test") == 421
    assert caplog.text.count("ignored, not a plain hostname") == len(bad)


class _Credits:
    """The host's credits adapter over a real workspace ledger, as in the credits tests."""

    units_per_result = 2
    top_up = {"x402": "POST https://h.test/hosted/v1/credits/x402"}

    def __init__(self, path: Path, credits: int) -> None:
        ws = sys.modules.get("workspaces") or _load(
            "workspaces", ROOT / "hosted" / "budget_gateway" / "workspaces.py"
        )
        self.ledger = ws.WorkspaceLedger(path / "w.sqlite3", free_runs_per_month=1000)
        self.workspace, self.key = self.ledger.create_workspace()
        if credits:
            self.ledger.grant("x402", "pay-1", self.workspace, credits, 1)

    def authenticate(self, key):
        return self.ledger.authenticate(key)

    def hold(self, workspace_id, ref, units, fresh_after_s=None):
        return self.ledger.hold_spend(workspace_id, ref, units, fresh_after_s)

    def finish(self, ref, delivered):
        self.ledger.finish_spend(ref, delivered)


@pytest.mark.parametrize("header", ["authorization", "x-api-key"])
def test_a_connected_key_reads_from_its_credits_and_pays_nothing_else(tmp_path, header):
    fac, credits = FakeFacilitator(), _Credits(tmp_path, 10)
    with _server(tmp_path, fac, credits=credits) as (c, _):
        c.headers[header] = f"Bearer {credits.key}" if header == "authorization" else credits.key
        _init(c)
        first = _call(c, {"url": "https://news.test/a", "request_id": "r1"})
        assert first.get("isError") is not True
        receipt = first["structuredContent"]["receipt"]
        assert (receipt["rail"], receipt["credits_charged"], receipt["credits_remaining"]) == (
            "credits", 2, 8)  # fmt: skip
        again = _call(c, {"url": "https://news.test/a", "request_id": "r1"})
        assert again["structuredContent"]["receipt"]["recovered"] is True
        refused = _call(c, {"url": "https://news.test/missing"})
        assert refused["isError"] is True and refused["structuredContent"]["charged"] is False
        last = _call(c, {"url": "https://news.test/a", "request_id": "r2"})
        assert last["structuredContent"]["receipt"]["credits_remaining"] == 6
    assert fac.calls == []  # no payment was asked for, checked or settled


def test_a_key_without_credits_or_with_a_typo_is_told_so_and_never_charged(tmp_path):
    fac, credits = FakeFacilitator(), _Credits(tmp_path, 0)
    with _server(tmp_path, fac, credits=credits) as (c, _):
        for key, error in ((credits.key, "insufficient_credits"),
                           ("irw_wrong", "workspace_key_required")):  # fmt: skip
            c.headers["authorization"] = f"Bearer {key}"
            result = _call(c, {"url": "https://news.test/a"})
            assert result["isError"] is True
            row = result["structuredContent"]
            assert (row["error"], row["charged"]) == (error, False)
    assert fac.calls == []


def test_paying_clients_are_unchanged_by_the_credits_route(tmp_path):
    fac, credits = FakeFacilitator(), _Credits(tmp_path, 10)
    with _server(tmp_path, fac, credits=credits) as (c, _):
        c.headers["authorization"] = "Bearer someone-elses-token"  # not ours: ignored as before
        meta = _pay(_payment_required(_call(c, {"url": "https://news.test/a"})))
        c.headers["authorization"] = f"Bearer {credits.key}"  # a payment sent with a key is used
        paid = _call(c, {"url": "https://news.test/a"}, meta)
        assert paid["structuredContent"]["receipt"]["payment_ref"]
        assert len(fac.calls_to("settle")) == 1
        left = _call(c, {"url": "https://news.test/a", "request_id": "x"})
        assert left["structuredContent"]["receipt"]["credits_remaining"] == 8


def test_a_key_never_falls_back_to_a_payment_offer(tmp_path):
    fac = FakeFacilitator()
    with _server(tmp_path, fac) as (c, _):  # this host has no credits route
        c.headers["authorization"] = "Bearer irw_anything"
        result = _call(c, {"url": "https://news.test/a"})
        assert result["isError"] is True and "accepts" not in result["structuredContent"]
        assert result["structuredContent"]["error"] == "credits_unavailable"
    credits = _Credits(tmp_path / "b", 10)
    with _server(tmp_path / "b", fac, credits=credits) as (c, _):
        c.headers["authorization"] = "Bearer a-gateway-token"  # not ours; our key is next to it
        c.headers["x-api-key"] = credits.key
        paid = _call(c, {"url": "https://news.test/a"})
        assert paid["structuredContent"]["receipt"]["rail"] == "credits"
        credits.ledger.rotate_key(credits.workspace)  # the old key stops working at once
        gone = _call(c, {"url": "https://news.test/a"})["structuredContent"]
        assert (gone["error"], gone["charged"]) == ("workspace_key_required", False)
        assert "accepts" not in gone
    assert fac.calls == []


def test_one_customer_never_sees_or_pays_for_anothers_result(tmp_path):
    credits = _Credits(tmp_path, 10)
    other, other_key = credits.ledger.create_workspace()
    credits.ledger.grant("x402", "pay-2", other, 4, 1)
    same = {"url": "https://news.test/a", "request_id": "same"}
    with _server(tmp_path, FakeFacilitator(), credits=credits) as (c, _):
        left = []
        for key in (credits.key, other_key, credits.key):
            c.headers["authorization"] = f"Bearer {key}"
            receipt = _call(c, same)["structuredContent"]["receipt"]
            left.append((receipt["credits_remaining"], receipt.get("recovered", False)))
        assert left == [(8, False), (2, False), (8, True)]


def test_simultaneous_retries_charge_once(tmp_path):
    credits = _Credits(tmp_path, 10)
    with _server(tmp_path, FakeFacilitator(), credits=credits) as (c, _):
        c.headers["authorization"] = f"Bearer {credits.key}"
        args = {"url": "https://news.test/a", "request_id": "r"}
        with ThreadPoolExecutor(8) as pool:
            rows = [r["structuredContent"] for r in pool.map(lambda _: _call(c, args), range(8))]
        assert any("receipt" in r for r in rows)
        assert {r.get("error") for r in rows} <= {None, "in_progress", "already_paid"}
        after = _call(c, {"url": "https://news.test/a", "request_id": "r2"})
        assert after["structuredContent"]["receipt"]["credits_remaining"] == 6  # 10 - 2 - 2


def test_a_crash_while_reading_returns_the_credits_and_no_details(tmp_path, caplog):
    credits = _Credits(tmp_path, 10)
    caplog.set_level("DEBUG")
    with _server(tmp_path, FakeFacilitator(), credits=credits) as (c, web):
        c.headers["authorization"] = f"Bearer {credits.key}"
        task, real = web.state.task, web.state.task.deliver

        async def broken(*_a, **_k):
            raise RuntimeError(f"secret {credits.key}")

        object.__setattr__(task, "deliver", broken)
        result = _call(c, {"url": "https://news.test/a"})
        assert result["structuredContent"] == {"error": "internal_error", "charged": False}
        object.__setattr__(task, "deliver", real)
        ok = _call(c, {"url": "https://news.test/a"})
        assert ok["structuredContent"]["receipt"]["credits_remaining"] == 8
        stats = json.dumps(_stats(c))
    # The key is in no log line, no answer, no statistic and no file the service writes.
    assert credits.key not in caplog.text + json.dumps([result, ok]) + stats
    for file in tmp_path.rglob("*"):
        assert not file.is_file() or credits.key.encode() not in file.read_bytes(), file.name


@pytest.mark.parametrize("name,form", [
    ("authorization", "{}"), ("authorization", "bearer  {}"), ("authorization", "Bearer\t{}"),
    ("authorization", "Token {}"), ("authorization", 'Bearer "{}"'), ("x-api-key", "Bearer {}"),
    ("x-api-key", "'{}'"),
])  # fmt: skip
def test_a_key_pasted_the_wrong_way_still_uses_its_credits_never_a_wallet(tmp_path, name, form):
    fac, credits = FakeFacilitator(), _Credits(tmp_path, 10)
    with _server(tmp_path, fac, credits=credits) as (c, _):
        c.headers[name] = form.format(credits.key)
        row = _call(c, {"url": "https://news.test/a"})["structuredContent"]
        assert row["receipt"]["credits_remaining"] == 8
        c.headers[name] = form.format("irw_")  # cut off: refused, and still no offer
        cut = _call(c, {"url": "https://news.test/a"})["structuredContent"]
        assert cut["error"] == "workspace_key_required" and "accepts" not in cut
    assert fac.calls == []


def test_invalid_arguments_with_a_key_are_free_and_say_so(tmp_path):
    credits = _Credits(tmp_path, 10)
    with _server(tmp_path, FakeFacilitator(), credits=credits) as (c, _):
        c.headers["authorization"] = f"Bearer {credits.key}"
        result = _call(c, {"url": "https://news.test/a", "request_id": "x" * 500})
        assert result["structuredContent"] == {"error": "invalid_request", "charged": False}
