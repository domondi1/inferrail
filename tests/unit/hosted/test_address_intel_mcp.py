"""Address Intelligence as its own paid MCP tool (`address_intelligence`, on with INTEL_MCP=1 and
x402), over real MCP streamable HTTP."""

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
from test_address_intel import (  # noqa: E402
    BUYER,
    NOBODY,
    PAY_TO,
    SECRET,
    UPLOAD,
    _upload,
    intel,
    snapshot,
    svc,
)
from test_web_read_mcp import HEADERS, _init, _pay, _payment_required, _rpc  # noqa: E402


@contextlib.contextmanager
def _server(tmp_path: Path, fac: FakeFacilitator, mcp: bool = True):
    env = {"INTEL_PAY_TO": PAY_TO, "INTEL_X402": "1", "INTEL_PRICE_USD": "0.01",
           "INTEL_RESOURCE_URL": "http://testserver/v1/address", "INTEL_DATA_DIR": str(tmp_path),
           **({"INTEL_MCP": "1"} if mcp else {})}  # fmt: skip
    settings = svc.Settings.from_env(env, prefix="INTEL_")
    store = intel.Store(tmp_path)
    web = svc.create_app(settings, facilitator=fac, task=intel.intel_task(svc, SECRET, store))
    app = intel.intel_app(web, store, UPLOAD, "/intel", {},
                          intel._Usage(tmp_path / "usage.sqlite3"))  # fmt: skip

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        if web.state.mcp is None:
            yield
            return
        async with web.state.mcp.session_manager.run():
            yield

    routes = [Mount("/intel", app=app), Mount("/", app=app)]  # uploads, then the MCP helpers' path
    with TestClient(Starlette(routes=routes, lifespan=lifespan)) as c:
        assert _upload(c, snapshot(tmp_path / "new.sqlite3")).status_code == 200
        yield c, web


def _call(c, args, meta=None):
    params = {"name": "address_intelligence", "arguments": args,
              **({"_meta": meta} if meta else {})}  # fmt: skip
    return _rpc(c, "tools/call", params, id_=2)


def test_it_is_its_own_mcp_tool_and_states_the_lag(tmp_path):
    with _server(tmp_path, FakeFacilitator()) as (c, _):
        _init(c)
        (tool,) = _rpc(c, "tools/list")["tools"]
        assert tool["name"] == "address_intelligence"
        assert "address" in tool["inputSchema"]["properties"]
        assert "7 to 14 days behind" in tool["description"]


def test_an_unpaid_call_gets_the_price_and_a_paid_one_settles_once(tmp_path):
    fac = FakeFacilitator()
    with _server(tmp_path, fac) as (c, _):
        _init(c)
        required = _payment_required(_call(c, {"address": BUYER}))
        (accept,) = required.accepts
        assert (accept.pay_to, accept.amount) == (PAY_TO, "10000")
        assert fac.calls_to("settle") == []
        result = _call(c, {"address": BUYER, "request_id": "r1"}, _pay(required))
        assert result.get("isError") in (False, None), result
        assert result["structuredContent"]["address"] == BUYER
        assert len(fac.calls_to("settle")) == 1


def test_an_unobserved_address_is_never_charged(tmp_path):
    fac = FakeFacilitator()
    with _server(tmp_path, fac) as (c, _):
        _init(c)
        required = _payment_required(_call(c, {"address": BUYER}))
        result = _call(c, {"address": NOBODY}, _pay(required))
        assert result["isError"] is True and fac.calls_to("settle") == []


def test_off_by_default(tmp_path):
    with _server(tmp_path, FakeFacilitator(), mcp=False) as (c, web):
        assert web.state.mcp is None
        assert c.post("/mcp/", headers=HEADERS, json={"jsonrpc": "2.0", "id": 1,
                      "method": "initialize", "params": {}}).status_code == 404  # fmt: skip
