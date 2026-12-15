"""Per-integration funnel (`x-inferrail-source`): a labelled integration's workspaces are marked
when the integration checks a key, when a credits read finds too few credits, and when a page is
delivered; the operator report follows those workspaces to funding, repeat use and cash. Marks
are payload-free (workspace id, day, kind), only for the fixed set of labels, and internal
workspaces stay out of the report."""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path
from types import ModuleType

import httpx
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
HOSTED = ROOT / "hosted" / "budget_gateway"
DIFY = {"x-inferrail-source": "dify"}


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def mods():
    _load("workspaces", HOSTED / "workspaces.py")
    _load("stripe_checkout", HOSTED / "stripe_checkout.py")
    _load("chain_check", HOSTED / "chain_check.py")
    _load("report", HOSTED / "report.py")
    return _load("budget_gateway_service", HOSTED / "service.py")


def _events(ledger, workspace):
    rows = ledger._db.execute(
        "SELECT kind, count FROM usage_events WHERE workspace_id=? AND kind LIKE 'source:%'",
        (workspace,),
    ).fetchall()
    return dict(rows)


def test_a_key_check_from_a_labelled_integration_marks_the_workspace(mods, tmp_path):
    settings = mods.Settings.from_env(
        {"BG_DATA_DIR": str(tmp_path / "data"), "BG_PUBLIC_BASE_URL": "http://testserver"}
    )
    app = mods.create_app(settings)
    c = TestClient(app)
    created = c.post("/v1/workspaces").json()
    key, workspace = created["api_key"], created["workspace_id"]
    auth = {"authorization": f"Bearer {key}"}
    assert c.get("/v1/workspace", headers={**auth, **DIFY}).status_code == 200
    assert c.get("/v1/workspace", headers={**auth, **DIFY}).status_code == 200
    c.get("/v1/workspace", headers=auth)  # unlabelled: not marked
    c.get("/v1/workspace", headers={**auth, "x-inferrail-source": "<script>"})  # not in the set
    assert _events(app.state.ledger, workspace) == {"source:dify:key_check": 2}


def test_the_two_services_accept_the_same_labels(mods):
    pytest.importorskip("x402")
    _load("web_read_service", ROOT / "hosted" / "web_read" / "service.py")  # its sys.path setup
    rail = _load("credits_rail_check", ROOT / "hosted" / "web_read" / "credits_rail.py")
    assert rail.SOURCES == mods.INTEGRATION_SOURCES


def test_credits_reads_mark_no_credits_and_delivery_for_labelled_traffic_only(tmp_path):
    pytest.importorskip("x402")
    svc = _load("web_read_service", ROOT / "hosted" / "web_read" / "service.py")
    fetch = sys.modules["web_read_fetch"]
    ws = _load("workspaces", HOSTED / "workspaces.py")
    article = "<html><head><title>T</title></head><body><main><p>Body.</p></main></body></html>"

    def site(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(200, text=article, headers={"content-type": "text/html"})

    async def dns(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    ledger = ws.WorkspaceLedger(tmp_path / "w.sqlite3", free_runs_per_month=1000)
    workspace, key = ledger.create_workspace()

    class Credits:  # cohost.HostedCredits' shape, with mark()
        units_per_result = 2
        top_up = {"card": "POST https://h.test/hosted/v1/credits/checkout"}

        def authenticate(self, k):
            return ledger.authenticate(k)

        def hold(self, w, ref, units, fresh_after_s=None):
            return ledger.hold_spend(w, ref, units, fresh_after_s)

        def finish(self, ref, delivered):
            ledger.finish_spend(ref, delivered)

        def paid(self, w):
            return ledger.has_paid_grant(w)

        def mark(self, w, kind):
            ledger.count_event(w, kind)

    settings = svc.Settings(pay_to="0x" + "7" * 40, resource_url="http://testserver/v1/page",
                            data_dir=tmp_path / "read", operator_token="op")  # fmt: skip
    reader = fetch.Fetcher(settings.user_agent, transport=httpx.MockTransport(site), resolve=dns)
    c = TestClient(svc.create_app(settings, fetcher=reader, credits=Credits()))
    auth = {"authorization": f"Bearer {key}"}

    def read(url, headers):
        return c.post("/credits/v1/page", json={"url": url}, headers={**auth, **headers})

    assert read("https://news.test/a", DIFY).status_code == 402  # no credits yet
    ledger.grant("card", "cs_1", workspace, 10, 1000)
    assert read("https://news.test/b", DIFY).status_code == 200
    assert read("https://news.test/c", {}).status_code == 200  # unlabelled: no mark
    assert _events(ledger, workspace) == {"source:dify:no_credits": 1, "source:dify:delivered": 1}


def test_the_report_follows_a_source_to_funding_repeat_use_and_cash(mods, tmp_path):
    ledger = sys.modules["workspaces"].WorkspaceLedger(
        tmp_path / "w.sqlite3", free_runs_per_month=2
    )
    report = sys.modules["report"]
    browsed, _ = ledger.create_workspace()  # checked a key, ran out, never paid
    buyer, _ = ledger.create_workspace()  # paid twice and read twice
    ours, _ = ledger.create_workspace()  # our own verification: excluded
    for w, kinds in (
        (browsed, ["key_check", "no_credits"]),
        (buyer, ["key_check", "no_credits", "delivered", "delivered"]),
        (ours, ["key_check", "delivered"]),
    ):
        for kind in kinds:
            ledger.count_event(w, f"source:dify:{kind}")
    ledger.grant("card", "cs_1", buyer, 10_000, 1000)
    ledger.grant("card", "cs_2", buyer, 10_000, 1000)
    ledger.grant("card", "cs_3", ours, 10_000, 1000)
    out = report.build(ledger, exclude_workspaces={ours: "verification"})["funnel_by_source"]
    assert out == {
        "dify": {
            "workspaces_seen": 2,
            "key_checked": 2,
            "hit_no_credits": 2,
            "funded": 1,
            "with_a_delivery": 1,
            "funded_with_a_delivery": 1,
            "funded_with_2_plus_deliveries": 1,
            "repeat_purchasers": 1,
            "net_cash_cents": 2000,
        }
    }


def test_paid_credit_reads_mark_prepaid_read_days_and_the_clients_path(tmp_path):
    """First and repeat prepaid use, per paying workspace and UTC day; trial reads never count."""
    pytest.importorskip("x402")
    svc = _load("web_read_service", ROOT / "hosted" / "web_read" / "service.py")
    fetch = sys.modules["web_read_fetch"]
    ws = _load("workspaces", HOSTED / "workspaces.py")
    article = "<html><head><title>T</title></head><body><main><p>Body.</p></main></body></html>"

    def site(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(200, text=article, headers={"content-type": "text/html"})

    async def dns(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    ledger = ws.WorkspaceLedger(tmp_path / "w.sqlite3", free_runs_per_month=1000)
    paid_ws, paid_key = ledger.create_workspace()
    trial_ws, trial_key = ledger.create_workspace()
    ledger.grant("x402", "0xpaid", paid_ws, 10, 100)
    ledger.grant("trial", "t1", trial_ws, 10, 0)

    class Credits:
        units_per_result = 2
        top_up = {"card": "POST https://h.test/hosted/v1/credits/checkout"}
        authenticate = staticmethod(ledger.authenticate)

        def hold(self, w, ref, units, fresh_after_s=None):
            return ledger.hold_spend(w, ref, units, fresh_after_s)

        def finish(self, ref, delivered):
            ledger.finish_spend(ref, delivered)

        def paid(self, w):
            return ledger.has_paid_grant(w)

        def mark(self, w, kind):
            ledger.count_event(w, kind)

    settings = svc.Settings(pay_to="0x" + "7" * 40, resource_url="http://testserver/v1/page",
                            data_dir=tmp_path / "read", operator_token="op")  # fmt: skip
    reader = fetch.Fetcher(settings.user_agent, transport=httpx.MockTransport(site), resolve=dns)
    c = TestClient(svc.create_app(settings, fetcher=reader, credits=Credits()))

    def read(key, url, **headers):
        return c.post("/credits/v1/page", json={"url": url},
                      headers={"authorization": f"Bearer {key}", **headers})  # fmt: skip

    told = {"x-inferrail-prepaid": "credits"}
    assert read(paid_key, "https://news.test/a", **told).status_code == 200
    assert read(paid_key, "https://news.test/b").status_code == 200
    assert read(trial_key, "https://news.test/c").status_code == 200

    def days(w):
        with ledger._lock:
            return ledger._db.execute(
                "SELECT COUNT(*), COALESCE(SUM(count), 0) FROM usage_events "
                "WHERE workspace_id=? AND kind='prepaid_read'", (w,)
            ).fetchone()  # fmt: skip

    assert days(paid_ws) == (1, 2) and days(trial_ws) == (0, 0)
    db = sqlite3.connect(settings.data_dir / "web_read.sqlite3")
    try:
        assert db.execute(
            "SELECT code, COUNT(*) FROM events WHERE kind='prepaid_client' GROUP BY code"
        ).fetchall() == [("credits", 1)]
    finally:
        db.close()
