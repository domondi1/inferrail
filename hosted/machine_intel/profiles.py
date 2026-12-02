"""Build the address-profile store the paid endpoint serves. Offline, chain data only, Base only.

Profiles come from the same pair rows and patterns as the public index, restricted to one rail, so
they never depend on another rail's data. A profile states what was observed: which measurable
patterns an address's payments match, how much of its value that covers, under which thresholds.
It gives no opinion on why. Excluded addresses (the operator's own) are never profiled, but their
payments still count where the index counts them.

    python -m hosted.machine_intel.profiles PAIRS WINDOW INDEX FACILITATORS EXCLUDED OUT.sqlite3

WINDOW is the file given to `index summarize`. EXCLUDED is a private list, one address per line.
INDEX is the public index; it travels in the store, so one upload publishes both.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import zlib
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .engine import MANY_SELLERS, MODERATE, Observed, Pair, Rules, kept, observe, read_pairs
from .index import METHODOLOGY_VERSION, PATTERNS

SCHEMA = "https://tryinferrail.com/machine-economy/schema/address-profile-v2.json"
NETWORK = {"base": "eip155:8453"}
RAIL = "x402: USDC transfers of at most $1 in transactions a listed facilitator submitted"
ESTABLISHED_PAYERS = 10
MIN_PAYMENTS = 3  # fewer can't support any description
RULES = Rules()

# pattern -> (what was measured, an ordinary explanation it doesn't rule out)
MEANING = {
    "self_payment": ("paid itself", "a wallet test"),
    "dominant_seller": (
        f"payments to one seller that receives more than {RULES.dominant_share:.0%} of the rail",
        "a popular service",
    ),
    "one_time_same_amount": (
        f"a seller with {RULES.once_min_payers}+ payers where {RULES.once_share:.0%} or more paid "
        "once and nearly all paid the same amount",
        "a launch, an onboarding step or a one-off fee",
    ),
    "two_way": ("the two addresses paid each other", "a refund, or services that use each other"),
    "same_pattern": (
        f"{RULES.same_pattern_min}+ payers of one seller share the same payment count and amount "
        f"({RULES.near_pattern_min}+ when there are 20 or more payments each)",
        "one app that gives each user a wallet, or a fixed schedule",
    ),
    "single_payer_seller": (
        f"one wallet provides {RULES.single_payer_share:.0%} or more of the seller's receipts",
        "a service with one large customer",
    ),
    "fixed_price_seller": (
        f"a seller with {RULES.fixed_price_min_payments:,}+ payments, almost all at one price",
        "a flat-priced API with heavy use",
    ),
}


@dataclass
class _Side:
    """One address's payments, as payer or as recipient."""

    n: int = 0
    micro: int = 0
    moderate: int = 0
    conservative: int = 0
    recurring: int = 0
    days: Counter[int] = field(default_factory=Counter)
    partners: Counter[str] = field(default_factory=Counter)
    partner_days: dict[str, set[int]] = field(default_factory=lambda: defaultdict(set))
    matched: dict[str, list[int]] = field(default_factory=lambda: defaultdict(lambda: [0, 0]))

    def add(self, p: Pair, partner: str, o: Observed) -> None:
        self.n += p.n
        self.micro += p.micro
        self.moderate += p.micro * kept(o, MODERATE, None)
        self.conservative += p.micro * kept(o, MODERATE, MANY_SELLERS)
        self.recurring += p.micro * o.recurring
        self.partners[partner] += p.micro
        self.partner_days[partner].update(p.days)
        for day, usd in zip(p.days, p.day_usd, strict=True):
            self.days[day] += round(usd * 1e6)
        for name in PATTERNS:
            if getattr(o, name):
                self.matched[name][0] += 1
                self.matched[name][1] += p.micro


def _usd(micro: float) -> float:
    return round(micro / 1e6, 4)


def _block(s: _Side, window: int) -> dict[str, Any]:
    return {
        "payments": s.n,
        "gross_usd": _usd(s.micro),
        "moderate_usd": _usd(s.moderate),
        "conservative_usd": _usd(s.conservative),
        "counterparties": len(s.partners),
        "counterparties_on_2plus_days": sum(1 for d in s.partner_days.values() if len(d) >= 2),
        "top_counterparty_share": round(max(s.partners.values()) / s.micro, 3),
        "active_days": len(s.days),
        "usd_last_7_days": _usd(sum(v for d, v in s.days.items() if d >= window - 7)),
        "usd_previous_7_days": _usd(
            sum(v for d, v in s.days.items() if window - 14 <= d < window - 7)
        ),
    }


def _patterns(side: str, s: _Side) -> list[dict[str, Any]]:
    """Every matched pattern with its size. Confidence is about the match, not the cause."""
    out = []
    for name in PATTERNS:
        pairs, micro = s.matched.get(name, (0, 0))
        if pairs:
            rule, ordinary = MEANING[name]
            share = micro / s.micro
            out.append({
                "pattern": name, "side": side, "counterparties_matched": pairs,
                "usd_matched": _usd(micro), "share_of_this_side": round(share, 3),
                "rule": rule, "could_also_be": ordinary,
                "confidence": "high" if pairs >= 5 and share >= 0.5 else "medium"
                if share >= 0.2 else "low",
            })  # fmt: skip
    return out


def _describe(buyer: _Side | None, seller: _Side | None) -> tuple[str, str, list[str]]:
    """(actor type, confidence, basis): what the address was seen doing, never why."""
    if buyer is None and seller is None:
        return "listed_facilitator", "medium", ["on the published facilitator address list"]
    paid, earned = buyer.micro if buyer else 0, seller.micro if seller else 0
    if (buyer.n if buyer else 0) + (seller.n if seller else 0) < MIN_PAYMENTS:
        return "unknown", "low", [f"fewer than {MIN_PAYMENTS} payments"]
    if seller is not None and earned >= paid:
        payers = len(seller.partners)
        if buyer is not None and len(buyer.partners) >= 3 and paid >= 0.25 * earned:
            return "recipient_and_payer", "medium", [
                "is paid, and pays 3 or more others 25% or more of what it receives"]  # fmt: skip
        return "payment_recipient", "high" if payers >= ESTABLISHED_PAYERS else "medium", [
            f"received {seller.n} call-sized payments from {payers} wallets"]  # fmt: skip
    assert buyer is not None
    if len(buyer.partners) >= MANY_SELLERS:
        return "many_seller_payer", "high", [f"paid {len(buyer.partners)} distinct sellers"]
    if buyer.recurring >= 0.5 * buyer.micro:
        return "recurring_payer", "high", [
            f"at least half its spend went to sellers it paid on {RULES.recurring_days}+ days over "
            f"{RULES.recurring_span}+ days"]  # fmt: skip
    return "occasional_payer", "medium", ["pays, with no long-running purchase relationship"]


def build(
    pairs: list[Pair], window: Mapping[str, Any], facilitators: frozenset[str],
    excluded: frozenset[str],
) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[str, dict[str, Any]]]:  # fmt: skip
    """(profiles by (chain, address), fields shared by every profile). Base rows only."""
    pairs = [p for p in pairs if p.unit[0] == "base"]
    days = int(window["window"]["days"])
    seen = observe(pairs)
    buyers: dict[str, _Side] = defaultdict(_Side)
    sellers: dict[str, _Side] = defaultdict(_Side)
    for p in pairs:
        o = seen[(p.payer, p.unit)]
        buyers[p.payer].add(p, p.unit[1], o)
        sellers[p.unit[1]].add(p, p.payer, o)

    def size(recipient: str) -> str:
        payers = len(sellers[recipient].partners)
        if payers >= ESTABLISHED_PAYERS:
            return "10_or_more_payers"
        return "2_to_9_payers" if payers > 1 else "1_payer"

    out: dict[tuple[str, str], dict[str, Any]] = {}
    for address in sorted((set(buyers) | set(sellers) | facilitators) - excluded):
        b, s = buyers.get(address), sellers.get(address)
        actor, confidence, basis = _describe(b, s)
        buyer, seller = (_block(x, days) if x else None for x in (b, s))
        if b and buyer:
            groups: dict[str, list[int]] = defaultdict(lambda: [0, 0])
            for recipient, micro in b.partners.items():
                groups[size(recipient)][0] += 1
                groups[size(recipient)][1] += micro
            buyer["counterparty_categories"] = [
                {"category": c, "sellers": v[0], "usd": _usd(v[1])}
                for c, v in sorted(groups.items())
            ]  # fmt: skip
        out[("base", address)] = {
            "address": address, "chain": "base",
            "classification": {"actor_type": actor, "confidence": confidence, "basis": basis},
            "roles": [r for r, v in (("buyer", b), ("seller", s),
                                     ("facilitator_submitter", address in facilitators)) if v],
            "buyer": buyer, "seller": seller,
            "patterns": [x for n, v in (("buyer", b), ("seller", s)) if v for x in _patterns(n, v)],
            "observable_reliability": {
                "status": "observed_payments_only" if s else "unknown",
                "paid_in_last_7_days_of_window": bool(seller and seller["usd_last_7_days"] > 0),
                "note": "Continuity of payments, never uptime, delivery or quality.",
            },
        }  # fmt: skip
    return out, {"base": _shared(window)}


def _shared(window: Mapping[str, Any]) -> dict[str, Any]:
    start = datetime.fromisoformat(window["window"]["start"]).astimezone(UTC)
    end = start + timedelta(days=int(window["window"]["days"]))
    stamp = "%Y-%m-%dT%H:%M:%SZ"
    return {
        "$schema": SCHEMA, "observed": True, "network": NETWORK["base"],
        "evidence": {"rail": RAIL,
                     "window": {"start": start.strftime(stamp), "end": end.strftime(stamp)},
                     "verify": "recompute from the chain with the published collector",
                     "methodology": "https://tryinferrail.com/machine-economy/methodology/"},
        "freshness": {"snapshot_id": window["snapshot_id"],
                      "observed_through": end.strftime(stamp)},
        "coverage": "call-sized x402 payments on Base in the window only",
        "methodology_version": METHODOLOGY_VERSION,
        "limitations": [
            "Patterns describe transactions, not common ownership, intent or misconduct.",
            "Thresholds were set by judgment; no error rate is known.",
            "A settlement shows money moved, not that a service was delivered or good.",
            "Not a credit, security, sanctions or legitimacy assessment.",
            "Nothing after observed_through is reflected.",
        ],
        "unknown": ["operator identity", "off-chain and card purchases", "other networks",
                    "service quality"],
    }  # fmt: skip


def write_store(
    path: Path,
    profiles: Mapping[tuple[str, str], Mapping[str, Any]],
    shared: Mapping[str, Mapping[str, Any]],
    index: Mapping[str, Any],
) -> None:
    path.unlink(missing_ok=True)
    db = sqlite3.connect(path)
    db.executescript(
        "CREATE TABLE profiles (chain TEXT NOT NULL, address TEXT NOT NULL, body BLOB NOT NULL,"
        " PRIMARY KEY (chain, address)) WITHOUT ROWID;"
        "CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);"
    )
    compact = {"separators": (",", ":")}
    db.executemany(
        "INSERT INTO profiles VALUES (?, ?, ?)",
        ((c, a, zlib.compress(json.dumps(p, **compact).encode(), 9))  # type: ignore[arg-type]
         for (c, a), p in sorted(profiles.items())),
    )  # fmt: skip
    meta = {"snapshot_id": index["snapshot_id"], "methodology_version": METHODOLOGY_VERSION,
            "profiles": str(len(profiles)), "index": json.dumps(index),
            "templates": json.dumps(shared)}  # fmt: skip
    db.executemany("INSERT INTO meta VALUES (?, ?)", meta.items())
    db.commit()
    db.execute("VACUUM")
    db.close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    for name in ("pairs", "window", "index", "facilitators", "excluded", "out"):
        ap.add_argument(name, type=Path)
    a = ap.parse_args()
    window, index = (json.loads(p.read_text()) for p in (a.window, a.index))
    if index["snapshot_id"] != window["snapshot_id"]:
        raise SystemExit("the index and the window are for different snapshots")
    listed = frozenset(k.lower() for k in json.loads(a.facilitators.read_text()))
    excluded = frozenset(re.findall(r"0x[0-9a-f]{40}", a.excluded.read_text().lower()))
    profiles, shared = build(list(read_pairs(a.pairs)), window, listed, excluded)
    write_store(a.out, profiles, shared, index)
    kinds = Counter(p["classification"]["actor_type"] for p in profiles.values())
    print(json.dumps({"profiles": len(profiles), "actor_types": kinds,
                      "bytes": a.out.stat().st_size}))  # fmt: skip


if __name__ == "__main__":
    main()
