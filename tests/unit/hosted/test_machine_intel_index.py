"""Machine Economy Index build: folding payments, and an index from aggregate cells only."""

from __future__ import annotations

import datetime as dt
import gzip
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from hosted.machine_intel import collect_base, collect_tempo, index, pairs  # noqa: E402
from hosted.machine_intel.engine import read_pairs  # noqa: E402

WINDOW = {
    "snapshot_id": "t",
    "window": {"start": "2026-10-31T00:00:00+00:00", "days": 30},
    "sources": [],
}


def row(chain, payer, seller, tag="", usd=1.0, day="0"):
    return [chain, payer, seller, tag, 1, usd, 111, 222, {day: [1, usd]}, [[usd, 1]]]


DATA = [
    row("base", "0xbig", "0xdominant", usd=10.0), row("base", "0xa", "0xshop"),
    row("base", "0xself", "0xself", usd=0.5), row("base", "0xc", "0xshop", day="29"),
    row("tempo", "0xe", "0xsvc", "f" * 20), row("tempo", "0xg", "0xsvc2", "e" * 20),
    row("tempo", "0xf", "0xg"),
]  # fmt: skip


def summary(tmp_path, data=DATA):
    path = tmp_path / "p.gz"
    pairs.write(path, data)
    return index.summarize(list(read_pairs(path)), WINDOW, index.pairs_sha256(path))


def test_totals_scenarios_rails_and_daily_series_agree(tmp_path):
    got = index.build(json.loads(json.dumps(summary(tmp_path))))
    assert got["totals"] == {"gross": 14.5, "moderate": 4.0, "conservative": 4.0}
    assert got["scenarios"]["dominant_seller_kept"]["conservative"] == 14.0
    assert got["by_rail"]["mpp-tempo"]["as_published"]["gross"] == 2.0  # no plain transfer
    for f, total in got["totals"].items():
        assert sum(d[f] for d in got["daily"]) == pytest.approx(total)
        assert sum(r["as_published"][f] for r in got["by_rail"].values()) == pytest.approx(total)
    assert (got["daily"][0]["date"], got["daily"][29]["date"]) == ("2026-10-31", "2026-11-29")


def test_the_summary_holds_no_address_or_single_payment_row(tmp_path):
    text = json.dumps(summary(tmp_path))
    assert "0x" not in text and "f" * 20 not in text
    assert all(len(c) == 5 for c in summary(tmp_path)["cells"])


def test_the_fingerprint_is_of_the_rows_not_the_gzip(tmp_path):
    pairs.write(tmp_path / "a.gz", DATA)
    raw = gzip.decompress((tmp_path / "a.gz").read_bytes())
    (tmp_path / "b.gz").write_bytes(gzip.compress(raw, 1))
    assert index.pairs_sha256(tmp_path / "a.gz") == index.pairs_sha256(tmp_path / "b.gz")


def pay(t, micro, payer="a"):
    return (t, "base", payer, "s", "", micro)


def test_fold_counts_days_and_breaks_ties_by_amount_not_order():
    data = [pay(5, 20), pay(86405, 10), pay(6, 10), pay(7, 20)]
    got = pairs.fold(data, 0, 2)
    assert got == pairs.fold(data[::-1], 0, 2)
    assert got == [["base", "a", "s", "", 4, 6e-05, 5, 86405,
                    {"0": [3, 5e-05], "1": [1, 1e-05]}, [[1e-05, 2]]]]  # fmt: skip


def test_ten_payments_of_ten_cents_total_exactly_one_dollar():
    assert pairs.fold([pay(i, 100_000) for i in range(10)], 0, 1)[0][5] == 1.0


def test_payment_outside_the_window_and_missing_day_are_errors(tmp_path):
    with pytest.raises(ValueError):
        pairs.fold([pay(86400, 1)], 0, 1)
    with pytest.raises(FileNotFoundError):
        list(pairs.payments(tmp_path, dt.date(2026, 11, 1), 1))


def test_second_leg_of_a_pass_through_payment_is_not_counted_twice():
    rows = [
        [1, "0x1", 0, "a", "contract", 5, "f"], [1, "0x1", 1, "contract", "shop", 5, "f"],
        [1, "0x2", 2, "a", "shop", 5, "f"], [1, "0x2", 3, "b", "shop", 5, "f"],
        [2, "0x3", 0, "contract", "shop", 5, "f"], [3, "0x4", 0, "a", "a", 5, "f"],
    ]  # fmt: skip
    assert list(pairs.without_pass_through(rows)) == [rows[0], *rows[2:]]


def log(i, topic, *rest, micro=10_000):
    return {"transactionHash": "0xt", "logIndex": hex(i), "topics": [topic, *rest],
            "data": "0x" + f"{micro:064x}", "blockTimestamp": "0x5"}  # fmt: skip


def test_tempo_logs_keep_charges_and_plain_transfers_only():
    a, b, zero = ("0x" + "0" * 24 + c * 40 for c in "ab0")
    t, m = collect_tempo.TRANSFER, collect_tempo.WITH_MEMO
    charge = collect_tempo.MPP_MARKER + "c" * 20 + "0" * 34
    logs = [
        log(0, t, a, b), log(1, m, a, b, charge),
        log(2, t, b, a),
        log(3, t, a, b), log(4, m, a, b, "0x" + "9" * 64),  # some other memo
        log(5, t, zero, b), log(6, t, a, b, micro=1_000_001),
    ]  # fmt: skip
    got = collect_tempo.payments(logs)
    assert [(r[2], r[6]) for r in got] == [(0, "c" * 20), (2, "")]
    assert got[0][:6] == [5, "0xt", 0, "0x" + "a" * 40, "0x" + "b" * 40, 10_000]


@pytest.mark.parametrize("day", ["2026-11-24' OR 1=1", "2026-13-01", "20261124", "../x"])
def test_only_a_real_date_reaches_the_base_query(day):
    with pytest.raises(ValueError):
        collect_base.collect(None, [], day)
