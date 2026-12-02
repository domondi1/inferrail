"""The weekly refresh: which snapshot it builds, what it writes, and that history is append-only."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from hosted.machine_intel import index, pairs, refresh  # noqa: E402

TODAY = dt.date(2026, 12, 2)


def test_the_newest_day_needs_both_tables():
    last = {"transactions": dt.date(2026, 11, 26), "transfers": dt.date(2026, 11, 25)}
    assert refresh.latest_day(TODAY, lambda t, d: d <= last[t]) == dt.date(2026, 11, 25)
    with pytest.raises(SystemExit):
        refresh.latest_day(TODAY, lambda t, d: False)


def test_the_window_is_the_30_days_before_the_snapshot_id():
    got = refresh.window(dt.date(2026, 11, 25))
    assert got["snapshot_id"] == "2026-11-26"
    assert got["window"] == {"start": "2026-10-27T00:00:00+00:00", "days": 30}


def test_the_committed_snapshot_has_exactly_the_window_this_code_would_write():
    data = Path(__file__).resolve().parents[3] / "docs" / "machine-economy" / "data"
    latest = json.loads((data / "snapshots.json").read_text())["latest"]
    last = dt.date.fromisoformat(latest) - dt.timedelta(days=1)
    assert json.loads((data / latest / "window.json").read_text()) == refresh.window(last)


def test_publish_writes_checked_files_lists_them_and_never_replaces(tmp_path):
    rows = [["base", "0xa", "0xs", "", 1, 0.5, 1, 1, {"0": [1, 0.5]}, [[0.5, 1]]]]
    pairs.write(tmp_path / "p.gz", rows)
    site = tmp_path / "site"
    for day in (25, 18):  # the older one second: the latest must stay the newest
        spec = refresh.window(dt.date(2026, 11, day))
        out = refresh.publish(site, tmp_path / "p.gz", spec)
    for line in (out / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split("  ")
        assert hashlib.sha256((out / name).read_bytes()).hexdigest() == digest
    summary = json.loads((out / "summary.json").read_text())
    assert json.loads((out / "index.json").read_text()) == index.build(summary)
    listing = json.loads((site / "data" / "snapshots.json").read_text())
    assert listing["latest"] == "2026-11-26" and len(listing["snapshots"]) == 2
    with pytest.raises(FileExistsError):
        refresh.publish(site, tmp_path / "p.gz", spec)
