"""Every published Machine Economy Index snapshot recomputes from its own published summary,
holds no wallet-level data, matches its schema and checksums, and is what the pages show."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from hosted.machine_intel import index  # noqa: E402

DOCS = ROOT / "docs" / "machine-economy"
SNAPSHOTS = sorted(DOCS.glob("data/20*/index.json"))


def test_there_is_a_published_snapshot():
    assert SNAPSHOTS


@pytest.mark.parametrize("path", SNAPSHOTS, ids=lambda p: p.parent.name)
def test_the_index_recomputes_byte_for_byte_from_the_published_summary(path):
    summary = json.loads((path.parent / "summary.json").read_text())
    assert summary["snapshot_id"] == path.parent.name
    if summary["methodology_version"] != index.METHODOLOGY_VERSION:
        pytest.skip("published under an earlier methodology version")
    assert json.dumps(index.build(summary), indent=1) + "\n" == path.read_text()


@pytest.mark.parametrize("path", SNAPSHOTS, ids=lambda p: p.parent.name)
def test_a_snapshot_publishes_no_wallet_level_data(path):
    assert {p.name for p in path.parent.iterdir()} == {
        "index.json", "summary.json", "window.json", "SHA256SUMS"}  # fmt: skip
    for p in path.parent.glob("*.json"):
        assert not re.search(r"0x[0-9a-fA-F]{8}", p.read_text()), p.name
    summary = json.loads((path.parent / "summary.json").read_text())
    assert len(summary["cells"]) < 200
    assert summary["cell_fields"] == [
        "rail", "outcome_per_scenario", "pairs", "payments", "micro_usd"]  # fmt: skip


@pytest.mark.parametrize("path", SNAPSHOTS, ids=lambda p: p.parent.name)
def test_checksums_schema_and_consistency(path):
    for line in (path.parent / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split("  ")
        assert hashlib.sha256((path.parent / name).read_bytes()).hexdigest() == digest, name
    ix = json.loads(path.read_text())
    for t in (ix["totals"], *ix["scenarios"].values()):
        assert t["gross"] >= t["moderate"] >= t["conservative"] >= 0
    for f, total in ix["totals"].items():  # the daily series and the rails add up to the totals
        assert abs(sum(d[f] for d in ix["daily"]) - total) < 0.5
        assert abs(sum(r["as_published"][f] for r in ix["by_rail"].values()) - total) < 0.05
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((DOCS / "schema" / "index-v3.json").read_text())
    jsonschema.Draft202012Validator(schema).validate(ix)


def test_every_snapshot_is_listed_and_the_latest_is_newest():
    listing = json.loads((DOCS / "data" / "snapshots.json").read_text())
    listed = {s["snapshot_id"] for s in listing["snapshots"]}
    assert listed == {p.parent.name for p in SNAPSHOTS} and listing["latest"] == max(listed)


def test_the_pages_are_built_from_the_latest_snapshot():
    spec = importlib.util.spec_from_file_location(
        "build_me_pages", ROOT / "scripts" / "build_machine_economy_pages.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["build_me_pages"] = mod
    spec.loader.exec_module(mod)
    hint = "run scripts/build_machine_economy_pages.py"
    latest = json.loads(SNAPSHOTS[-1].read_text())
    assert mod.index_page(latest) == (DOCS / "index.html").read_text(), hint
    assert mod.methodology_page() == (DOCS / "methodology" / "index.html").read_text(), hint
