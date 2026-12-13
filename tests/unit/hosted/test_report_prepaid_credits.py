"""The operator report counts prepaid credits used on the credits routes (Web Read pages,
checks, lookups) as consumed: revenue is recognized as they are delivered and the deferred
liability falls by the same amount. Free trial credits are used first and never become
revenue. Keyless purchases and wallet key recoveries are counted. Cash is unchanged."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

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
    ws = _load("workspaces", "workspaces.py")
    return ws, _load("report", "report.py")


def _ledger(mods, tmp_path):
    ws, _ = mods
    return ws.WorkspaceLedger(tmp_path / "w.sqlite3", free_runs_per_month=1)


def _read_pages(ledger, workspace, n, tag="p"):
    """n delivered pages at 2 credits each, as the credits route bills them."""
    for i in range(n):
        assert ledger.hold_spend(workspace, f"{tag}{i}", 2)[0] == "held"
        ledger.finish_spend(f"{tag}{i}", True)


def test_a_bundle_read_on_the_credits_route_is_recognized_as_it_is_delivered(mods, tmp_path):
    _, report = mods
    ledger = _ledger(mods, tmp_path)
    w, _key = ledger.create_workspace()
    assert ledger.grant("x402", "0xbuyer:0x1", w, 2000, 200)  # the $2 bundle
    _read_pages(ledger, w, 100)  # 200 credits
    # A refused page is held then released: not consumed, not revenue.
    assert ledger.hold_spend(w, "refused", 2)[0] == "held"
    ledger.finish_spend("refused", False)
    r = report.build(ledger)
    m, p = r["money_cents"], r["prepaid_credits"]
    assert m["gross_sales"] == 200 and m["net_cash_received"] == 200  # cash unchanged
    assert m["recognized_revenue"] == 20  # 200 of 2,000 credits delivered = $0.20
    assert m["deferred_revenue_unspent_credits"] == 180
    assert m["recognized_revenue"] + m["deferred_revenue_unspent_credits"] == m["gross_sales"]
    assert m["outstanding_liability_all_workspaces"] == 180  # agrees with the ledger's own view
    assert p == {
        "credits_sold": 2000,
        "bonus_credits_granted": 0,
        "credits_consumed": 200,
        "credits_unconsumed": 1800,
        "buying_workspaces_that_consumed_credits": 1,
        "settled_purchases_into_keyless_workspaces": 0,
        "keyless_purchases_signed": 0,
        "keyed_purchases_signed_into_keyless_workspaces": 0,
        "keyless_workspaces": 0,
        "wallet_key_recoveries": 0,
    }


def test_all_1000_pages_used_recognize_the_whole_bundle_and_nothing_more(mods, tmp_path):
    _, report = mods
    ledger = _ledger(mods, tmp_path)
    w, _ = ledger.create_workspace()
    ledger.grant("x402", "0xbuyer:0x1", w, 2000, 200)
    _read_pages(ledger, w, 1000)
    m = report.build(ledger)["money_cents"]
    assert m["recognized_revenue"] == 200 and m["deferred_revenue_unspent_credits"] == 0


def test_free_trial_credits_are_used_first_and_never_become_revenue(mods, tmp_path):
    _, report = mods
    ledger = _ledger(mods, tmp_path)
    w, _ = ledger.create_workspace()
    ledger.grant("trial", "trial:1", w, 40, 0)
    ledger.grant("x402", "0xbuyer:0x1", w, 2000, 200)
    _read_pages(ledger, w, 30)  # 60 credits: 40 from the trial, 20 paid
    r = report.build(ledger)
    assert r["prepaid_credits"]["credits_consumed"] == 20
    assert r["money_cents"]["recognized_revenue"] == 2  # 20 credits at $0.001, rounded down
    assert r["trials"]["paid_credits_spent"] == 20


def test_keyless_purchases_and_recoveries_are_counted_and_test_wallets_left_out(mods, tmp_path):
    _, report = mods
    ledger = _ledger(mods, tmp_path)
    w, _ = ledger.wallet_workspace_for_purchase("0x" + "a" * 40)
    ledger.count_event(w, "x402_bundle_keyless_recorded")
    ledger.grant("x402", "0x" + "a" * 40 + ":0x1", w, 2000, 200)
    ledger.count_event(w, "wallet_key_recovered")
    t, _ = ledger.wallet_workspace_for_purchase("0x" + "b" * 40)  # a test wallet
    ledger.grant("x402", "0x" + "b" * 40 + ":0x2", t, 2000, 200)
    keyed, _ = ledger.create_workspace()
    ledger.grant("x402", "0xc:0x3", keyed, 2000, 200)
    # A later purchase sent with the keyless workspace's key: settled into it, but keyed.
    ledger.count_event(w, "x402_bundle_recorded")
    ledger.grant("x402", "0x" + "a" * 40 + ":0x4", w, 2000, 200)
    p = report.build(ledger, exclude_wallets={"0x" + "b" * 40: "test"})["prepaid_credits"]
    assert p["settled_purchases_into_keyless_workspaces"] == 2  # not the keyed-workspace one
    assert p["keyed_purchases_signed_into_keyless_workspaces"] == 1
    assert p["keyless_purchases_signed"] == 1 and p["wallet_key_recoveries"] == 1
    assert p["keyless_workspaces"] == 1
    assert p["credits_sold"] == 6000  # the test wallet's purchase is excluded


def test_bonus_credits_are_not_a_purchase_and_revenue_is_spread_over_them(mods, tmp_path):
    """A bundle's bonus credits (granted at $0 as `x402_bonus`) never count as a purchase or a
    buyer; the purchase's revenue is recognized across all its credits, bonus included, and
    recognized + deferred still equals the cash."""
    _, report = mods
    ledger = _ledger(mods, tmp_path)
    w, _key = ledger.create_workspace()
    assert ledger.record_pending("x402", "0xbuyer:0x1", w, 1000, 100, authorizer="0xbuyer",
                                 nonce="0x1", valid_before=2**31, bonus=200)  # fmt: skip
    assert ledger.settle_pending("x402", "0xbuyer:0x1")
    _read_pages(ledger, w, 120)  # 240 of 1,200 credits
    r = report.build(ledger)
    m, p, b = r["money_cents"], r["prepaid_credits"], r["purchases"]
    assert b["settled_purchases"] == 1 and b["settled_purchases_by_source"] == {"x402": 1}
    assert m["gross_sales"] == 100 and m["net_cash_received"] == 100
    assert m["recognized_revenue"] == 20  # 240 / 1,200 of $1
    assert m["deferred_revenue_unspent_credits"] == 80
    assert m["recognized_revenue"] + m["deferred_revenue_unspent_credits"] == m["gross_sales"]
    assert p["credits_sold"] == 1200 and p["bonus_credits_granted"] == 200
    _read_pages(ledger, w, 480, tag="q")  # all 1,200 used: the whole $1 and nothing more
    m = report.build(ledger)["money_cents"]
    assert m["recognized_revenue"] == 100 and m["deferred_revenue_unspent_credits"] == 0
