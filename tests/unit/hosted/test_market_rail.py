"""Products sold through an API marketplace that bills its own subscribers (RapidAPI): served only
to requests carrying the gateway's proxy secret, metered only on delivery, off unless configured."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

pytest.importorskip("x402")

ROOT = Path(__file__).resolve().parents[3]
PAY_TO = "0x" + "7" * 40
SECRET = "s3cret-from-the-marketplace-dashboard"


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
domains = _load("web_read_domains", ROOT / "hosted" / "web_read" / "domains.py")
market_rail = _load("web_read_market_rail", ROOT / "hosted" / "web_read" / "market_rail.py")


def doh(fail: bool = False) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if fail:
            return httpx.Response(503)
        name = request.url.params.get("name") or ""
        if name.startswith("_dmarc."):
            ans = [{"name": name, "type": 16, "TTL": 300, "data": '"v=DMARC1; p=reject"'}]
        else:
            ans = []
        return httpx.Response(200, json={"Status": 0, "AD": False, "Answer": ans})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def app(tmp_path, fail=False, market=True):
    settings = svc.Settings(pay_to=PAY_TO, resource_url="http://testserver/v1/lookup",
                            data_dir=tmp_path / ("f" if fail else "d"))  # fmt: skip
    task = domains.domain_task(svc, b"0" * 32, client=doh(fail))
    m = market_rail.Market(secret=SECRET) if market else None
    return TestClient(svc.create_app(settings, task=task, market=m))


BODY = {"domain": "acme.com", "registration": False}


def test_a_subscriber_request_is_served_and_metered_once(tmp_path):
    r = app(tmp_path).post("/market/v1/lookup", json=BODY,
                           headers={"X-RapidAPI-Proxy-Secret": SECRET})  # fmt: skip
    assert r.status_code == 200, r.text
    assert r.json()["email"]["dmarc_policy"] == "reject"
    assert r.headers["x-rapidapi-billing"] == "results=1"
    assert r.json()["receipt"] == {"rail": "rapidapi", "product": "domain lookup",
                                   "results_billed": 1, "request_id": None}  # fmt: skip


def test_without_the_secret_nothing_is_served(tmp_path):
    c = app(tmp_path)
    for headers in ({}, {"X-RapidAPI-Proxy-Secret": "wrong" * 5}):
        r = c.post("/market/v1/lookup", json=BODY, headers=headers)
        assert r.status_code == 401 and r.json()["error"] == "marketplace_only"
        assert "x-rapidapi-billing" not in r.headers


def test_a_result_that_cannot_be_served_is_not_metered(tmp_path):
    r = app(tmp_path, fail=True).post("/market/v1/lookup", json=BODY,
                                      headers={"X-RapidAPI-Proxy-Secret": SECRET})  # fmt: skip
    assert r.status_code != 200 and r.json()["charged"] is False
    assert "x-rapidapi-billing" not in r.headers


def test_the_x402_route_still_charges_and_market_is_absent_when_off(tmp_path):
    c = app(tmp_path, market=False)
    assert c.post("/v1/lookup", json=BODY).status_code == 402
    r = c.post("/market/v1/lookup", json=BODY, headers={"X-RapidAPI-Proxy-Secret": SECRET})
    assert r.status_code == 404  # no market sub-app when the rail is off
    assert "x-rapidapi-billing" not in r.headers


def test_too_short_a_secret_is_refused():
    with pytest.raises(ValueError):
        market_rail.build(task=object(), market=market_rail.Market(secret="short"))
    cohost = _load("budget_gateway_cohost_market", ROOT / "hosted" / "budget_gateway" / "cohost.py")
    assert cohost.market_from_env({}) is None
    assert cohost.market_from_env({"RAPIDAPI_PROXY_SECRET": "short"}) is None
    assert cohost.market_from_env({"RAPIDAPI_PROXY_SECRET": SECRET}).secret == SECRET


def _origin(tmp_path, monkeypatch, on: bool):
    path = ROOT / "hosted" / "budget_gateway" / "cohost.py"
    cohost = _load("budget_gateway_cohost_market2", path)
    monkeypatch.setenv("READ_PAY_TO", PAY_TO)
    monkeypatch.setenv("READ_DATA_DIR", str(tmp_path / "read"))
    if on:
        monkeypatch.setenv("RAPIDAPI_PROXY_SECRET", SECRET)
    else:
        monkeypatch.delenv("RAPIDAPI_PROXY_SECRET", raising=False)
    trial_mod, hosted_mod = cohost.load_modules()
    hosted_settings = hosted_mod.Settings.from_env(
        {"BG_DATA_DIR": str(tmp_path / "hosted"), "BG_MOUNT_PREFIX": "/hosted",
         "BG_PUBLIC_BASE_URL": "http://testserver/hosted"}
    )  # fmt: skip
    return cohost.create_combined_app(
        tmp_path / "trial", hosted_settings, modules=(trial_mod, hosted_mod),
        web_search=None, finder=None, packages=None, domains=None, godmode=None,
    )  # fmt: skip


def test_origin_serves_the_import_spec_only_when_configured(tmp_path, monkeypatch):
    with TestClient(_origin(tmp_path, monkeypatch, on=True)) as c:
        spec = c.get("/market/openapi.json").json()
        op = spec["paths"]["/read/market/v1/page"]["post"]
        assert op["operationId"] == "readPage" and "security" not in op
        assert not any(k.startswith("x-") for k in op) and "402" not in op.get("responses", {})
        assert "requestBody" in op
        r = c.post("/read/market/v1/page", json={"url": "https://news.test/a"})
        assert r.status_code == 401  # mounted, gated by the secret
        assert "/market/" not in c.get("/openapi.json").text  # never advertised to agents
    with TestClient(_origin(tmp_path / "off", monkeypatch, on=False)) as c:
        assert c.get("/market/openapi.json").status_code == 404
