"""Robust Read as its own paid MCP tool (`robust_read`, on with ROBUST_MCP=1 and x402), over real
MCP streamable HTTP. Web Read's tool keeps its name and server identity."""

from __future__ import annotations

import contextlib
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("x402")
pytest.importorskip("eth_account")
pytest.importorskip("mcp")

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _x402_fake_facilitator import FakeFacilitator  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.routing import Mount  # noqa: E402
from test_web_read_mcp import (  # noqa: E402
    HEADERS,
    ROOT,
    _dns,
    _init,
    _load,
    _pay,
    _payment_required,
    _rpc,
    _site,
    fetch,
    svc,
)

robust = sys.modules.get("web_read_robust") or _load(
    "web_read_robust", ROOT / "hosted" / "web_read" / "robust.py"
)
PAY_TO = "0x" + "8" * 40


@contextlib.contextmanager
def _server(tmp_path: Path, fac: FakeFacilitator, mcp: bool = True):
    env = {"ROBUST_PAY_TO": PAY_TO, "ROBUST_RESOURCE_URL": "http://testserver/v1/read",
           "ROBUST_DATA_DIR": str(tmp_path), "ROBUST_PRICE_USD": "0.009",
           **({"ROBUST_MCP": "1"} if mcp else {})}  # fmt: skip
    settings = svc.Settings.from_env(env, prefix="ROBUST_")
    reader = fetch.Fetcher(settings.user_agent, transport=_site(), resolve=_dns)
    task = robust.robust_task(svc, b"s" * 32, reader=reader)
    web = svc.create_app(settings, facilitator=fac, task=task, fetcher=reader)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        if web.state.mcp is None:
            yield
            return
        async with web.state.mcp.session_manager.run():
            yield

    with TestClient(Starlette(routes=[Mount("/", app=web)], lifespan=lifespan)) as c:
        yield c, web, settings


def _call(c, args, meta=None):
    params = {"name": "robust_read", "arguments": args, **({"_meta": meta} if meta else {})}
    return _rpc(c, "tools/call", params, id_=2)


def test_robust_read_is_its_own_mcp_tool(tmp_path):
    with _server(tmp_path, FakeFacilitator()) as (c, _, _s):
        assert _init(c)["serverInfo"]["name"] == "inferrail-robust-read"
        (tool,) = _rpc(c, "tools/list")["tools"]
        assert tool["name"] == "robust_read" and "url" in tool["inputSchema"]["properties"]
        assert "cheapest legitimate method" in tool["description"]


def test_an_unpaid_call_gets_the_robust_price_and_a_paid_one_delivers_once(tmp_path):
    fac = FakeFacilitator()
    with _server(tmp_path, fac) as (c, _, _s):
        _init(c)
        required = _payment_required(_call(c, {"url": "https://news.test/a"}))
        (accept,) = required.accepts
        assert (accept.pay_to, accept.amount) == (PAY_TO, "9000")
        assert fac.calls_to("settle") == []
        result = _call(c, {"url": "https://news.test/a", "request_id": "r1"}, _pay(required))
        assert result.get("isError") in (False, None), result
        row = result["structuredContent"]
        assert row["method"] == "http" and "# Hello" in row["content_markdown"]
        assert len(fac.calls_to("settle")) == 1


def test_a_source_no_method_can_read_cancels_the_payment(tmp_path):
    fac = FakeFacilitator()
    with _server(tmp_path, fac) as (c, _, _s):
        _init(c)
        required = _payment_required(_call(c, {"url": "https://news.test/missing"}))
        result = _call(c, {"url": "https://news.test/missing"}, _pay(required))
        assert result["isError"] is True and fac.calls_to("settle") == []


def test_off_by_default_and_named_in_the_guide_when_on(tmp_path):
    with _server(tmp_path, FakeFacilitator(), mcp=False) as (c, web, _s):
        assert web.state.mcp is None
        assert c.post("/mcp/", headers=HEADERS, json={"jsonrpc": "2.0", "id": 1,
                      "method": "initialize", "params": {}}).status_code == 404  # fmt: skip
        assert "MCP tool" not in c.get("/llms.txt").text
    with _server(tmp_path, FakeFacilitator()) as (c, _, _s):
        assert "robust_read(url, request_id?)" in c.get("/llms.txt").text
