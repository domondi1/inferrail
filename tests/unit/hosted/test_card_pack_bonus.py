"""Card pack bonus credits (off by default), and card refunds and disputes that take them back."""

from __future__ import annotations

import importlib.util
import json
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.unit.hosted.test_budget_gateway import (
    STRIPE_ENV,
    _auth,
    _client,
    _post_event,
    _refund_event,
    _session_event,
    _settings,
    _stripe_mock,
    _workspace,
    _ws_id,
    ledger,  # noqa: F401
    mods,  # noqa: F401
)

HOSTED = Path(__file__).resolve().parents[3] / "hosted" / "budget_gateway"
BONUS = {**STRIPE_ENV, "BG_STRIPE_PACK_BONUS_CREDITS": "10000"}


def _paid(ws, bonus=None, packs=1):
    event = json.loads(_session_event(ws, packs=packs, amount=1000 * packs))
    if bonus is not None:
        event["data"]["object"]["metadata"]["bonus_credits"] = str(bonus)
    return json.dumps(event).encode()


def _dispute(status, at, amount=1000, intent="pi_test_1", kind="updated", did="dp_1"):
    obj = {"id": did, "payment_intent": intent, "amount": amount, "status": status}
    return json.dumps({"type": f"charge.dispute.{kind}", "livemode": False, "created": at,
                       "data": {"object": obj}}).encode()  # fmt: skip


def _balance(c, key):
    return c.get("/v1/workspace", headers=_auth(key)).json()["credits_remaining"]


@pytest.fixture
def shop(mods, tmp_path):  # noqa: F811
    c = _client(mods, tmp_path, BONUS)
    key = _workspace(c)
    return c, key, _ws_id(c, key)


def test_off_by_default_nothing_changes(mods, tmp_path, monkeypatch):  # noqa: F811
    seen: list = []
    _stripe_mock(mods, monkeypatch, seen)
    c = _client(mods, tmp_path, STRIPE_ENV)
    key = _workspace(c)
    c.post("/v1/credits/checkout", headers=_auth(key))
    assert "metadata[bonus_credits]" not in seen[0]
    assert "bonus" not in seen[0]["line_items[0][price_data][product_data][name]"]
    assert "10,000 credits: 5,000 Web Read pages at $0.002 each" in c.get("/v1/start").text
    card = c.get("/pricing").json()["credits"]["card"]
    assert card["governed_runs"] == 10000 and "bonus_credits" not in card
    _post_event(c, _paid(_ws_id(c, key)))
    assert _balance(c, key) == 10000


def test_on_every_buyer_surface_states_the_bonus(mods, tmp_path, monkeypatch):  # noqa: F811
    seen: list = []
    _stripe_mock(mods, monkeypatch, seen)
    c = _client(mods, tmp_path, BONUS)
    key = _workspace(c)
    c.post("/v1/credits/checkout?packs=2", headers=_auth(key))
    assert seen[0]["metadata[bonus_credits]"] == "20000"
    assert "10,000 bonus" in seen[0]["line_items[0][price_data][product_data][name]"]
    assert seen[0]["line_items[0][price_data][unit_amount]"] == "1000"
    assert "10,000 bonus credits: 10,000 Web Read pages" in c.get("/v1/start").text
    card = c.get("/pricing").json()["credits"]["card"]
    assert (card["credits"], card["paid_credits"], card["bonus_credits"]) == (20000, 10000, 10000)


@pytest.mark.parametrize("bad", ["-1", "10001", "x"])
def test_a_bonus_outside_its_range_is_refused(mods, tmp_path, bad):  # noqa: F811
    with pytest.raises((RuntimeError, ValueError)):
        _settings(mods, tmp_path, {**STRIPE_ENV, "BG_STRIPE_PACK_BONUS_CREDITS": bad})


def test_the_bonus_is_granted_once_as_its_own_line_at_zero_dollars(shop):
    c, key, ws = shop
    assert _post_event(c, _paid(ws, 10000)).json()["granted"] is True
    assert _post_event(c, _paid(ws, 10000)).json()["granted"] is False
    grants = c.get("/v1/workspace/ledger", headers=_auth(key)).json()["grants"]
    assert sorted((g["source"], g["runs"], g["amount_usd_cents"]) for g in grants) == [
        ("stripe", 10000, 1000), ("stripe_bonus", 10000, 0)]  # fmt: skip
    assert _balance(c, key) == 20000


def test_the_buyer_gets_what_checkout_promised(mods, tmp_path):  # noqa: F811
    off = _client(mods, tmp_path, STRIPE_ENV)  # switched off while the buyer was paying
    key = _workspace(off)
    _post_event(off, _paid(_ws_id(off, key), 10000))
    assert _balance(off, key) == 20000


@pytest.mark.parametrize(("bonus", "balance"), [(None, 10000), ("junk", 10000), (999999, 20000)])
def test_unreadable_or_oversized_bonus_metadata_is_bounded(shop, bonus, balance):
    c, key, ws = shop
    _post_event(c, _paid(ws, bonus))
    assert _balance(c, key) == balance


def test_refunds_take_back_the_same_share_of_the_bonus(shop):
    c, key, ws = shop
    _post_event(c, _paid(ws, 10000))
    for _ in range(2):  # replay
        assert _post_event(c, _refund_event(250)).json()["runs_reversed"] == 5000
    assert _balance(c, key) == 15000
    _post_event(c, _refund_event(1000))
    assert _balance(c, key) == 0


def test_an_open_dispute_withholds_everything_and_a_win_returns_it(shop):
    c, key, ws = shop
    _post_event(c, _paid(ws, 10000))
    r = _post_event(c, _dispute("needs_response", 100, kind="created")).json()
    assert r == {"dispute_recorded": True, "state": "open", "purchase_known": True}
    assert _balance(c, key) == 0
    held = c.get("/v1/workspace/ledger", headers=_auth(key)).json()["disputed"]
    assert sorted((d["source"], d["runs"]) for d in held) == [
        ("stripe", 10000), ("stripe_bonus", 10000)]  # fmt: skip
    _post_event(c, _dispute("won", 200, kind="closed"))
    assert _balance(c, key) == 20000
    _post_event(c, _dispute("needs_response", 100, kind="created"))  # late replay
    assert _balance(c, key) == 20000


def test_a_dispute_before_its_purchase_still_counts(shop):
    c, key, ws = shop
    first = _post_event(c, _dispute("needs_response", 100)).json()
    assert first["purchase_known"] is False
    _post_event(c, _paid(ws, 10000))
    assert _balance(c, key) == 0


def test_inquiries_and_unknown_statuses_withhold_nothing(shop):
    c, key, ws = shop
    _post_event(c, _paid(ws, 10000))
    _post_event(c, _dispute("warning_needs_response", 100))
    assert _balance(c, key) == 20000
    assert _post_event(c, _dispute("new_status", 150)).json() == {"dispute_recorded": False}
    _post_event(c, _dispute("needs_response", 200))  # the inquiry became a dispute
    assert _balance(c, key) == 0


def test_a_refund_and_a_dispute_never_take_back_more_than_was_bought(shop):
    c, key, ws = shop
    _post_event(c, _paid(ws, 10000))
    _post_event(c, _dispute("lost", 200, amount=700))
    assert _balance(c, key) == 6000
    _post_event(c, _refund_event(500))
    assert _balance(c, key) == 0


def test_spent_then_disputed_credits_leave_a_blocked_negative_balance(ledger):  # noqa: F811
    ws, _ = ledger.create_workspace()
    ledger.grant("stripe", "cs_1", ws, 10, 1000, external_id="pi_1", bonus_runs=10)
    state, _left = ledger.hold_spend(ws, "r1", 15)
    assert state == "held"
    ledger.finish_spend("r1", True)
    ledger.record_dispute("stripe", "dp_1", "pi_1", 1000, "lost", 5)
    assert ledger.balance(ws) == -15
    assert ledger.hold_spend(ws, "r2", 1)[0] == "insufficient"
    assert ledger.revenue()["stripe"] == 0


def test_the_report_counts_a_lost_dispute_as_money_returned(mods, tmp_path):  # noqa: F811
    c = _client(mods, tmp_path, {**BONUS, "BG_OPERATOR_KEY": "k" * 40})
    key = _workspace(c)
    _post_event(c, _paid(_ws_id(c, key), 10000))
    report = sys.modules["report"]
    led = c.app.state.ledger
    before = report.build(led)["money_cents"]
    assert before["net_cash_received"] == 1000
    assert before["deferred_revenue_unspent_credits"] == 1000  # the bonus adds no liability
    _post_event(c, _dispute("needs_response", 100))
    during = report.build(led)["money_cents"]
    assert (during["open_card_disputes"], during["net_cash_received"]) == (1000, 1000)
    _post_event(c, _dispute("lost", 200))
    after = report.build(led)["money_cents"]
    assert (after["lost_card_disputes"], after["net_cash_received"]) == (1000, 0)
    assert after["deferred_revenue_unspent_credits"] == 0


def _cohost():
    spec = importlib.util.spec_from_file_location("card_bonus_cohost", HOSTED / "cohost.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _pack(cents=1000, runs=10000, bonus=0, x402_bonus=0):
    card = SimpleNamespace(pack_price_cents=cents, pack_runs=runs, pack_bonus=bonus)
    return SimpleNamespace(stripe=card, x402_bundle_credits=1000,
                           x402_bundle_bonus_credits=x402_bonus)  # fmt: skip


def test_the_margin_guard_uses_the_lower_of_the_card_and_bundle_rates():
    price = _cohost()._credit_price
    assert price(_pack(), "0.009") == Decimal("0.009")  # off: exactly as before
    assert price(_pack(x402_bonus=1000), "0.009") == Decimal("0.0045")
    # $10.00 - 5.4% - $0.30 = $9.16 kept over 20,000 credits.
    assert price(_pack(bonus=10000), "0.009") == Decimal("0.009") * 916 / 2000
    assert price(_pack(runs=20000), "0.009") == price(_pack(bonus=10000), "0.009")
    assert price(_pack(bonus=10000, x402_bonus=1000), "0.009") < Decimal("0.0045")


def test_a_supplier_cost_result_is_never_sold_at_a_loss_for_card_credits():
    covers = _cohost()._bonus_covers_cost
    assert covers(_pack(bonus=10000), "0.009", Decimal("0.0011"), "Robust Read")
    assert covers(_pack(), "0.009", Decimal("0.0045"), "X")
    assert not covers(_pack(bonus=10000), "0.009", Decimal("0.0045"), "X")


def test_a_fully_used_pack_keeps_a_positive_contribution():
    """Every page read, foreign card, at an assumed 20 KB and at the 2 MB extraction limit."""
    kept = Decimal("9.16")
    for page_bytes in (20_000, 2_000_000):
        bandwidth = Decimal(10_000 * page_bytes) / 10**9 * Decimal("0.15")  # $0.15 a GB
        assert kept - bandwidth > 6
