"""Machine Economy Index engine: what the chain shows about each (payer, seller) pair.

Pure functions over public-chain aggregates: no network, no clock, no randomness, standard library
only. There are no hidden inputs. No address list, seller name, exclusion or hand-made label takes
part, so anyone who collects the same days gets the same result. Each rail is computed on its own:
leaving one out never changes the other.

`observe` records which measurable patterns a pair matches. `kept` then decides, for a given set of
patterns to remove, whether the pair counts. The patterns describe transactions. They are not
findings about ownership, intent or misconduct.
"""

from __future__ import annotations

import gzip
import json
import math
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

Unit = tuple[str, str, str]  # (chain, recipient, MPP realm fingerprint or "")
Key = tuple[str, Unit]  # (payer, unit)


@dataclass(frozen=True)
class Rules:
    """Every threshold. They were set by judgment, not fitted to labeled cases."""

    dominant_share: float = 0.5  # of the rail's gross value
    same_pattern_min: int = 25  # payers sharing one exact (count, amount), count 3-19
    near_pattern_min: int = 8  # payers sharing a near-identical pattern, count >= 20
    once_min_payers: int = 100
    once_share: float = 0.95
    once_amount_share: float = 0.90
    single_payer_share: float = 0.8
    fixed_price_min_payments: int = 100_000
    fixed_price_share: float = 0.995
    recurring_days: int = 3
    recurring_span: int = 7


@dataclass(frozen=True)
class Pair:
    """One payer's call-sized payments to one seller unit inside the window."""

    payer: str
    unit: Unit
    n: int
    usd: float
    days: tuple[int, ...]
    modal_amount: float
    modal_count: int
    day_usd: tuple[float, ...]  # USD on each entry of `days`

    @property
    def plain(self) -> bool:
        """A Tempo transfer with no payment memo: read for two-way payments, never counted."""
        return self.unit[0] == "tempo" and self.unit[2] == ""

    @property
    def micro(self) -> int:
        return round(self.usd * 1e6)


class Observed(NamedTuple):
    """What was measured about one pair. Booleans are patterns; `sellers` is a count."""

    self_payment: bool
    dominant_seller: bool  # the seller alone receives most of the rail's gross value
    one_time_same_amount: bool  # nearly all of the seller's payers bought once, for one amount
    two_way: bool  # the seller also paid this payer
    same_pattern: bool  # many payers of this seller share one purchase pattern
    single_payer_seller: bool  # one wallet provides most of the seller's receipts
    fixed_price_seller: bool  # very many payments at (almost) one price
    sellers: int  # distinct sellers this payer paid on this rail
    recurring: bool  # bought on several days over a week or more


# What each published filter removes. `many_sellers` means the payer paid that many sellers or more.
MODERATE = frozenset({"self_payment", "dominant_seller", "one_time_same_amount", "two_way",
                      "same_pattern"})  # fmt: skip
MANY_SELLERS = 20


def read_pairs(path: Path) -> Iterator[Pair]:
    """Rows: [chain, payer, recipient, tag, n, usd, first, last, {day: [n, usd]}, [[amount, n]]]."""
    with gzip.open(path, "rt") as f:
        for line in f:
            row = json.loads(line)
            chain, payer, recipient, tag, n, usd, _first, _last, days, amounts = row[:10]
            order = sorted(days, key=int)
            yield Pair(
                payer=payer,
                unit=(chain, recipient, tag),
                n=n,
                usd=usd,
                days=tuple(int(d) for d in order),
                modal_amount=amounts[0][0],
                modal_count=amounts[0][1],
                day_usd=tuple(days[d][1] for d in order),
            )


def _signature(p: Pair) -> tuple[object, ...] | None:
    if p.n >= 20:  # about 5% wide count bins
        return ("near", p.modal_amount, len(p.days), round(math.log(p.n) * 20))
    if p.n >= 3:
        return ("exact", p.modal_amount, p.n)
    return None


def _one_time_amounts(by_unit: Mapping[Unit, list[Pair]], rules: Rules) -> dict[Unit, int]:
    """Units where nearly everyone bought once, for one amount: that amount in micro-USD."""
    out: dict[Unit, int] = {}
    for unit, pairs in by_unit.items():
        if len(pairs) < rules.once_min_payers:
            continue
        once = [p for p in pairs if p.n == 1]
        if len(once) / len(pairs) < rules.once_share:
            continue
        counts = Counter(p.micro for p in once)
        amount, count = min(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        if count / len(pairs) >= rules.once_amount_share:
            out[unit] = amount
    return out


def observe(pairs: Iterable[Pair], rules: Rules | None = None) -> dict[Key, Observed]:
    """The observed patterns of every counted pair (plain Tempo transfers get no entry)."""
    rules = rules or Rules()
    everything = list(pairs)
    counted = [p for p in everything if not p.plain]
    paid: dict[tuple[str, str], set[str]] = defaultdict(set)  # (chain, payer) -> recipients
    for p in everything:
        paid[(p.unit[0], p.payer)].add(p.unit[1])
    by_unit: dict[Unit, list[Pair]] = defaultdict(list)
    signatures: dict[Unit, Counter[tuple[object, ...]]] = defaultdict(Counter)
    sellers_of: dict[tuple[str, str], set[str]] = defaultdict(set)
    gross: Counter[str] = Counter()
    receipts: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    payments: Counter[tuple[str, str]] = Counter()
    amounts: dict[tuple[str, str], Counter[float]] = defaultdict(Counter)
    for p in counted:
        chain, seller = p.unit[0], (p.unit[0], p.unit[1])
        by_unit[p.unit].append(p)
        sellers_of[(chain, p.payer)].add(p.unit[1])
        gross[chain] += p.micro
        receipts[seller][p.payer] += p.micro
        payments[seller] += p.n
        amounts[seller][p.modal_amount] += p.modal_count
        if s := _signature(p):
            signatures[p.unit][s] += 1
    shared = {
        unit: {
            s for s, c in counts.items()
            if c >= (rules.near_pattern_min if s[0] == "near" else rules.same_pattern_min)
        }
        for unit, counts in signatures.items()
    }  # fmt: skip
    one_time = _one_time_amounts(by_unit, rules)
    dominant = {k for k, v in receipts.items() if v.total() > rules.dominant_share * gross[k[0]]}
    single = {k for k, v in receipts.items() if max(v.values()) >= rules.single_payer_share
              * v.total()}  # fmt: skip
    fixed = {
        k for k, n in payments.items()
        if n >= rules.fixed_price_min_payments
        and max(amounts[k].values()) >= rules.fixed_price_share * n
    }  # fmt: skip
    out: dict[Key, Observed] = {}
    for p in counted:
        chain, recipient, _tag = p.unit
        seller = (chain, recipient)
        out[(p.payer, p.unit)] = Observed(
            self_payment=p.payer == recipient,
            dominant_seller=seller in dominant,
            one_time_same_amount=p.n == 1 and one_time.get(p.unit) == p.micro,
            two_way=p.payer != recipient and p.payer in paid.get((chain, recipient), ()),
            same_pattern=_signature(p) in shared.get(p.unit, ()),
            single_payer_seller=seller in single,
            fixed_price_seller=seller in fixed,
            sellers=len(sellers_of[(chain, p.payer)]),
            recurring=len(p.days) >= rules.recurring_days
            and p.days[-1] - p.days[0] >= rules.recurring_span,
        )
    return out


def kept(o: Observed, removed: frozenset[str], many_sellers: int | None) -> bool:
    """Whether a pair counts without these patterns and without payers of that many sellers."""
    if many_sellers is not None and o.sellers >= many_sellers:
        return False
    return not any(getattr(o, name) for name in removed)
