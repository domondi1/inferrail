"""Build the newest possible index snapshot from public chain data. No accounts, keys or cost.

    python -m hosted.machine_intel.refresh RAW_DIR OUT_DIR [--site docs/machine-economy]

Finds the last day the Base open dataset has published, collects whichever of its 30 days are not
in RAW_DIR yet, and writes pairs.jsonl.gz and window.json to OUT_DIR, plus the public files (index,
summary, window, checksums) to SITE/data/<snapshot>/. Days outside the window are deleted from
RAW_DIR. Prints the snapshot id, or nothing when that snapshot is already published.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

from . import index
from .engine import read_pairs

BUCKET = "https://aws-public-blockchain.s3.us-east-2.amazonaws.com/"
FACILITATORS = Path(__file__).parent / "data" / "facilitators_base.json"
DAYS = 30


def published(table: str, day: dt.date) -> bool:
    """Whether the dataset has files for a table and day."""
    prefix = f"v1.1/sonarx/base/{table}/date={day.isoformat()}/"
    query = urllib.parse.urlencode({"list-type": 2, "max-keys": 1, "prefix": prefix})
    with urllib.request.urlopen(f"{BUCKET}?{query}", timeout=60) as r:
        return bool(re.search(rb"<KeyCount>[1-9]", r.read()))


def latest_day(today: dt.date, has: Callable[[str, dt.date], bool] = published) -> dt.date:
    """The newest day both Base tables exist for. Over 21 days back, something is wrong."""
    for back in range(1, 22):
        day = today - dt.timedelta(days=back)
        if has("transactions", day) and has("transfers", day):
            return day
    raise SystemExit("the Base dataset has published nothing for 21 days")


def window(last: dt.date) -> dict[str, object]:
    start = last - dt.timedelta(days=DAYS - 1)
    return {
        "snapshot_id": (last + dt.timedelta(days=1)).isoformat(),
        "window": {"start": f"{start.isoformat()}T00:00:00+00:00", "days": DAYS},
        "sources": [
            {
                "rail": "x402-base",
                "source": "AWS Public Blockchain Data, v1.1/sonarx/base (transactions, transfers)",
                "url": "https://registry.opendata.aws/aws-public-blockchain/",
                "facilitator_list_sha256": hashlib.sha256(FACILITATORS.read_bytes()).hexdigest(),
            },
            {
                "rail": "mpp-tempo",
                "source": "Tempo public JSON-RPC",
                "url": "https://rpc.tempo.xyz",
            },
        ],
    }


def publish(site: Path, pairs: Path, spec: dict[str, object]) -> Path:
    """The public files of one snapshot, and the listing. Never replaces one."""
    sid = str(spec["snapshot_id"])
    out = site / "data" / sid
    out.mkdir(parents=True)
    summary = index.summarize(list(read_pairs(pairs)), spec, index.pairs_sha256(pairs))
    (out / "window.json").write_text(json.dumps(spec, indent=1) + "\n")
    (out / "summary.json").write_text(json.dumps(summary, separators=(",", ":")) + "\n")
    (out / "index.json").write_text(json.dumps(index.build(summary), indent=1) + "\n")
    names = ("index.json", "summary.json", "window.json")
    sums = [f"{hashlib.sha256((out / n).read_bytes()).hexdigest()}  {n}\n" for n in names]
    (out / "SHA256SUMS").write_text("".join(sums))
    listing_path = site / "data" / "snapshots.json"
    listing = json.loads(listing_path.read_text()) if listing_path.exists() else {"snapshots": []}
    entry = {
        "snapshot_id": sid,
        "path": f"/machine-economy/data/{sid}/index.json",
        "methodology_version": index.METHODOLOGY_VERSION,
        "window": spec["window"],
    }
    entries = sorted([*listing["snapshots"], entry], key=lambda s: str(s["snapshot_id"]))
    listing = {"latest": entries[-1]["snapshot_id"], "snapshots": entries}
    listing_path.write_text(json.dumps(listing, indent=1) + "\n")
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("raw", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--site", type=Path, default=Path("docs/machine-economy"))
    a = ap.parse_args()
    last = latest_day(dt.datetime.now(dt.UTC).date())
    spec = window(last)
    if (a.site / "data" / str(spec["snapshot_id"])).exists():
        return
    days = [(last - dt.timedelta(days=i)).isoformat() for i in range(DAYS - 1, -1, -1)]
    a.raw.mkdir(parents=True, exist_ok=True)
    a.out.mkdir(parents=True, exist_ok=True)
    for old in a.raw.glob("*.jsonl.gz"):
        if not any(d in old.name for d in days):
            old.unlink()

    def step(module: str, *args: str) -> None:
        command = [sys.executable, "-m", f"hosted.machine_intel.{module}", *args]
        subprocess.run(command, check=True, stdout=sys.stderr)

    step("collect_base", str(FACILITATORS), str(a.raw), *days)
    step("collect_tempo", str(a.raw), *days)
    pairs = a.out / "pairs.jsonl.gz"
    step("pairs", str(pairs), days[0], str(DAYS), str(a.raw))
    (a.out / "window.json").write_text(json.dumps(spec, indent=1) + "\n")
    publish(a.site, pairs, spec)
    print(spec["snapshot_id"])


if __name__ == "__main__":
    main()
