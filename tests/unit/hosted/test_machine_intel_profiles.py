"""Address profiles: Base only, observable roles, measured patterns, care on thin evidence."""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from hosted.machine_intel import profiles, service  # noqa: E402
from hosted.machine_intel.engine import Pair  # noqa: E402

WINDOW = {
    "snapshot_id": "2026-11-26",
    "window": {"start": "2026-10-27T00:00:00+00:00", "days": 30},
    "sources": [],
}


def pair(payer, seller="shop", usd=1.0, days=(0,), chain="base", tag=""):
    each = usd / len(days)
    return Pair(payer, (chain, seller, tag), len(days), usd, days, each, len(days),
                (each,) * len(days))  # fmt: skip


def build(*rows, listed=("fac",), excluded=()):
    got, shared = profiles.build(list(rows), WINDOW, frozenset(listed), frozenset(excluded))
    return {a: p for (_c, a), p in got.items()}, shared


def kind(p):
    return p["classification"]["actor_type"], p["classification"]["confidence"]


def test_roles_are_what_was_observed():
    loyal = pair("loyal", days=(0, 5, 12))
    payers = [pair(f"w{i}", usd=0.1 + i / 100) for i in range(12)]
    got, _ = build(loyal, *payers, pair("many", "s0", days=(0, 1, 2)),
                   *(pair("many", f"s{i}") for i in range(1, 20)))  # fmt: skip
    assert kind(got["loyal"]) == ("recurring_payer", "high")
    assert kind(got["shop"]) == ("payment_recipient", "high")
    assert kind(got["many"]) == ("many_seller_payer", "high")
    assert kind(got["fac"]) == ("listed_facilitator", "medium")
    assert got["loyal"]["buyer"]["counterparty_categories"] == [
        {"category": "10_or_more_payers", "sellers": 1, "usd": 1.0}]  # fmt: skip
    assert {kind(p)[0] for p in got.values()} <= set(service.ACTOR_TYPES)


def test_a_pattern_is_measured_and_never_turned_into_a_role():
    rows = [pair(f"w{i}", days=(0, 1, 2)) for i in range(30)] + [pair("x", "big", usd=99.0)]
    got, _ = build(*rows)
    (found,) = [p for p in got["w0"]["patterns"] if p["pattern"] == "same_pattern"]
    assert found["share_of_this_side"] == 1.0 and found["could_also_be"] and found["rule"]
    assert kind(got["w0"])[0] == "occasional_payer"


def test_no_wording_implies_fraud_or_common_ownership():
    text = json.dumps([profiles.MEANING, service.ACTOR_TYPES, service.DESCRIPTION]).lower()
    assert not re.search(r"fraud|wash|fake|sybil|coordinat|suspicious|malicious|scam", text)


def test_thin_evidence_is_unknown():
    got, _ = build(pair("a", "tiny", usd=0.01))
    assert kind(got["a"]) == kind(got["tiny"]) == ("unknown", "low")


def test_another_rail_never_changes_a_profile():
    rows = [pair("a", days=(0, 4, 9)), pair("b")]
    tempo = [pair("a", f"t{i}", chain="tempo", tag="f" * 20) for i in range(30)]
    assert build(*rows) == build(*rows, *tempo)


def test_the_operators_own_addresses_are_not_profiled_but_their_payments_count():
    got, _ = build(pair("ours", days=(0, 1, 2)), listed=("ours",), excluded=("ours",))
    assert "ours" not in got and got["shop"]["seller"]["payments"] == 3


def test_store_is_readable_and_states_the_window(tmp_path):
    rows, shared = profiles.build([pair("a", days=(0, 1, 9))], WINDOW, frozenset(), frozenset())
    assert shared["base"]["freshness"]["observed_through"] == "2026-11-26T00:00:00Z"
    profiles.write_store(tmp_path / "s", rows, shared, {"snapshot_id": "2026-11-26"})
    meta = dict(sqlite3.connect(tmp_path / "s").execute("SELECT k, v FROM meta"))
    assert meta["profiles"] == "2" and json.loads(meta["templates"]) == shared
