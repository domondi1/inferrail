"""Inferrail Jobs Search: open jobs across every directory company's own job board, from a daily
snapshot streamed from disk. Charged only when the search returns jobs."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

pytest.importorskip("x402")

ROOT = Path(__file__).resolve().parents[3]
PAY_TO = "0x" + "7" * 40
SECRET = "s3cret-from-the-marketplace-dashboard"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


svc = sys.modules.get("web_read_service") or _load(
    "web_read_service", ROOT / "hosted" / "web_read" / "service.py"
)
_load("web_read_jobs", ROOT / "hosted" / "web_read" / "jobs.py")
js = _load("web_read_jobs_search", ROOT / "hosted" / "web_read" / "jobs_search.py")
market_rail = _load("web_read_market_rail", ROOT / "hosted" / "web_read" / "market_rail.py")

BOARDS = [
    {"ats": "greenhouse", "slug": "acme", "company": "Acme", "jobs": 3},
    {"ats": "lever", "slug": "beta", "company": "Beta Labs", "jobs": 1},
    {"ats": "ashby", "slug": "gone", "company": "Gone", "jobs": 1},  # 404 now: skipped
    {"ats": "greenhouse", "slug": "huge", "company": "Huge", "jobs": 50_000},  # never read
]
GREENHOUSE = {"jobs": [
    {"id": 1, "title": "Senior Data Engineer", "company_name": "Acme",
     "location": {"name": "Remote - US"}, "first_published": "2026-11-25T10:00:00Z",
     "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/1"},
    {"id": 2, "title": "Account Executive", "company_name": "Acme",
     "location": {"name": "London"}, "first_published": "2026-10-01T10:00:00Z",
     "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/2"},
    {"id": 3, "title": "Data Engineer", "company_name": "Acme",
     "location": {"name": "Berlin"}, "first_published": "2026-11-27T10:00:00Z",
     "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/3"},
]}  # fmt: skip
LEVER = [{"id": "b1", "text": "Data Engineer II", "categories": {"location": "Remote"},
          "workplaceType": "remote", "createdAt": 1795651200000,
          "hostedUrl": "https://jobs.lever.co/beta/b1"}]  # fmt: skip


def boards_api(calls: list[str]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "boards/acme/jobs" in url:
            return httpx.Response(200, json=GREENHOUSE)
        if "postings/beta" in url:
            return httpx.Response(200, json=LEVER)
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture
def built(tmp_path):
    calls: list[str] = []
    client = boards_api(calls)
    snap = js.Snapshot(tmp_path / "snap", BOARDS, lambda: client)
    asyncio.run(snap.build())
    return snap, calls


def app(tmp_path, snap):
    settings = svc.Settings(pay_to=PAY_TO, resource_url="http://testserver/v1/search",
                            data_dir=tmp_path / "svc", price_usd="0.005")  # fmt: skip
    task = js.search_task(svc, b"0" * 32, tmp_path / "snap", snapshot=snap)
    return TestClient(svc.create_app(settings, task=task, market=market_rail.Market(secret=SECRET)))


def search(c, body):
    return c.post("/market/v1/search", json=body, headers={"X-RapidAPI-Proxy-Secret": SECRET})


def test_snapshot_reads_each_board_once_skips_huge_and_missing(built):
    snap, calls = built
    meta = snap.meta()
    assert meta["boards_indexed"] == 2 and meta["boards_failed"] == 1 and meta["jobs"] == 4
    assert not any("huge" in u for u in calls)
    assert not any("content=true" in u for u in calls)  # never full descriptions


def test_search_across_companies_newest_first_and_billed(tmp_path, built):
    snap, _ = built
    r = search(app(tmp_path, snap), {"keywords": ["data engineer"]})
    assert r.status_code == 200, r.text
    row = r.json()
    assert row["jobs_matched"] == 3
    assert [j["job_id"] for j in row["jobs"]] == ["3", "b1", "1"]  # newest first
    assert {j["company"] for j in row["jobs"]} == {"Acme", "Beta Labs"}
    assert r.headers["x-rapidapi-billing"] == "results=1"


def test_filters(tmp_path, built):
    snap, _ = built
    c = app(tmp_path, snap)
    assert [j["job_id"] for j in search(c, {"keywords": ["engineer"], "remote_only": True,
                                            "max_jobs": 1}).json()["jobs"]] == ["b1"]  # fmt: skip
    assert search(c, {"locations": ["london"]}).json()["jobs"][0]["title"] == "Account Executive"
    assert search(c, {"companies": ["beta"]}).json()["jobs_matched"] == 1
    assert search(c, {"keywords": ["engineer"], "ats": ["lever"]}).json()["jobs_matched"] == 1
    assert search(c, {"posted_since": "2026-11-26"}).json()["jobs_matched"] == 2


def test_no_match_no_filter_and_no_index_are_free(tmp_path, built):
    snap, _ = built
    c = app(tmp_path, snap)
    r = search(c, {"keywords": ["chef"]})
    assert r.status_code == 404 and r.json()["error"] == "no_matches"
    assert "x-rapidapi-billing" not in r.headers
    assert search(c, {"max_jobs": 5}).status_code == 422  # at least one filter
    empty = js.Snapshot(tmp_path / "none", [], lambda: None)
    empty.ensure = lambda: None  # no background build in this test
    r = search(app(tmp_path / "x", empty), {"keywords": ["engineer"]})
    assert r.status_code == 503 and r.json()["error"] == "index_building"
    assert "x-rapidapi-billing" not in r.headers


def test_stale_snapshot_rebuilds_in_the_background(built):
    snap, _ = built
    assert not snap.stale()
    assert snap.stale(now=snap.meta()["built_at_ts"] + 2 * 86_400)


def test_cohost_mounts_jobs_search_only_when_configured(tmp_path):
    path = ROOT / "hosted" / "budget_gateway" / "cohost.py"
    cohost = _load("budget_gateway_cohost_jobsearch", path)

    class Hosted:
        public_base_url = "https://h.test/hosted"
        x402_network = "eip155:84532"
        x402_pay_to = "0x" + "1" * 40
        data_dir = str(tmp_path / "hosted")

    assert cohost.jobs_search_from_env(Hosted, env={}) is None
    env = {"JOBSEARCH_PAY_TO": PAY_TO, "JOBSEARCH_X402": "1", "JOBSEARCH_RETRY_SECRET": "r" * 32}
    _, settings = cohost.jobs_search_from_env(Hosted, env=env)
    assert settings.price_usd == "0.005"
    assert settings.resource_url == "https://h.test/job-search/v1/search"
    op = cohost._job_search_paths(settings)["/job-search/v1/search"]["post"]
    assert op["x-payment-info"]["price"]["amount"] == "0.005"
