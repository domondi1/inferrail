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
    assert first["trial_credits"] == 40 and "free credits" in first["trial_note"]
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
    assert report["trials"] == {"keys_granted": 1, "credits_granted": 40,
                                "keys_that_later_bought": 0}  # fmt: skip
    assert report["purchases"]["settled_purchases"] == 0
    assert ledger.outstanding_liability_cents() == 0  # free credits are never owed back


def test_start_page_shows_the_trial(mods, tmp_path):
    c = _client(mods, tmp_path, BG_TRIAL_CREDITS="40")
    page = c.post("/v1/start").text
    assert "40 free credits" in page and "20 pages or lookups" in page
