"""Free trial credits for a new workspace key: off by default; when on, granted once per client
address per 24 hours within a daily cap, spendable on the credit-paid tools, and never counted as
a purchase or as revenue."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("fastapi")

HOSTED = Path(__file__).resolve().parents[3] / "hosted" / "budget_gateway"


def _load(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, HOSTED / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def mods():
    _load("workspaces", "workspaces.py")
    _load("stripe_checkout", "stripe_checkout.py")
    _load("chain_check", "chain_check.py")
    _load("report", "report.py")
    _load("start_page", "start_page.py")
    return _load("budget_gateway_service", "service.py")


def _client(mods, tmp_path, **env):
    settings = mods.Settings.from_env({"BG_DATA_DIR": str(tmp_path / "data"), **env})
    return TestClient(mods.create_app(settings), raise_server_exceptions=False)


def _balance(c, key):
    return c.get("/v1/workspace", headers={"Authorization": f"Bearer {key}"}).json()[
        "credits_remaining"
    ]


def test_off_by_default(mods, tmp_path):
    c = _client(mods, tmp_path)
    r = c.post("/v1/workspaces").json()
    assert "trial_credits" not in r and _balance(c, r["api_key"]) == 0


def test_granted_once_per_address_per_day(mods, tmp_path):
    c = _client(mods, tmp_path, BG_TRIAL_CREDITS="40")
    first = c.post("/v1/workspaces").json()
    assert first["trial_credits"] == 40 and "free trial credits" in first["trial_note"]
    assert _balance(c, first["api_key"]) == 40
    second = c.post("/v1/workspaces").json()  # same address, same day
    assert "trial_credits" not in second and _balance(c, second["api_key"]) == 0


def test_daily_cap_across_addresses(mods, tmp_path):
    c = _client(mods, tmp_path, BG_TRIAL_CREDITS="40", BG_TRIAL_GRANTS_PER_DAY="2",
                BG_CLIENT_IP_HEADER="x-forwarded-for")  # fmt: skip
    got = [c.post("/v1/workspaces", headers={"x-forwarded-for": f"10.0.0.{i}"}).json()
           for i in range(3)]  # fmt: skip
    assert [r.get("trial_credits", 0) for r in got] == [40, 40, 0]


def test_trial_is_never_a_purchase_or_revenue(mods, tmp_path):
    c = _client(mods, tmp_path, BG_TRIAL_CREDITS="40")
    c.post("/v1/workspaces")
    ledger = c.app.state.ledger
    assert ledger.revenue() == {}
    report = sys.modules["report"].build(ledger)
    assert report["trials"] == {"keys_granted": 1, "credits_granted": 40, "keys_used": 0,
                                "credits_spent_from_trial": 0, "paid_credits_spent": 0,
                                "keys_that_later_bought": 0}  # fmt: skip
    assert report["purchases"]["settled_purchases"] == 0
    assert ledger.outstanding_liability_cents() == 0  # free credits are never owed back


def test_start_page_shows_the_trial(mods, tmp_path):
    c = _client(mods, tmp_path, BG_TRIAL_CREDITS="40")
    page = c.post("/v1/start").text
    assert "40 free trial credits" in page and "20 Web Read pages" in page
    assert "Robust Read" in page  # the restriction is stated where the key is shown


def test_trial_spend_never_reads_as_paid_usage(mods, tmp_path):
    c = _client(mods, tmp_path, BG_TRIAL_CREDITS="40")
    ledger = c.app.state.ledger
    trial_ws = ledger.authenticate(c.post("/v1/workspaces").json()["api_key"])
    for i in range(3):  # 6 credits, all from the trial
        assert ledger.hold_spend(trial_ws, f"t{i}", 2)[0] == "held"
        ledger.finish_spend(f"t{i}", True)
    buyer, _ = ledger.create_workspace()  # a different address's key with no trial, that buys
    ledger.grant("stripe", "cs_1", buyer, 10_000, 1000)
    assert ledger.hold_spend(buyer, "b1", 2)[0] == "held"
    ledger.finish_spend("b1", True)
    t = sys.modules["report"].build(ledger)["trials"]
    assert t["credits_spent_from_trial"] == 6 and t["paid_credits_spent"] == 2



def test_daily_cap_is_read_from_the_ledger_so_a_restart_cannot_reopen_it(mods, tmp_path):
    settings = mods.Settings.from_env({"BG_DATA_DIR": str(tmp_path / "data"),
                                       "BG_TRIAL_CREDITS": "40", "BG_TRIAL_GRANTS_PER_DAY": "1"})
    app = mods.create_app(settings)
    c = TestClient(app)
    # A grant made today by an earlier process: only the ledger knows about it.
    app.state.ledger.grant("trial", "trial:ws_earlier", "ws_earlier", 40, 0)
    assert "trial_credits" not in c.post("/v1/workspaces").json()


def test_trial_report_leaves_out_internal_workspaces_and_counts_used_keys(mods, tmp_path):
    c = _client(mods, tmp_path, BG_TRIAL_CREDITS="40", BG_CLIENT_IP_HEADER="x-forwarded-for")
    ledger = c.app.state.ledger

    def trial_key(ip):
        return ledger.authenticate(
            c.post("/v1/workspaces", headers={"x-forwarded-for": ip}).json()["api_key"]
        )

    used, idle, ours = trial_key("10.0.0.1"), trial_key("10.0.0.2"), trial_key("10.0.0.3")
    for ws, ref in ((used, "u1"), (ours, "o1")):
        assert ledger.hold_spend(ws, ref, 2)[0] == "held"
        ledger.finish_spend(ref, True)
    ledger.grant("stripe", "cs_1", used, 10_000, 1000)  # the used trial key buys
    ledger.grant("stripe", "cs_2", ours, 10_000, 1000)  # our own test: excluded
    t = sys.modules["report"].build(ledger, exclude_workspaces={ours: "verification"})["trials"]
    assert (t["keys_granted"], t["credits_granted"], t["keys_used"]) == (2, 80, 1)
    assert t["keys_that_later_bought"] == 1 and idle != used


def test_landing_page_offers_the_trial_only_while_it_is_on(mods, tmp_path):
    on = _client(mods, tmp_path / "on", BG_TRIAL_CREDITS="40").get("/v1/start").text
    assert "Try it free" in on and "40 free credits" in on and "20 Web Read pages" in on
    assert "One trial per network address per 24 hours" in on and "Robust Read" in on
    off = _client(mods, tmp_path / "off").get("/v1/start").text
    assert "Try it free" not in off and "free credits" not in off


def test_agents_see_the_trial_in_the_unpaid_guide_only_where_it_pays():
    svc = sys.modules.get("web_read_service")
    if svc is None:
        pytest.importorskip("x402")
        spec = importlib.util.spec_from_file_location(
            "web_read_service", HOSTED.parent / "web_read" / "service.py"
        )
        assert spec is not None and spec.loader is not None
        svc = importlib.util.module_from_spec(spec)
        sys.modules["web_read_service"] = svc
        spec.loader.exec_module(svc)

    class Credits:
        trial_credits = 40

    class Task:
        trial_ok = True

    class Paid:
        trial_ok = False

    assert svc._trial_note(Task(), Credits()) == ", which includes 40 free trial credits"
    assert svc._trial_note(Paid(), Credits()) == ""
    Credits.trial_credits = 0
    assert svc._trial_note(Task(), Credits()) == ""
