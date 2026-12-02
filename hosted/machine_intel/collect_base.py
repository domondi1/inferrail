"""Collect every Base x402-style payment from the AWS Public Blockchain Data open dataset.

A payment is a USDC transfer of at most $1 inside a transaction that a known x402 facilitator
submitted. That needs no RPC provider, no account and no seller directory, and anyone can repeat
it. The dataset is maintained by SonarX and published about a week behind the chain.

    python -m hosted.machine_intel.collect_base facilitators.json OUT_DIR 2026-11-24 [more dates]

Writes OUT_DIR/base-<date>.jsonl.gz, one sorted row per payment:
    [unix seconds, transaction hash, log index, payer, recipient, micro-USDC, facilitator address]

Needs duckdb. Days already collected are skipped. A day with no published data is an error.
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import importlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

ROOT = "s3://aws-public-blockchain/v1.1/sonarx/base"
USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
MAX_MICRO = 1_000_000

QUERY = """
WITH f AS MATERIALIZED (
  SELECT TRANSACTION_HASH AS h, lower(FROM_ADDRESS) AS submitter
  FROM read_parquet('{root}/transactions/date={day}/*.parquet')
  WHERE lower(FROM_ADDRESS) IN (SELECT unnest($known))
)
SELECT t.TIMESTAMP::BIGINT, t.TRANSACTION_HASH, t.LOG_INDEX::BIGINT,
       lower(t.FROM_ADDRESS), lower(t.TO_ADDRESS), t.SOURCE_VALUE::BIGINT, f.submitter
FROM read_parquet('{root}/transfers/date={day}/*.parquet') t
JOIN f ON t.TRANSACTION_HASH = f.h
WHERE lower(t.TOKEN_ADDRESS) = '{usdc}' AND t.SOURCE_VALUE > 0 AND t.SOURCE_VALUE <= {cap}
ORDER BY 1, 2, 3
"""


def connect(home: Path) -> Any:
    duckdb = importlib.import_module("duckdb")  # only this collector needs it
    home.mkdir(parents=True, exist_ok=True)
    c = duckdb.connect()
    c.execute(f"SET home_directory='{home}'; SET extension_directory='{home}'")
    c.execute("INSTALL httpfs; LOAD httpfs; SET s3_region='us-east-2'; SET s3_url_style='path'")
    c.execute("SET enable_progress_bar=false; SET preserve_insertion_order=false")
    c.execute("SET memory_limit='2GB'")
    c.execute(f"SET temp_directory='{home}/tmp'")
    return c


def collect(c: Any, known: list[str], day: str) -> list[tuple[Any, ...]]:
    # `day` is formatted into the query: only a real date may get there
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise ValueError(f"not a date: {day!r}")
    dt.date.fromisoformat(day)
    query = QUERY.format(root=ROOT, day=day, usdc=USDC, cap=MAX_MICRO)
    rows: list[tuple[Any, ...]] = c.execute(query, {"known": known}).fetchall()
    return rows


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("facilitators", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("days", nargs="+")
    a = ap.parse_args()
    known = sorted({k.lower() for k in json.loads(a.facilitators.read_text())})
    a.out.mkdir(parents=True, exist_ok=True)
    c = connect(Path(os.environ.get("DUCKDB_HOME", a.out / ".duckdb")).resolve())
    for day in a.days:
        path = a.out / f"base-{day}.jsonl.gz"
        if path.exists():
            continue
        started = time.monotonic()
        rows = collect(c, known, day)
        if not rows:
            raise SystemExit(f"{day}: no payments found")
        tmp = path.with_suffix(".tmp")
        with open(tmp, "wb") as raw, gzip.GzipFile("", "wb", 6, raw, mtime=0) as f:
            for row in rows:
                f.write((json.dumps(row, separators=(",", ":")) + "\n").encode())
        tmp.replace(path)
        took = time.monotonic() - started
        print(f"{day} {len(rows)} payments in {took:.0f} s", file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()
