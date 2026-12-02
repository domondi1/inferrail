"""Build the Machine Economy Index. Pure and offline.

Two steps, so the arithmetic can be checked without any wallet-level data:

  1. `summarize` turns the pair rows into cells: how many pairs, payments and dollars share one
     outcome across all scenarios, per rail. That is the least that keeps every figure exact. No
     address, date or single payment is in a cell. It also records per-pattern sums, a daily
     series, buyer and seller facts, and a fingerprint of the pair rows.
  2. `build` computes every total and scenario from that summary alone.

    python -m hosted.machine_intel.index summarize pairs.jsonl.gz window.json > summary.json
    python -m hosted.machine_intel.index build summary.json > index.json

Anyone can repeat step 1 from the chain and compare `pairs_sha256`, and repeat step 2 from the
published summary in a second.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .engine import MANY_SELLERS, MODERATE, Key, Observed, Pair, kept, observe, read_pairs

METHODOLOGY_VERSION = "3.0.0"
RAIL = {"base": "x402-base", "tempo": "mpp-tempo"}
PATTERNS = tuple(f for f in Observed._fields if f not in ("sellers", "recurring"))
STRICT = MODERATE | {"single_payer_seller", "fixed_price_seller"}

# name -> (patterns removed for moderate, many-sellers threshold for conservative)
SCENARIOS: dict[str, tuple[frozenset[str], int]] = {
    "as_published": (MODERATE, MANY_SELLERS),
    "dominant_seller_kept": (MODERATE - {"dominant_seller"}, MANY_SELLERS),
    "one_time_same_amount_kept": (MODERATE - {"one_time_same_amount"}, MANY_SELLERS),
    "same_pattern_kept": (MODERATE - {"same_pattern"}, MANY_SELLERS),
    "two_way_kept": (MODERATE - {"two_way"}, MANY_SELLERS),
    "many_sellers_from_10": (MODERATE, 10),
    "many_sellers_from_50": (MODERATE, 50),
    "single_payer_sellers_removed": (MODERATE | {"single_payer_seller"}, MANY_SELLERS),
    "fixed_price_sellers_removed": (MODERATE | {"fixed_price_seller"}, MANY_SELLERS),
    "strictest": (STRICT, 10),
}


def _outcome(o: Observed) -> str:
    """One digit per scenario: 2 counts as conservative, 1 as moderate only, 0 as neither."""
    return "".join(
        "2" if kept(o, removed, many_sellers) else "1" if kept(o, removed, None) else "0"
        for removed, many_sellers in SCENARIOS.values()
    )


def pairs_sha256(path: Path) -> str:
    """Fingerprint of the uncompressed pair rows, so gzip versions don't matter."""
    digest = hashlib.sha256()
    with gzip.open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def summarize(pairs: list[Pair], window: Mapping[str, Any], fingerprint: str) -> dict[str, Any]:
    """Everything `build` needs, with no wallet-level row."""
    seen = observe(pairs)
    cells: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0, 0])
    patterns: dict[str, dict[str, list[int]]] = defaultdict(
        lambda: {n: [0, 0] for n in PATTERNS}
    )
    daily: list[Counter[str]] = [Counter() for _ in range(int(window["window"]["days"]))]
    for p in pairs:
        o = seen.get((p.payer, p.unit))
        if o is None:
            continue
        rail = RAIL[p.unit[0]]
        for n in PATTERNS:
            if getattr(o, n):
                patterns[rail][n][0] += 1
                patterns[rail][n][1] += p.micro
        cell = cells[(rail, _outcome(o))]
        cell[0] += 1
        cell[1] += p.n
        cell[2] += p.micro
        filters = [f for f, ok in _filters(o).items() if ok]
        for day, usd in zip(p.days, p.day_usd, strict=True):
            for f in filters:
                daily[day][f] += round(usd * 1e6)
    return {
        **window,
        "methodology_version": METHODOLOGY_VERSION,
        "pairs_sha256": fingerprint,
        "scenario_order": list(SCENARIOS),
        "cell_fields": ["rail", "outcome_per_scenario", "pairs", "payments", "micro_usd"],
        "cells": [[*k, *v] for k, v in sorted(cells.items())],
        "patterns": {rail: patterns[rail] for rail in sorted(patterns)},
        "daily_micro_usd": [[d["gross"], d["moderate"], d["conservative"]] for d in daily],
        "participants": {r: _participants(pairs, seen, c) for c, r in RAIL.items()
                         if any(p.unit[0] == c and not p.plain for p in pairs)},
    }  # fmt: skip


def _filters(o: Observed) -> dict[str, bool]:
    return {
        "gross": True,
        "moderate": kept(o, MODERATE, None),
        "conservative": kept(o, MODERATE, MANY_SELLERS),
    }


def _participants(pairs: Iterable[Pair], seen: Mapping[Key, Observed], chain: str) -> Any:
    buyers: Counter[str] = Counter()
    days: dict[str, set[int]] = defaultdict(set)
    sellers: Counter[str] = Counter()
    for p in pairs:
        o = seen.get((p.payer, p.unit)) if p.unit[0] == chain else None
        if o is not None and kept(o, MODERATE, MANY_SELLERS):
            buyers[p.payer] += p.micro
            days[p.payer].update(p.days)
            sellers[p.unit[1]] += p.micro
    total = buyers.total() or 1

    def top(c: Counter[str], k: int) -> float:
        return round(sum(sorted(c.values(), reverse=True)[:k]) / total, 2)

    first = [d for d in days.values() if min(d) <= 6]
    return {
        "scope": "payments left by the conservative filter",
        "buyer_wallets": len(buyers),
        "buyer_wallets_on_2plus_days": sum(1 for d in days.values() if len(d) >= 2),
        "seller_addresses": len(sellers),
        "seller_addresses_at_100usd_plus": sum(1 for v in sellers.values() if v >= 100_000_000),
        "top_10_buyer_share": top(buyers, 10),
        "top_10_seller_share": top(sellers, 10),
        "first_week_buyers": len(first),
        "first_week_buyers_active_in_last_week": sum(1 for d in first if max(d) >= 23),
        "note": "A wallet is not a customer.",
    }


def build(summary: Mapping[str, Any]) -> dict[str, Any]:
    cells = summary["cells"]
    order = summary["scenario_order"]
    rails = sorted({c[0] for c in cells})

    def scenario(name: str, rail: str | None = None) -> dict[str, float]:
        at = order.index(name)
        mine = [c for c in cells if rail is None or c[0] == rail]
        needed = {"gross": "0", "moderate": "1", "conservative": "2"}
        return {f: round(sum(c[4] for c in mine if c[1][at] >= digit) / 1e6, 2)
                for f, digit in needed.items()}  # fmt: skip

    patterns = {
        rail: {n: {"pairs": v[0], "usd": round(v[1] / 1e6, 2)} for n, v in mine.items()}
        for rail, mine in summary["patterns"].items()
    }
    window = summary["window"]
    start = datetime.fromisoformat(window["start"]).astimezone(UTC)
    return {
        "$schema": "https://tryinferrail.com/machine-economy/schema/index-v3.json",
        "name": "Inferrail Open Machine Economy Index",
        "schema_version": "3.0",
        "methodology_version": summary["methodology_version"],
        "snapshot_id": summary["snapshot_id"],
        "window": window,
        "sources": summary["sources"],
        "pairs_sha256": summary["pairs_sha256"],
        "license": "CC-BY-4.0",
        "methodology": "https://tryinferrail.com/machine-economy/methodology/",
        "citation": f"Inferrail Open Machine Economy Index, snapshot {summary['snapshot_id']}, "
        f"methodology {summary['methodology_version']}. https://tryinferrail.com/machine-economy/",
        "data_lag": {
            "typical_days": "7 to 14",
            "meaning": "Historical. Nothing after the window is reflected. Suits trends and "
            "background checks, not decisions that depend on what happened this week.",
        },
        "units": "USD, call-sized payments only (0 < amount <= $1), stablecoins at par",
        "totals": scenario("as_published"),
        "scenarios": {n: scenario(n) for n in order},
        "by_rail": {
            rail: {n: scenario(n, rail) for n in order} for rail in rails
        },
        "patterns_by_rail": patterns,
        "patterns_note": "Pairs can match several patterns, so these rows overlap.",
        "participants_by_rail": summary["participants"],
        "daily": [
            {"date": (start + timedelta(days=i)).date().isoformat(),
             **{f: round(v / 1e6, 2)
                for f, v in zip(("gross", "moderate", "conservative"), d, strict=True)}}
            for i, d in enumerate(summary["daily_micro_usd"])
        ],
        "limitations": [
            "A wallet is not a customer, and a settlement is not proof of delivery.",
            "Patterns describe transactions. They are not findings about ownership or intent, and "
            "a matched pattern can have an ordinary explanation.",
            "Thresholds were set by judgment after seeing data, so no error rate is known.",
            "One seller can dominate a rail. The rule that sets it apart moves the result more "
            "than any other; compare dominant_seller_kept.",
            "x402 on Base means a USDC transfer submitted by an address on the published "
            "facilitator list. Facilitators missing from the list are missing from every figure.",
            "The publisher's own payments are not removed. They change no figure materially.",
            "Other networks, MPP sessions and card or API-key sales are not observed.",
        ],
    }  # fmt: skip


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="step", required=True)
    s = sub.add_parser("summarize")
    s.add_argument("pairs", type=Path)
    s.add_argument("window", type=Path)
    b = sub.add_parser("build")
    b.add_argument("summary", type=Path)
    a = ap.parse_args()
    if a.step == "summarize":
        window = json.loads(a.window.read_text())
        out = summarize(list(read_pairs(a.pairs)), window, pairs_sha256(a.pairs))
        print(json.dumps(out, separators=(",", ":")))
    else:
        print(json.dumps(build(json.loads(a.summary.read_text())), indent=1))


if __name__ == "__main__":
    main()
