"""Bonus credits with the prepaid bundle (BG_X402_BUNDLE_BONUS_CREDITS, 0 by default).

A bundle may grant promotional credits on top of the paid ones. What must hold:
- off by default: nothing changes;
- the payment offer (amount, payTo, network) is exactly the bundle's price; only the wording and
  the credits granted change;
- the paid credits are still exactly price x 1000 at $0.001 each (the existing guard), and the
  bonus is a separate grant line recorded at $0, so revenue and refund accounting never see it;
- the bonus is granted only when the purchase settles (directly or by chain reconciliation),
  exactly once, and is fixed when the purchase is recorded;
- the $1 pack never carries a bonus;
- the bundle description stays within what the facilitator accepts (it is echoed to it).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytest.importorskip("x402")
pytest.importorskip("eth_account")

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _x402_fake_facilitator import (  # noqa: E402
    FakeFacilitator,
    decode_payment_required,
    settle_failure,
)
from test_budget_gateway_bundle import (  # noqa: E402
    BUNDLE_PATH,
    PACK_PATH,
    _authorized,
    _credits,
    _offer,
    _pay,
    _purchases,
    _ref,
    _settings,
    _setup,
)
from test_budget_gateway_bundle import mods as mods  # noqa: E402,F401  (a fixture)

ONE = {"BG_X402_BUNDLE_PRICE_USD": "1.00", "BG_X402_BUNDLE_CREDITS": "1000"}
BONUS = {**ONE, "BG_X402_BUNDLE_BONUS_CREDITS": "200"}


def _grants(app, auth):
    ledger = app.state.ledger
    ws = ledger.authenticate(auth["Authorization"][7:])
    return sorted(
        ledger._read(
            "SELECT source, runs, amount_usd_cents FROM credit_grants WHERE workspace_id=?", (ws,)
        )
    )


def test_off_by_default(mods, tmp_path):  # noqa: F811
    _app, c, auth = _setup(mods, tmp_path, FakeFacilitator(), **ONE)
    pricing = c.get("/pricing").json()["credits"]["x402_bundle"]
    assert pricing["credits"] == 1000 and pricing["bonus_credits"] == 0
    signed = _authorized(_offer(c, BUNDLE_PATH), cap="$1")
    body = _pay(c, BUNDLE_PATH, auth, signed).json()
    assert body["credits"] == 1000 and "bonus_credits" not in body
    assert _grants(_app, auth) == [("x402", 1000, 100)]


@pytest.mark.parametrize(
    "env",
    [
        {"BG_X402_BUNDLE_BONUS_CREDITS": "100"},  # no bundle
        {**ONE, "BG_X402_BUNDLE_BONUS_CREDITS": "1001"},  # more than the paid credits
        {**ONE, "BG_X402_BUNDLE_BONUS_CREDITS": "-5"},
    ],
)
def test_a_bonus_needs_a_bundle_and_never_exceeds_the_paid_credits(mods, tmp_path, env):  # noqa: F811
    with pytest.raises(ValueError):
        _settings(mods, tmp_path, **env)


def test_the_paid_credits_keep_their_price(mods, tmp_path):  # noqa: F811
    with pytest.raises(ValueError):  # the existing guard: a bonus is not a way around it
        _settings(mods, tmp_path, **{**BONUS, "BG_X402_BUNDLE_CREDITS": "1200"})


def test_the_offer_is_the_price_and_the_wording_says_the_bonus(mods, tmp_path):  # noqa: F811
    _, c, _auth = _setup(mods, tmp_path, FakeFacilitator(), **BONUS)
    unpaid = c.post(BUNDLE_PATH)
    offer = _offer(c, BUNDLE_PATH)
    assert [(a.amount, a.pay_to) for a in offer.accepts] == [("1000000", "0x" + "9" * 40)]
    description = offer.resource.description
    assert "1,000 Inferrail credits + 200 bonus credits" in description
    assert "600 Web Read pages" in description
    assert len(description) <= 500  # the facilitator's limit for an echoed description
    product = unpaid.json()["product"]
    assert "1,000 Inferrail credits + 200 bonus credits for $1.00" in product
    assert "bonus credits are free" in product and "600 Web Read pages" in product
    pricing = c.get("/pricing").json()["credits"]["x402_bundle"]
    assert (pricing["credits"], pricing["paid_credits"], pricing["bonus_credits"]) == (
        1200,
        1000,
        200,
    )
    assert pricing["credit_price_usd"] == "0.001"


def test_a_settled_bundle_grants_the_bonus_as_its_own_zero_dollar_line(mods, tmp_path):  # noqa: F811
    app, c, auth = _setup(mods, tmp_path, FakeFacilitator(), **BONUS)
    signed = _authorized(_offer(c, BUNDLE_PATH), cap="$1")
    r = _pay(c, BUNDLE_PATH, auth, signed)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["credits"], body["paid_credits"], body["bonus_credits"]) == (1200, 1000, 200)
    assert _credits(c, auth) == 1200
    assert _grants(app, auth) == [("x402", 1000, 100), ("x402_bonus", 200, 0)]
    assert _purchases(c, auth)[_ref(signed)]["amount_usd_cents"] == 100
    again = _pay(c, BUNDLE_PATH, auth, signed)  # a replay credits nothing more
    assert again.status_code == 402 and _credits(c, auth) == 1200


def test_no_bonus_without_settlement_and_once_after_reconciliation(mods, tmp_path):  # noqa: F811
    fac = FakeFacilitator(settle_outcomes=[settle_failure()])
    app, c, auth = _setup(mods, tmp_path, fac, **BONUS)
    signed = _authorized(_offer(c, BUNDLE_PATH), cap="$1")
    assert _pay(c, BUNDLE_PATH, auth, signed).status_code == 402
    assert _credits(c, auth) == 0
    app.state.ledger.reconcile_pending(lambda a, n: True)
    app.state.ledger.reconcile_pending(lambda a, n: True)
    assert _credits(c, auth) == 1200
    assert _grants(app, auth) == [("x402", 1000, 100), ("x402_bonus", 200, 0)]


def test_a_failed_purchase_never_grants_a_bonus(mods, tmp_path):  # noqa: F811
    fac = FakeFacilitator(settle_outcomes=[settle_failure()])
    app, c, auth = _setup(mods, tmp_path, fac, **BONUS)
    signed = _authorized(_offer(c, BUNDLE_PATH), cap="$1")
    _pay(c, BUNDLE_PATH, auth, signed)
    app.state.ledger.reconcile_pending(lambda a, n: False)  # the chain says it never landed
    assert _credits(c, auth) == 0 and _grants(app, auth) == []


def test_the_bonus_is_fixed_when_the_purchase_is_recorded(tmp_path):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "hosted" / "budget_gateway"))
    import workspaces as ws

    ledger = ws.WorkspaceLedger(tmp_path / "w.sqlite3", free_runs_per_month=10)
    workspace, _key = ledger.create_workspace()
    assert ledger.record_pending("x402", "r1", workspace, 1000, 100, authorizer="0xa",
                                 nonce="0x1", valid_before=2**31, bonus=200)  # fmt: skip
    assert ledger.record_pending(
        "x402", "r2", workspace, 1000, 100, authorizer="0xa", nonce="0x2", valid_before=2**31
    )  # fmt: skip  (sold with none)
    assert ledger.settle_pending("x402", "r1") and ledger.settle_pending("x402", "r2")
    assert not ledger.settle_pending("x402", "r1")  # idempotent
    assert ledger.balance(workspace) == 2200


def test_the_pack_never_carries_a_bonus(mods, tmp_path):  # noqa: F811
    app, c, auth = _setup(mods, tmp_path, FakeFacilitator(), **BONUS)
    from _x402_fake_facilitator import sign_payment

    signed = sign_payment(_offer(c, PACK_PATH))
    r = c.post(PACK_PATH, headers={**auth, "PAYMENT-SIGNATURE": signed.header})
    assert r.status_code == 200, r.text
    assert _credits(c, auth) == 1000 and _grants(app, auth) == [("x402", 1000, 100)]


from fastapi.testclient import TestClient  # noqa: E402
from test_one_dollar_bundle import build as build  # noqa: E402,F401  (a fixture)


def test_web_reads_prepaid_note_counts_the_bonus_pages(build):  # noqa: F811
    app = build(
        "bonus", **{**ONE, "BG_X402_BUNDLE_KEYLESS": "1", "BG_X402_BUNDLE_BONUS_CREDITS": "200"}
    )
    with TestClient(app) as c:
        note = c.post("/read/v1/page", json={"url": "https://example.com/"}).json()["prepaid"]
    assert note["summary"].startswith("Retrieve up to 600 supported public webpages")


def test_the_deployed_bundle_offer_fits_the_facilitators_description_limit(build):  # noqa: F811
    # Production's shape (the cohost, keyless sales, mounted at /hosted, its own base URL) with
    # the largest bonus allowed. A description over 500 characters made CDP reject the offer
    # ("invalid discovery configuration") on 2026-12-14; the base URL is no longer part of it.
    app = build("limit", **{**ONE, "BG_X402_BUNDLE_KEYLESS": "1",
                            "BG_X402_BUNDLE_BONUS_CREDITS": "1000",
                            "BG_PUBLIC_BASE_URL": "https://inferrail-cost-gateway.onrender.com/hosted",
                            })  # fmt: skip
    with TestClient(app) as c:
        r = c.post("/hosted/v1/credits/x402/bundle", json={})
    assert r.status_code == 402
    description = decode_payment_required(r).resource.description
    assert "1,000 Inferrail credits + 1,000 bonus credits" in description
    assert "POST /hosted/v1/wallet/key" in description  # a path: same origin as the offer
    assert len(description) <= 500


def test_an_offer_the_facilitator_would_reject_never_starts(mods):  # noqa: F811
    assert mods.X402_DESCRIPTION_MAX == 500
    with pytest.raises(ValueError, match="CDP accepts at most 500"):
        mods._bundle_description("x" * 501)
    assert mods._bundle_description("x" * 500) == "x" * 500


THOUSAND = {**ONE, "BG_X402_BUNDLE_KEYLESS": "1", "BG_X402_BUNDLE_BONUS_CREDITS": "1000"}


def test_a_thousand_page_bundle_is_said_in_its_offers_and_note_and_fits(build, monkeypatch):  # noqa: F811
    # $1 for 1,000 pages: 1,000 paid credits + 1,000 bonus, 2 credits a page. The bundle sentence
    # in Web Read's own listing is dropped, not truncated, if it doesn't fit: it must be there.
    monkeypatch.setenv("READ_BUNDLE_OFFERS", "first")
    app = build("thousand", **THOUSAND)
    with TestClient(app) as c:
        r = c.post("/read/v1/page", json={"url": "https://example.com/"})
        listed = decode_payment_required(c.post("/read/v1/page")).resource.description
        bundle = decode_payment_required(c.post("/hosted/v1/credits/x402/bundle", json={}))
    assert r.json()["prepaid"]["summary"].startswith("Retrieve up to 1,000 supported public")
    assert "1,000 pages" in listed, listed
    svc = sys.modules["web_read_service"]
    assert len(listed) <= svc.OFFER_DESCRIPTION_MAX
    # The bundle's own offer, echoed to the facilitator (500 characters at most).
    assert "1,000 Web Read pages" in bundle.resource.description
    assert len(bundle.resource.description) <= 500


def _cohost():
    return sys.modules.get("budget_gateway_cohost")


@pytest.mark.parametrize(
    ("bonus", "price", "cost", "ok"),
    [
        (0, "0.002", "0.0015", True),  # no bonus: the existing price guard alone applies
        (200, "0.002", "0.0015", True),  # 1,000/1,200 of $0.002 = $0.00167 > $0.0015
        (1000, "0.002", "0.0015", False),  # half of $0.002 = $0.001, below the cost
        (1000, "0.009", "0.0011", True),  # Robust Read's price and render cost: $0.0045 > $0.0011
        (1000, "0.0022", "0.0011", False),  # exactly at cost is not a margin
    ],
)
def test_bonus_credits_never_buy_a_result_below_its_supplier_cost(build, bonus, price, cost, ok):  # noqa: F811
    from decimal import Decimal
    from types import SimpleNamespace

    build("guard", **ONE)  # loads the cohost module
    s = SimpleNamespace(x402_bundle_credits=1000, x402_bundle_bonus_credits=bonus)
    assert _cohost()._bonus_covers_cost(s, price, Decimal(cost), "X") is ok
    expected = Decimal(price) * 1000 / (1000 + bonus)
    assert _cohost()._credit_price(s, price) == expected
