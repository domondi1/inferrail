"""What a prepaid credit purchase owes: every credit bought buys reads, and nothing else takes them.

A $2 bundle grants 2,000 credits; a standard Web Read page costs 2 on delivery. So the buyer can
read exactly 1,000 pages, whatever happens between: refused pages, retries, concurrent reads,
restarts. Credits never expire and only the workspace's own key spends them.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

pytest.importorskip("x402")

ROOT = Path(__file__).resolve().parents[3]
PAY_TO = "0x" + "7" * 40
HTML = {"content-type": "text/html; charset=utf-8"}
BUNDLE_CREDITS, PER_PAGE = 2000, 2


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


svc = _load("web_read_service", ROOT / "hosted" / "web_read" / "service.py")
fetch = sys.modules["web_read_fetch"]
ws = _load("workspaces", ROOT / "hosted" / "budget_gateway" / "workspaces.py")


def _page(n: str) -> str:
    return (
        f"<html><head><title>Page {n}</title></head><body><main><h1>Page {n}</h1>"
        + ("<p>Agents pay for results, not subscriptions.</p>" * 3)
        + "</main></body></html>"
    )


def _site() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        if path.startswith("/p/"):
            return httpx.Response(200, text=_page(path[3:]), headers=HTML)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


async def _dns(host: str, port: int) -> list[str]:
    return ["93.184.216.34"]


class Credits:
    """The cohost adapter's shape (cohost.HostedCredits) over a real WorkspaceLedger."""

    units_per_result = PER_PAGE
    top_up = {"x402": "POST https://h.test/hosted/v1/credits/x402/bundle"}

    def __init__(self, ledger):
        self.ledger = ledger

    def authenticate(self, key):
        return self.ledger.authenticate(key)

    def hold(self, workspace_id, ref, units, fresh_after_s=None):
        return self.ledger.hold_spend(workspace_id, ref, units, fresh_after_s)

    def finish(self, ref, delivered):
        self.ledger.finish_spend(ref, delivered)


def _app(tmp_path, ledger, recovery_s=600):
    settings = svc.Settings(pay_to=PAY_TO, resource_url="http://testserver/v1/page",
                            data_dir=tmp_path / "read", operator_token="op",
                            recovery_s=recovery_s)  # fmt: skip
    reader = fetch.Fetcher(settings.user_agent, transport=_site(), resolve=_dns)
    return svc.create_app(settings, fetcher=reader, credits=Credits(ledger))


@pytest.fixture
def bought(tmp_path):
    """A workspace that bought one $2 bundle (granted exactly as the settle hook does)."""
    ledger = ws.WorkspaceLedger(tmp_path / "w.sqlite3", free_runs_per_month=1000)
    workspace, key = ledger.create_workspace()
    assert ledger.grant("x402", "bundle-1", workspace, BUNDLE_CREDITS, 200)
    assert not ledger.grant("x402", "bundle-1", workspace, BUNDLE_CREDITS, 200)  # never twice
    return ledger, workspace, key


def _read(c, key, url, request_id=None):
    body = {"url": url, **({"request_id": request_id} if request_id else {})}
    return c.post("/credits/v1/page", json=body, headers={"authorization": f"Bearer {key}"})


def test_a_bundle_reads_exactly_1000_pages_then_asks_for_more_without_charging(tmp_path, bought):
    ledger, workspace, key = bought
    c = TestClient(_app(tmp_path, ledger))
    for i in range(1000):
        r = _read(c, key, f"https://site{i % 50}.test/p/{i}")
        assert r.status_code == 200, (i, r.text)
        assert r.json()["receipt"]["credits_charged"] == PER_PAGE
        if i in (0, 499, 998):
            assert ledger.balance(workspace) == BUNDLE_CREDITS - PER_PAGE * (i + 1)
    assert ledger.balance(workspace) == 0
    more = _read(c, key, "https://site0.test/p/1000")
    assert more.status_code == 402 and more.json()["charged"] is False
    assert more.json()["error"] == "insufficient_credits" and ledger.balance(workspace) == 0


def test_refused_pages_cost_nothing_so_the_full_entitlement_is_still_there(tmp_path, bought):
    ledger, workspace, key = bought
    c = TestClient(_app(tmp_path, ledger))
    for i in range(25):
        r = _read(c, key, f"https://site.test/missing/{i}")
        assert r.status_code >= 400 and r.json()["charged"] is False
    assert ledger.balance(workspace) == BUNDLE_CREDITS


def test_a_retry_of_one_request_is_charged_once(tmp_path, bought):
    ledger, workspace, key = bought
    c = TestClient(_app(tmp_path, ledger))
    for _ in range(3):
        assert _read(c, key, "https://site.test/p/1", request_id="job-1").status_code == 200
    assert ledger.balance(workspace) == BUNDLE_CREDITS - PER_PAGE


def test_concurrent_reads_never_overspend_or_double_charge(tmp_path, bought):
    """40 reads at once, 10 of them retries of one request: 31 distinct results, 31 charges."""
    ledger, workspace, key = bought
    app = _app(tmp_path, ledger)

    async def burst() -> list[int]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            auth = {"authorization": f"Bearer {key}"}

            async def one(url, rid=None):
                body = {"url": url, **({"request_id": rid} if rid else {})}
                return (await c.post("/credits/v1/page", json=body, headers=auth)).status_code

            jobs = [one(f"https://s{i}.test/p/{i}") for i in range(30)]
            jobs += [one("https://same.test/p/x", "job-x") for _ in range(10)]
            return list(await asyncio.gather(*jobs))

    codes = asyncio.run(burst())
    assert codes.count(200) >= 31 and set(codes) <= {200, 409}  # 409 = same request in flight
    assert ledger.balance(workspace) == BUNDLE_CREDITS - 31 * PER_PAGE


def test_credits_survive_a_restart_and_a_read_cut_off_by_one_is_released(tmp_path, bought):
    ledger, workspace, key = bought
    c = TestClient(_app(tmp_path, ledger))
    assert _read(c, key, "https://site.test/p/1").status_code == 200
    ledger.hold_spend(workspace, "web-read:crashed", PER_PAGE)  # in flight when the process died
    restarted = ws.WorkspaceLedger(tmp_path / "w.sqlite3", free_runs_per_month=1000)
    restarted.release_orphaned_holds()
    assert restarted.balance(workspace) == BUNDLE_CREDITS - PER_PAGE
    c2 = TestClient(_app(tmp_path, restarted))
    assert _read(c2, key, "https://site.test/p/2").status_code == 200
    assert restarted.balance(workspace) == BUNDLE_CREDITS - 2 * PER_PAGE


def test_credits_do_not_expire(tmp_path, bought, monkeypatch):
    ledger, workspace, key = bought
    later = time.time() + 5 * 365 * 86400
    monkeypatch.setattr(time, "time", lambda: later)
    assert ledger.balance(workspace) == BUNDLE_CREDITS
    assert (
        _read(TestClient(_app(tmp_path, ledger)), key, "https://site.test/p/1").status_code == 200
    )


def test_only_the_workspace_key_spends_its_credits(tmp_path, bought):
    ledger, workspace, key = bought
    c = TestClient(_app(tmp_path, ledger))
    _, other_key = ledger.create_workspace()
    for bad in (other_key, "irw_guess", key + "x"):
        r = _read(c, bad, "https://site.test/p/1")
        assert r.status_code in (401, 402) and r.json()["charged"] is False
    assert ledger.balance(workspace) == BUNDLE_CREDITS


def test_reading_the_same_page_again_later_is_a_new_read_not_a_refusal(
    tmp_path, bought, monkeypatch
):
    """A retry inside the recovery window is answered free; after it, the same URL (no
    request_id) is a new read, as on the per-page x402 route. It must never be refused
    forever: that would strand the credits of a buyer that re-reads pages it monitors."""
    ledger, workspace, key = bought
    c = TestClient(_app(tmp_path, ledger, recovery_s=600))
    assert _read(c, key, "https://site.test/p/1").status_code == 200
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 3600)
    again = _read(c, key, "https://site.test/p/1")
    assert again.status_code == 200, again.text
    assert again.json()["receipt"]["credits_charged"] == PER_PAGE
    assert ledger.balance(workspace) == BUNDLE_CREDITS - 2 * PER_PAGE
