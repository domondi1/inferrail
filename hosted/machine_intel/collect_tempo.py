"""Collect MPP charges, and plain stablecoin transfers, from Tempo's public RPC.

A charge is a USDC.e or pathUSD transfer whose memo starts with the MPP marker; the next ten bytes
identify the service. Plain transfers are kept only because the ring rule reads them, and are never
counted. Transfers above $1, fees, mints, burns, channel escrow and other memos are left out.

    python -m hosted.machine_intel.collect_tempo OUT_DIR 2026-11-24 [more dates]

Writes OUT_DIR/tempo-<date>.jsonl.gz, one row per transfer:
    [unix seconds, transaction hash, log index, payer, recipient, micro-USD, service tag or ""]

Sequential and unauthenticated. Days already collected are skipped. Set RPC_URL for another node.
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import os
import sys
import time
import urllib.request
from collections.abc import Iterable
from pathlib import Path
from typing import Any

TOKENS = [
    "0x20c0000000000000000000000000000000000000",  # pathUSD
    "0x20c000000000000000000000b9537d11c60e8b50",  # USDC.e
]
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
WITH_MEMO = "0x57bc7354aa85aed339e000bccffabbc529466af35f0772c8f8ee1145927de7f0"
MPP_MARKER = "0xef1ed71201"
ZERO = "0x" + "0" * 40
NOT_PAYMENTS = {
    ZERO,
    "0xfeec000000000000000000000000000000000000",  # fee manager
    "0x4d50500000000000000000000000000000000000",  # MPP channel escrow
}
MAX_MICRO = 1_000_000


def rpc(method: str, params: list[Any], tries: int = 5) -> Any:
    url = os.environ.get("RPC_URL", "https://rpc.tempo.xyz")
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    headers = {"content-type": "application/json", "user-agent": "machine-economy-index"}
    error: Exception = RuntimeError("not attempted")
    for attempt in range(tries):
        time.sleep(0.3 if attempt == 0 else 4 * attempt)
        try:
            request = urllib.request.Request(url, body, headers)
            with urllib.request.urlopen(request, timeout=120) as r:
                reply = json.load(r)
            if "error" not in reply:
                return reply["result"]
            error = RuntimeError(str(reply["error"])[:200])
        except Exception as exc:
            error = exc
    raise error


def block_at(t: int, low: int = 1) -> int:
    """The first block at or after a time. A time the chain has not reached is an error."""
    a, b = low, int(rpc("eth_blockNumber", []), 16)
    if int(rpc("eth_getBlockByNumber", [hex(b), False])["timestamp"], 16) < t:
        raise ValueError("that day is not over on the chain yet")
    while a < b:
        m = (a + b) // 2
        if int(rpc("eth_getBlockByNumber", [hex(m), False])["timestamp"], 16) < t:
            a = m + 1
        else:
            b = m
    return a


def payments(logs: Iterable[dict[str, Any]]) -> list[list[Any]]:
    """Payment rows from raw logs. A memo log directly follows the transfer it describes."""
    transfers: list[tuple[str, int, dict[str, Any]]] = []
    memos: dict[tuple[str, int], str] = {}
    for x in logs:
        tx, index = x["transactionHash"], int(x["logIndex"], 16)
        if x["topics"][0] == WITH_MEMO and len(x["topics"]) > 3:
            memos[(tx, index - 1)] = x["topics"][3]
        elif x["topics"][0] == TRANSFER:
            transfers.append((tx, index, x))
    rows = []
    for tx, index, x in transfers:
        payer, recipient = ("0x" + x["topics"][i][26:] for i in (1, 2))
        micro = int(x["data"][:66], 16)
        memo = memos.get((tx, index), "")
        if payer in NOT_PAYMENTS or recipient in NOT_PAYMENTS or not 0 < micro <= MAX_MICRO:
            continue
        if memo and not memo.startswith(MPP_MARKER):
            continue
        t = int(x["blockTimestamp"], 16)
        rows.append([t, tx, index, payer, recipient, micro, memo[12:32]])
    return sorted(rows)


def collect(first: int, end: int, span: int = 10_000) -> list[list[Any]]:
    rows: list[list[Any]] = []
    block = first
    while block < end:
        last = min(block + span, end) - 1
        query = {"address": TOKENS, "fromBlock": hex(block), "toBlock": hex(last),
                 "topics": [[TRANSFER, WITH_MEMO]]}  # fmt: skip
        try:
            logs = rpc("eth_getLogs", [query], tries=3)
        except Exception:
            if span <= 500:
                raise
            span //= 2  # too many logs for one answer
            continue
        rows += payments(logs)
        block = last + 1
    return rows


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("out", type=Path)
    ap.add_argument("days", nargs="+", type=dt.date.fromisoformat)
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    for day in a.days:
        path = a.out / f"tempo-{day.isoformat()}.jsonl.gz"
        if path.exists():
            continue
        t0 = int(dt.datetime.combine(day, dt.time(), dt.UTC).timestamp())
        first = block_at(t0)
        rows = collect(first, block_at(t0 + 86400, first))
        tmp = path.with_suffix(".tmp")
        with open(tmp, "wb") as raw, gzip.GzipFile("", "wb", 6, raw, mtime=0) as f:
            for row in rows:
                f.write((json.dumps(row, separators=(",", ":")) + "\n").encode())
        tmp.replace(path)
        print(f"{day} {len(rows)} transfers", file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()
