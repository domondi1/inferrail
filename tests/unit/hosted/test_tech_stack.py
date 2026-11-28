"""Inferrail Tech Stack: the technologies a website runs, with evidence, sold like every other
task. Charged only when something is detected; an unreadable site is free."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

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
techstack = _load("web_read_techstack", ROOT / "hosted" / "web_read" / "techstack.py")
market_rail = _load("web_read_market_rail", ROOT / "hosted" / "web_read" / "market_rail.py")

PAGE = (
    "<html><head><script id='__NEXT_DATA__'></script>"
    "<script src='https://js.stripe.com/v3'></script></head><body>Hi</body></html>"
)


class Reader:
    def __init__(self, html=PAGE, refuse=None, headers=None):
        self.html, self.refuse, self.headers, self.urls = html, refuse, {}, []
        vercel = {"server": "Vercel", "x-vercel-id": "iad1"}
        self.sent = vercel if headers is None else headers

    async def fetch(self, url):
        self.urls.append(url)
        if self.refuse:
            raise svc.fetch.Refused(self.refuse, "nope")
        self.headers[url] = self.sent
        return SimpleNamespace(final_url=url, body=self.html.encode(), encoding="utf-8")


def call(tmp_path, reader, body):
    settings = svc.Settings(pay_to=PAY_TO, resource_url="http://testserver/v1/detect",
                            data_dir=tmp_path, price_usd="0.003")  # fmt: skip
    task = techstack.tech_task(svc, b"0" * 32, reader=reader)
    c = TestClient(svc.create_app(settings, task=task, market=market_rail.Market(secret=SECRET)))
    return c, c.post("/market/v1/detect", json=body, headers={"X-RapidAPI-Proxy-Secret": SECRET})


def test_detects_with_evidence_and_bills_once(tmp_path):
    reader = Reader()
    _, r = call(tmp_path, reader, {"url": "example.com"})
    assert r.status_code == 200, r.text
    row = r.json()
    names = {t["name"] for t in row["technologies"]}
    assert {"Next.js", "Stripe", "Vercel"} <= names
    assert all(t["evidence"] for t in row["technologies"])
    assert row["domain"] == "example.com" and row["server"] == "Vercel"
    assert reader.urls == ["https://example.com/"]  # a bare domain becomes https://.../
    assert r.headers["x-rapidapi-billing"] == "results=1"


def test_nothing_detected_or_unreadable_is_free(tmp_path):
    plain = Reader(html="<html><body>plain</body></html>", headers={})
    _, r = call(tmp_path / "a", plain, {"url": "a.com"})
    assert r.status_code == 404 and r.json()["error"] == "nothing_detected"
    assert "x-rapidapi-billing" not in r.headers
    _, r = call(tmp_path / "b", Reader(refuse="blocked_by_robots"), {"url": "b.com"})
    assert r.status_code != 200 and r.json()["charged"] is False
    assert "x-rapidapi-billing" not in r.headers


def test_the_paid_route_quotes_the_price_and_rejects_bad_input(tmp_path):
    c, _ = call(tmp_path, Reader(), {"url": "example.com"})
    assert c.post("/v1/detect", json={"url": "example.com"}).status_code == 402
    bad = c.post("/market/v1/detect", json={"url": "a b"},
                 headers={"X-RapidAPI-Proxy-Secret": SECRET})  # fmt: skip
    assert bad.status_code == 422 and "x-rapidapi-billing" not in bad.headers
    assert "$0.003 per site where technologies are detected" in c.get("/llms.txt").text


def test_header_fetcher_is_web_reads_reader():
    r = techstack.header_fetcher(svc.fetch, svc.Settings.user_agent)
    assert isinstance(r, svc.fetch.Fetcher) and r.headers == {}


def test_cohost_mounts_tech_stack_only_when_configured(tmp_path):
    cohost = _load("budget_gateway_cohost_tech", ROOT / "hosted" / "budget_gateway" / "cohost.py")

    class Hosted:
        public_base_url = "https://h.test/hosted"
        x402_network = "eip155:84532"
        x402_pay_to = "0x" + "1" * 40
        data_dir = str(tmp_path / "hosted")

    assert cohost.tech_stack_from_env(Hosted, env={}) is None
    env = {"TECH_PAY_TO": PAY_TO, "TECH_X402": "1", "TECH_RETRY_SECRET": "r" * 32}
    _, settings = cohost.tech_stack_from_env(Hosted, env=env)
    assert settings.resource_url == "https://h.test/tech/v1/detect"
    assert settings.price_usd == "0.003"
    op = cohost._tech_paths(settings)["/tech/v1/detect"]["post"]
    assert op["x-payment-info"]["price"]["amount"] == "0.003"
