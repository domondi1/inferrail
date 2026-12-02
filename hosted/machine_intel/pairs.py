"""Fold collected payments into one row per (payer, seller): the engine's input.

Daily files come from `collect_base.py` and `collect_tempo.py`, in one directory.

    python -m hosted.machine_intel.pairs OUT.jsonl.gz START_DATE DAYS DIR [--chain base]

Amounts are summed as integer micro-dollars, so a total never drifts across a threshold.
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from itertools import groupby
from pathlib import Path
from typing import Any

DAY = 86400
Payment = tuple[int, str, str, str, str, int]  # time, chain, payer, recipient, tag, micro-USD
Key = tuple[str, str, str, str]  # chain, payer, recipient, tag


def without_pass_through(rows: Iterable[list[Any]]) -> Iterator[list[Any]]:
    """Rows sorted by time and transaction, minus second legs.

    Some facilitator transactions pay through a contract: payer to contract, then contract to
    seller. Counting both would double the value, so a transfer whose payer received a transfer in
    the same transaction is dropped. The contract then stands in for the seller.
    """
    for _tx, group in groupby(rows, key=lambda r: r[1]):
        legs = list(group)
        received = {r[4] for r in legs} if len(legs) > 1 else set()
        yield from (r for r in legs if r[3] not in received or r[3] == r[4])


def payments(
    directory: Path, start: dt.date, days: int, chains: Iterable[str] = ("base", "tempo")
) -> Iterator[Payment]:
    """Every payment of the window. A missing day is an error, never a silent gap."""
    for i in range(days):
        day = (start + dt.timedelta(days=i)).isoformat()
        for chain in chains:
            with gzip.open(directory / f"{chain}-{day}.jsonl.gz", "rt") as f:
                rows: Iterator[list[Any]] = (json.loads(line) for line in f)
                if chain == "base":
                    rows = without_pass_through(rows)
                for t, _tx, _log, payer, recipient, micro, last in rows:
                    yield t, chain, payer, recipient, last if chain == "tempo" else "", micro


def fold(payments: Iterable[Payment], t0: int, days: int) -> list[list[Any]]:
    """Pair rows, sorted. Payments outside the window are refused."""
    amounts: dict[Key, Counter[int]] = defaultdict(Counter)
    by_day: dict[Key, dict[int, list[int]]] = defaultdict(dict)
    span: dict[Key, list[int]] = {}
    for t, chain, payer, recipient, tag, micro in payments:
        day = (t - t0) // DAY
        if not 0 <= day < days:
            raise ValueError(f"payment at {t} is outside the window")
        key = (chain, payer, recipient, tag)
        amounts[key][micro] += 1
        cell = by_day[key].setdefault(day, [0, 0])
        cell[0] += 1
        cell[1] += micro
        seen = span.setdefault(key, [t, t])
        seen[0], seen[1] = min(seen[0], t), max(seen[1], t)
    rows = []
    for key in sorted(amounts):
        count = sum(amounts[key].values())
        total = sum(micro * n for micro, n in amounts[key].items())
        # most frequent amount; the smaller one on a tie, so the result never depends on row order
        modal = min(amounts[key].items(), key=lambda kv: (-kv[1], kv[0]))
        days_out = {str(d): [n, v / 1e6] for d, (n, v) in sorted(by_day[key].items())}
        rows.append([*key, count, total / 1e6, *span[key], days_out,
                     [[modal[0] / 1e6, modal[1]]]])  # fmt: skip
    return rows


def write(path: Path, rows: Iterable[list[Any]]) -> None:
    """Byte-identical for identical rows (no timestamp or filename in the gzip header)."""
    with open(path, "wb") as raw, gzip.GzipFile("", "wb", 9, raw, mtime=0) as f:
        for row in rows:
            f.write((json.dumps(row, separators=(",", ":")) + "\n").encode())


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("out", type=Path)
    ap.add_argument("start", type=dt.date.fromisoformat)
    ap.add_argument("days", type=int)
    ap.add_argument("directory", type=Path)
    ap.add_argument("--chain", choices=("base", "tempo"), action="append")
    a = ap.parse_args()
    chains = a.chain or ["base", "tempo"]
    t0 = int(dt.datetime.combine(a.start, dt.time(), dt.UTC).timestamp())
    rows = fold(payments(a.directory, a.start, a.days, chains), t0, a.days)
    write(a.out, rows)
    print(f"{len(rows)} pairs")


if __name__ == "__main__":
    main()
