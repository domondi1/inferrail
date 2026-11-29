"""Inferrail Jobs Search: search open jobs across every company in the job-board directory at once
(Greenhouse, Lever, Ashby, Workable, SmartRecruiters, Recruitee): "who is hiring a data engineer,
remote, posted this week?". The hiring-signal query behind sales prospecting and market research.

Served from a snapshot of every directory board, rebuilt in the background once it is older than
`max_age_s` (default a day) and streamed from disk per search, so the web process holds no job
data in memory. Each board is read from its own public API, exactly as Company Jobs reads one
(jobs.py), without descriptions. A task for `service.create_app`: x402, MPP, prepaid credits and
the marketplace rail. Charged per search that returns jobs; a search with no match, or one made
before the first snapshot exists, is refused uncharged.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import heapq
import hmac
import importlib.util
import json
import logging
import os
import sys
import time
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, WithJsonSchema, model_validator

log = logging.getLogger("inferrail.jobs_search")
HERE = Path(__file__).parent
MAX_RESULTS = 100
SKIP_BOARDS_OVER = 2000  # the largest boards (staffing firms) would dominate every search
BUILD_CONCURRENCY = 6


def _jobs() -> Any:
    key = "web_read_jobs"
    if key not in sys.modules:
        spec = importlib.util.spec_from_file_location(key, HERE / "jobs.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[key] = module
        spec.loader.exec_module(module)
    return sys.modules[key]


Ats = Literal["greenhouse", "lever", "ashby", "workable", "smartrecruiters", "recruitee"]
Term = Annotated[str, Field(min_length=1, max_length=80)]

DESCRIPTION = (
    "Search open jobs across 2,000+ companies' own job boards at once (Greenhouse, Lever, Ashby, "
    "Workable, SmartRecruiters, Recruitee) by title keywords, location, remote, posting date, "
    "board type and company: who is hiring for what, right now. Hiring signals for sales "
    "prospecting, recruiting and market research. Pay only when the search returns jobs; a "
    "retry never pays twice."
)
MPP_DESCRIPTION = ("Search open jobs across 2,000+ companies' own job boards. Charged only when "
                   "jobs are returned.")  # fmt: skip
NOTE = ("Results come from a snapshot of every directory board's public API taken at "
        "index_built_at (refreshed daily); follow url for the live posting. Newest first.")


class SearchRequest(BaseModel):
    keywords: list[Term] = Field(default_factory=list, max_length=20,
                                 description="Job title contains any of these (case-insensitive)")
    locations: list[Term] = Field(default_factory=list, max_length=20,
                                  description="Location contains any of these")
    remote_only: bool = Field(False, description="Only jobs marked remote")
    posted_since: date | None = Field(None, description="Only jobs posted on or after this date")
    ats: list[Ats] = Field(default_factory=list, max_length=6,
                           description="Only these job board types")
    companies: list[Term] = Field(default_factory=list, max_length=50,
                                  description="Company name contains any of these")
    max_jobs: int = Field(25, ge=1, le=MAX_RESULTS, description="Most jobs to return (1-100)")
    request_id: Annotated[str | None, WithJsonSchema({"type": "string", "maxLength": 128})] = Field(
        None, max_length=128,
        description="Your id, echoed back. Retrying with the same request and request_id within "
        "the recovery window returns the paid result without a second charge.")  # fmt: skip

    @model_validator(mode="after")
    def _needs_a_filter(self) -> SearchRequest:
        if not (self.keywords or self.locations or self.companies or self.remote_only
                or self.posted_since):  # fmt: skip
            raise ValueError("give at least one of keywords, locations, companies, remote_only "
                             "or posted_since")
        return self


OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "jobs": {"type": "array", "items": {"type": "object"}},
        "jobs_matched": {"type": "integer"},
        "jobs_returned": {"type": "integer"},
        "index_built_at": {"type": "string"},
        "boards_indexed": {"type": "integer"},
        "results_sha256": {"type": "string"},
    },
}


def _sha256(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


class Snapshot:
    """Every directory board's jobs, as gzipped NDJSON on disk, with a small meta file."""

    def __init__(self, data_dir: Path, boards: list[dict[str, Any]], client: Callable[[], Any],
                 max_age_s: float = 86_400) -> None:  # fmt: skip
        self.dir = data_dir
        self.path = data_dir / "jobs_snapshot.ndjson.gz"
        self.meta_path = data_dir / "jobs_snapshot.json"
        self.boards = [b for b in boards if int(b.get("jobs") or 0) <= SKIP_BOARDS_OVER]
        self.client = client
        self.max_age_s = max_age_s
        self.task: asyncio.Task[None] | None = None

    def meta(self) -> dict[str, Any] | None:
        try:
            return json.loads(self.meta_path.read_text())
        except (OSError, ValueError):
            return None

    def ready(self) -> bool:
        return self.path.exists() and self.meta() is not None

    def stale(self, now: float | None = None) -> bool:
        m = self.meta()
        return m is None or (now or time.time()) - float(m["built_at_ts"]) > self.max_age_s

    def ensure(self) -> None:
        """Start a rebuild in the background when the snapshot is missing or stale."""
        if self.stale() and (self.task is None or self.task.done()):
            self.task = asyncio.get_running_loop().create_task(self.build())

    async def build(self) -> None:
        jobs = _jobs()
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        gate = asyncio.Semaphore(BUILD_CONCURRENCY)
        ok = failed = total = 0
        started = time.time()

        async def one(board: dict[str, Any]) -> list[dict[str, Any]]:
            nonlocal ok, failed
            async with gate:
                try:
                    found = await jobs.board_jobs(self.client(), board["ats"], board["slug"],
                                                  False)
                except Exception:  # noqa: BLE001 - one board failing never stops the build
                    found = None
            if not found:
                failed += 1
                return []
            ok += 1
            name = next((j["company"] for j in found if j.get("company")), None)
            company = name or board.get("company") or board["slug"]
            return [{**{k: v for k, v in j.items() if k != "description"}, "company": company,
                     "board": f"{board['ats']}:{board['slug']}"} for j in found]  # fmt: skip

        try:
            with gzip.open(tmp, "wt", encoding="utf-8") as out:
                for i in range(0, len(self.boards), 60):  # bounded memory: 60 boards at a time
                    for rows in await asyncio.gather(*(one(b) for b in self.boards[i:i + 60])):
                        for row in rows:
                            out.write(json.dumps(row, ensure_ascii=False) + "\n")
                            total += 1
            os.replace(tmp, self.path)
            self.meta_path.write_text(json.dumps({
                "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "built_at_ts": time.time(), "boards_indexed": ok, "boards_failed": failed,
                "jobs": total, "build_s": round(time.time() - started, 1)}))  # fmt: skip
            log.info("jobs snapshot built: %d boards, %d jobs, %d failed", ok, total, failed)
        except Exception:
            log.exception("jobs snapshot build failed; the previous snapshot is kept")
            tmp.unlink(missing_ok=True)

    def search(self, body: SearchRequest) -> tuple[int, list[dict[str, Any]]]:
        """(jobs matched, newest `max_jobs` of them), streamed from disk."""
        kw = [k.lower() for k in body.keywords]
        locs = [x.lower() for x in body.locations]
        cos = [x.lower() for x in body.companies]
        ats = {f"{a}:" for a in body.ats}
        since = body.posted_since.isoformat() if body.posted_since else None
        matched = 0
        best: list[tuple[str, int, dict[str, Any]]] = []
        with gzip.open(self.path, "rt", encoding="utf-8") as f:
            for n, line in enumerate(f):
                # Cheap superset test on the raw line first: a job whose JSON text holds none
                # of the keywords (or companies) can't match, so most lines are never parsed.
                if kw or cos:
                    low = line.lower()
                    if kw and not any(k in low for k in kw):
                        continue
                    if cos and not any(c in low for c in cos):
                        continue
                job = json.loads(line)
                if kw and not any(k in (job.get("title") or "").lower() for k in kw):
                    continue
                if ats and not any(job["board"].startswith(a) for a in ats):
                    continue
                if cos and not any(c in str(job.get("company") or "").lower() for c in cos):
                    continue
                if body.remote_only and not job.get("remote"):
                    continue
                if locs:
                    where = " ".join(job.get("locations") or []).lower()
                    if not any(x in where for x in locs):
                        continue
                posted = str(job.get("posted_at") or "")
                if since and (not posted or posted[:10] < since):
                    continue
                matched += 1
                item = (posted, -n, job)
                if len(best) < body.max_jobs:
                    heapq.heappush(best, item)
                else:
                    heapq.heappushpop(best, item)
        return matched, [j for _, _, j in sorted(best, key=lambda t: (t[0], t[1]), reverse=True)]


def search_task(
    service: Any, secret: bytes, data_dir: Path, client: Any = None,
    boards: list[dict[str, Any]] | None = None, max_age_s: float = 86_400,
    snapshot: Snapshot | None = None,
) -> Any:
    """The Jobs Search task for `service.create_app`. `client`, `boards` and `snapshot` are
    injected in tests; `data_dir` holds the snapshot."""
    if len(secret) < 16:
        raise ValueError("jobs_search_retry_secret_too_short")
    holder: dict[str, Any] = {"client": client}

    def http() -> Any:
        if holder["client"] is None:
            import httpx

            holder["client"] = httpx.AsyncClient(
                headers={"user-agent": "InferrailJobsSearch/1.0"}
            )
        return holder["client"]

    rows = boards if boards is not None else _directory_rows()
    snap = snapshot or Snapshot(data_dir, rows, http, max_age_s)
    gate = asyncio.Semaphore(2)  # searches streaming the snapshot at once

    def idem(body: SearchRequest) -> str:
        message = body.model_dump_json(exclude={"request_id"}) + "\n" + (body.request_id or "")
        return hmac.new(secret, message.encode(), hashlib.sha256).hexdigest()

    async def deliver(body: SearchRequest, event: Callable[[str, str], None]
                      ) -> tuple[int, dict[str, Any]]:  # fmt: skip
        snap.ensure()
        if not snap.ready():
            event("refused", "index_building")
            return 503, {"error": "index_building", "charged": False,
                         "detail": "the job index is being built for the first time; retry in a "
                                   "few minutes"}  # fmt: skip
        async with gate:
            matched, found = await asyncio.to_thread(snap.search, body)
        meta = snap.meta() or {}
        if not found:
            event("refused", "no_matches")
            return 404, {"error": "no_matches", "charged": False, "jobs_matched": 0,
                         "index_built_at": meta.get("built_at"),
                         "detail": "no indexed job matches these filters"}  # fmt: skip
        result = {"jobs": found, "jobs_matched": matched, "jobs_returned": len(found),
                  "index_built_at": meta.get("built_at"),
                  "boards_indexed": meta.get("boards_indexed")}  # fmt: skip
        return 200, {**result, "note": NOTE, "results_sha256": _sha256(result)}

    def example(price_usd: str) -> dict[str, Any]:
        job = {"company": "Acme", "board": "greenhouse:acme", "job_id": "4012345",
               "title": "Senior Data Engineer", "department": "Data", "team": None,
               "locations": ["Remote - US"], "remote": True, "workplace_type": "remote",
               "employment_type": "Full-time", "posted_at": "2026-11-27T15:04:05Z",
               "updated_at": None, "url": "https://job-boards.greenhouse.io/acme/jobs/4012345",
               "apply_url": "https://job-boards.greenhouse.io/acme/jobs/4012345",
               "salary": None}  # fmt: skip
        result = {"jobs": [job], "jobs_matched": 214, "jobs_returned": 1,
                  "index_built_at": "2026-11-28T03:00:00Z", "boards_indexed": 2361}
        return {**result, "note": NOTE, "results_sha256": _sha256(result),
                "receipt": {"payment_ref": "0xpayer:0xnonce", "price_usd": price_usd}}

    def guide(settings: Any) -> str:
        return (
            "# Inferrail Jobs Search\n\n"
            f"> {DESCRIPTION}\n\n"
            f'POST {settings.resource_url} with JSON {{"keywords": ["data engineer"], '
            '"remote_only": true, "posted_since": "2026-11-21", "request_id": "..."}. Filters '
            '(at least one): "keywords" (title contains any), "locations", "remote_only", '
            '"posted_since" (YYYY-MM-DD), "companies" (name contains any); optional "ats" '
            '(board types) and "max_jobs" (1-100, default 25; newest first).\n'
            f"Price: ${settings.price_usd} per search that returns jobs. The first response is "
            "HTTP 402.\n"
            + (
                f"Pay with x402 v2 exact, ${settings.price_usd} USDC on {settings.network} to "
                f"{settings.x402_recipient}: sign the 402 and repeat with PAYMENT-SIGNATURE.\n"
                if settings.x402
                else ""
            )
            + (
                f"Pay with MPP on Tempo (chain {settings.mpp.chain_id}): repeat the request with "
                "Authorization: Payment <credential>.\n"
                if settings.mpp
                else ""
            )
            + "HTTP 200 = jobs returned (jobs_matched counts every match). 404 {error: "
            "no_matches}, 503 {error: index_building} and 422 (no filter, invalid request) are "
            f"not charged.\n{NOTE}\nFor one company's live jobs, use Inferrail Company Jobs.\n"
            f"Lost the response? Send the same request and request_id again within "
            f"{settings.recovery_s // 60} minutes from the same wallet: no second charge.\n"
        )

    return service.Task(
        result_noun="job search",
        credits_ref="jobs-search",
        path="/v1/search",
        request_model=SearchRequest,
        service_name="Inferrail Jobs Search",
        listing_name="Search jobs across companies",
        description=DESCRIPTION,
        mpp_description=MPP_DESCRIPTION,
        tags=["jobs search", "job postings", "hiring signals", "greenhouse", "lever", "ashby"],
        input_example={"keywords": ["data engineer"], "remote_only": True},
        output_example=example,
        output_schema=OUTPUT_SCHEMA,
        idem=idem,
        deliver=deliver,
        ledger_fields=lambda row: (None, None, None, row["jobs_returned"], row["results_sha256"]),
        guide=guide,
    )


def _directory_rows() -> list[dict[str, Any]]:
    path = HERE / "data" / "job_boards.json.gz"
    if not path.exists():
        return []
    with gzip.open(path, "rt") as f:
        return list(json.load(f))
