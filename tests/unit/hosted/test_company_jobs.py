"""Inferrail Company Jobs: one company's open jobs from its job board's own public API, sold like
every other task (x402/MPP offer, credits, marketplace). Charged only when the board is found."""

from __future__ import annotations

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
jobs = _load("web_read_jobs", ROOT / "hosted" / "web_read" / "jobs.py")
market_rail = _load("web_read_market_rail", ROOT / "hosted" / "web_read" / "market_rail.py")

GREENHOUSE = {"jobs": [
    {"id": 1, "title": "Senior Backend Engineer", "company_name": "Acme",
     "location": {"name": "Remote - US"}, "departments": [{"name": "Engineering"}],
     "first_published": "2026-11-20T10:00:00Z", "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/1",
     "content": "&lt;p&gt;Build things at acme.com&lt;/p&gt;"},
    {"id": 2, "title": "Account Executive", "company_name": "Acme",
     "location": {"name": "London"}, "first_published": "2026-10-01T10:00:00Z",
     "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/2"},
]}  # fmt: skip
LEVER = [{"id": "a1", "text": "Data Scientist", "categories": {"location": "Berlin",
          "commitment": "Full-time"}, "createdAt": 1764000000000,
          "hostedUrl": "https://jobs.lever.co/beta/a1",
          "applyUrl": "https://jobs.lever.co/beta/a1/apply",
          "salaryRange": {"min": 90000, "max": 120000, "currency": "EUR",
                          "interval": "per-year"}}]  # fmt: skip


def boards(calls: list[str], fail: bool = False) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if fail:
            return httpx.Response(503)
        if url.startswith("https://boards-api.greenhouse.io/v1/boards/acme/jobs"):
            return httpx.Response(200, json=GREENHOUSE)
        if url.startswith("https://api.lever.co/v0/postings/beta"):
            return httpx.Response(200, json=LEVER)
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


DIRECTORY = jobs.Directory([{"ats": "lever", "slug": "beta", "company": "Beta Labs", "jobs": 1}])


def client(tmp_path, calls, fail=False, market=None):
    settings = svc.Settings(pay_to=PAY_TO, resource_url="http://testserver/v1/company",
                            data_dir=tmp_path / ("f" if fail else "d"))  # fmt: skip
    task = jobs.jobs_task(svc, b"0" * 32, client=boards(calls, fail), directory=DIRECTORY)
    return TestClient(svc.create_app(settings, task=task, market=market))


def via_market(tmp_path, body, fail=False):
    calls: list[str] = []
    c = client(tmp_path, calls, fail, market=market_rail.Market(secret=SECRET))
    r = c.post("/market/v1/company", json=body, headers={"X-RapidAPI-Proxy-Secret": SECRET})
    return r, calls


def test_a_board_url_is_read_filtered_and_newest_first(tmp_path):
    r, calls = via_market(tmp_path, {"company": "https://job-boards.greenhouse.io/acme",
                                     "keywords": ["engineer"]})  # fmt: skip
    assert r.status_code == 200, r.text
    row = r.json()
    assert row["board"] == "greenhouse:acme" and row["board_source"] == "given"
    assert row["company"] == "Acme" and row["jobs_total"] == 2 and row["jobs_matched"] == 1
    job = row["jobs"][0]
    assert job["title"] == "Senior Backend Engineer" and job["remote"] is True
    assert "description" not in job  # only when asked for
    assert r.headers["x-rapidapi-billing"] == "results=1"
    assert calls == ["https://boards-api.greenhouse.io/v1/boards/acme/jobs"]  # no content fetch


def test_a_company_name_or_domain_is_found_in_the_directory(tmp_path):
    for company in ("Beta Labs", "betalabs.io", "beta.com"):
        r, _ = via_market(tmp_path / company, {"company": company})
        assert r.status_code == 200, (company, r.text)
        row = r.json()
        assert row["board"] == "lever:beta" and row["board_source"] == "directory"
        assert row["jobs"][0]["salary"]["currency"] == "EUR"


def test_a_guessed_board_counts_only_when_its_own_data_names_the_domain(tmp_path):
    r, calls = via_market(tmp_path, {"company": "acme.com", "descriptions": True})
    assert r.status_code == 200 and r.json()["board_source"] == "verified_guess"
    assert "acme.com" in r.json()["jobs"][0]["description"]
    r, _ = via_market(tmp_path / "x", {"company": "unknown-co.com"})
    assert r.status_code == 404 and r.json()["error"] == "no_job_board_found"
    assert "x-rapidapi-billing" not in r.headers  # not billed


def test_filters_location_remote_and_date(tmp_path):
    r, _ = via_market(tmp_path, {"company": "greenhouse:acme", "locations": ["london"]})
    assert [j["title"] for j in r.json()["jobs"]] == ["Account Executive"]
    r, _ = via_market(tmp_path / "b", {"company": "greenhouse:acme", "remote_only": True})
    assert r.json()["jobs_matched"] == 1
    r, _ = via_market(tmp_path / "c", {"company": "greenhouse:acme", "posted_since": "2026-11-01"})
    assert [j["job_id"] for j in r.json()["jobs"]] == ["1"]
    r, _ = via_market(tmp_path / "d", {"company": "greenhouse:acme", "keywords": ["chef"]})
    assert r.status_code == 200 and r.json()["jobs_matched"] == 0  # an answer, billed


def test_a_board_api_failure_is_refused_uncharged(tmp_path):
    r, _ = via_market(tmp_path, {"company": "greenhouse:acme"}, fail=True)
    assert r.status_code == 502 and r.json()["charged"] is False
    assert "x-rapidapi-billing" not in r.headers


def test_input_never_reaches_a_host_outside_the_six_apis(tmp_path):
    calls: list[str] = []
    c = client(tmp_path, calls, market=market_rail.Market(secret=SECRET))
    for company in ("greenhouse:../../evil", "http://169.254.169.254/latest", "recruitee:a/b",
                    "https://evil.example/jobs.lever.co"):
        c.post("/market/v1/company", json={"company": company},
               headers={"X-RapidAPI-Proxy-Secret": SECRET})  # fmt: skip
    allowed = ("https://boards-api.greenhouse.io/", "https://api.lever.co/",
               "https://api.ashbyhq.com/", "https://apply.workable.com/",
               "https://api.smartrecruiters.com/")  # fmt: skip
    assert calls and all(u.startswith(allowed) or ".recruitee.com/api/" in u for u in calls)
    assert not any("evil" in u.split("/")[2] or "169.254" in u for u in calls)


def test_the_paid_route_quotes_a_fixed_price(tmp_path):
    c = client(tmp_path, [])
    r = c.post("/v1/company", json={"company": "stripe.com"})
    assert r.status_code == 402
    assert "per delivered company lookup" in c.get("/llms.txt").text


def test_cohost_mounts_company_jobs_only_when_configured(tmp_path):
    cohost = _load("budget_gateway_cohost_jobs", ROOT / "hosted" / "budget_gateway" / "cohost.py")

    class Hosted:
        public_base_url = "https://h.test/hosted"
        x402_network = "eip155:84532"
        x402_pay_to = "0x" + "1" * 40
        data_dir = str(tmp_path / "hosted")

    assert cohost.company_jobs_from_env(Hosted, env={}) is None
    env = {"JOBS_PAY_TO": PAY_TO, "JOBS_X402": "1", "JOBS_RETRY_SECRET": "r" * 32}
    app, settings = cohost.company_jobs_from_env(Hosted, env=env)
    assert settings.resource_url == "https://h.test/jobs/v1/company"
    assert settings.price_usd == "0.002"
    paths = cohost._jobs_paths(settings)
    assert paths["/jobs/v1/company"]["post"]["x-payment-info"]["price"]["amount"] == "0.002"
