"""Machine Economy Index engine: each measured pattern, its threshold, and what the filters drop."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from hosted.machine_intel.engine import (  # noqa: E402
    MANY_SELLERS,
    MODERATE,
    Pair,
    Rules,
    kept,
    observe,
)

SHOP = ("base", "shop", "")


def pair(payer, seller="shop", n=1, amount=0.01, days=(0,), chain="base", tag=""):
    usd = round(n * amount, 6)
    each = usd / len(days)
    return Pair(payer, (chain, seller, tag), n, usd, days, amount, n, (each,) * len(days))


def crowd(count=3, seller="other", usd=100.0):
    """Other sellers' value, so no test seller dominates the rail by accident."""
    return [pair(f"c{i}", f"{seller}{i}", amount=usd / count) for i in range(count)]


def seen(target, *rest, rules=None):
    return observe([target, *rest, *crowd()], rules)[(target.payer, target.unit)]


def test_nothing_matches_an_ordinary_purchase():
    o = seen(pair("a"), pair("b"))
    assert not any(getattr(o, n) for n in MODERATE) and o.sellers == 1 and not o.recurring
    assert kept(o, MODERATE, MANY_SELLERS)


def test_recurring_needs_several_days_over_a_week():
    assert seen(pair("a", n=4, days=(0, 3, 7))).recurring
    assert not seen(pair("a", n=4, days=(0, 1, 6))).recurring


def test_self_payment_is_not_also_two_way():
    o = seen(pair("shop"))
    assert o.self_payment and not o.two_way and not kept(o, MODERATE, None)


def test_two_way_reads_plain_transfers_on_the_same_chain_only():
    buy = pair("a", chain="tempo", tag="f" * 20)
    assert seen(buy, pair("shop", "a", chain="tempo")).two_way
    assert not seen(buy, pair("shop", "a", chain="base")).two_way


def test_a_plain_transfer_is_never_counted():
    plain = pair("a", chain="tempo")
    assert (plain.payer, plain.unit) not in observe([plain])


@pytest.mark.parametrize(("size", "want"), [(24, False), (25, True)])
def test_same_exact_pattern_threshold(size, want):
    payers = [pair(f"w{i}", n=5) for i in range(size)]
    assert seen(payers[0], *payers[1:]).same_pattern is want


@pytest.mark.parametrize(("size", "want"), [(7, False), (8, True)])
def test_same_near_pattern_threshold(size, want):
    payers = [pair(f"w{i}", n=1000 + i) for i in range(size)]
    assert seen(payers[0], *payers[1:]).same_pattern is want


@pytest.mark.parametrize(("size", "want"), [(99, False), (100, True)])
def test_one_time_same_amount_threshold(size, want):
    payers = [pair(f"w{i}") for i in range(size)]
    assert seen(payers[0], *payers[1:]).one_time_same_amount is want


def test_dominant_seller_is_measured_per_rail():
    big, small = pair("a", "big", amount=60.0), pair("b", "small", amount=40.0)
    tempo = pair("a", "t", amount=1.0, chain="tempo", tag="f" * 20)
    got = observe([big, small, tempo])
    assert got[(big.payer, big.unit)].dominant_seller
    assert not got[(small.payer, small.unit)].dominant_seller
    assert got[(tempo.payer, tempo.unit)].dominant_seller


def test_leaving_a_rail_out_never_changes_the_other():
    base = [pair(f"w{i}", n=5) for i in range(30)] + crowd()
    tempo = [pair("w0", f"t{i}", chain="tempo", tag="f" * 20) for i in range(30)]
    alone, both = observe(base), observe([*base, *tempo])
    assert all(both[k] == v for k, v in alone.items())


def test_single_payer_and_fixed_price_sellers():
    heavy, light = pair("a", n=90), pair("b", n=10)
    o = seen(heavy, light, rules=Rules(fixed_price_min_payments=100))
    assert o.single_payer_seller and o.fixed_price_seller
    assert kept(o, MODERATE, MANY_SELLERS)  # measured, but not removed by the published filters
    assert not kept(o, MODERATE | {"single_payer_seller"}, None)


@pytest.mark.parametrize(("sellers", "want"), [(19, True), (20, False)])
def test_many_sellers_threshold(sellers, want):
    buys = [pair("a", f"s{i}") for i in range(sellers)]
    o = seen(buys[0], *buys[1:])
    assert kept(o, MODERATE, MANY_SELLERS) is want and kept(o, MODERATE, None)
