"""Inferrail Company Jobs: one company's open jobs, read live from its job board's own public API
(Greenhouse, Lever, Ashby, Workable, SmartRecruiters, Recruitee), in one schema, filtered.

A task for `service.create_app` (see `service.Task`), so it sells through the same rails as Web
Read: x402, MPP, prepaid credits with an API key, and an API marketplace. One delivered company
lookup is one result, including a board that has no job matching the filters (that is an answer:
"not hiring for this"). A company whose board can't be found, or a board API that fails, is
refused uncharged.

The board is found from what the buyer gives: a board URL or "ats:slug" (used as given), a company
domain or name (looked up in a directory of known public boards, data/job_boards.json.gz), or a
domain whose guessed board slug is confirmed by the board's own data (its company name or its
postings name the domain). Only the six ATS APIs below are ever called, so no buyer input can
point a request anywhere else.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import hmac
import html as htmllib
import json
import re
import time
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote, urlsplit

from pydantic import BaseModel, Field, WithJsonSchema, field_validator

ATS = ("greenhouse", "lever", "ashby", "workable", "smartrecruiters", "recruitee")
DIRECTORY = Path(__file__).with_name("data") / "job_boards.json.gz"
MAX_JOBS = 500
BOARD_TIMEOUT_S = 20.0

PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("greenhouse", re.compile(r"(?:job-boards|boards)(?:\.eu)?\.greenhouse\.io/"
                              r"(?:embed/job_board(?:/js)?\?for=)?([A-Za-z0-9_-]+)")),
    ("greenhouse", re.compile(r"boards-api\.greenhouse\.io/v1/boards/([A-Za-z0-9_-]+)")),
    ("lever", re.compile(r"jobs(?:\.eu)?\.lever\.co/([A-Za-z0-9_.-]+)")),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)")),
    ("workable", re.compile(r"apply\.workable\.com/([A-Za-z0-9_-]+)")),
    ("smartrecruiters", re.compile(r"(?:careers|jobs)\.smartrecruiters\.com/([A-Za-z0-9_-]+)")),
    ("recruitee", re.compile(r"([A-Za-z0-9-]+)\.recruitee\.com")),
]  # fmt: skip
NOT_SLUGS = {"embed", "api", "v1", "jobs", "job", "boards", "www", "careers", "static", "assets",
             "js", "css"}  # fmt: skip
_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.%-]{0,99}$")

SOURCE = ("Each company's own job board, read live from its public API (Greenhouse, Lever, Ashby, "
          "Workable, SmartRecruiters or Recruitee).")  # fmt: skip
NOTE = (
    "Jobs are what the board's public API listed at checked_at. board_source says how the board "
    "was found: given (your board URL or ats:slug), directory (a known public board for that "
    "company), or verified_guess (a guessed board whose own data names your domain)."
)
DESCRIPTION = (
    "Get a company's open jobs, live from its own job board (Greenhouse, Lever, Ashby, Workable, "
    "SmartRecruiters, Recruitee): title, department, locations, remote, employment type, salary "
    "when posted, posted date and apply URL, filtered by keyword, location, remote and date. "
    "Give a board URL, a domain or a company name. Hiring signals for sales and research. Pay "
    "only when the company's board is found; a retry never pays twice."
)
MPP_DESCRIPTION = ("A company's open jobs, live from its own job board, filtered. Charged only "
                   "when the board is found.")  # fmt: skip


class JobsRequest(BaseModel):
    company: str = Field(..., min_length=2, max_length=300, description=(
        "A job board URL (e.g. https://jobs.lever.co/acme), 'ats:slug' (e.g. greenhouse:stripe), "
        "a company domain (stripe.com) or a company name"))  # fmt: skip
    keywords: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(
        default_factory=list, max_length=20,
        description="Keep jobs whose title contains any of these (case-insensitive)")  # fmt: skip
    locations: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(
        default_factory=list, max_length=20,
        description="Keep jobs whose location contains any of these")  # fmt: skip
    remote_only: bool = Field(False, description="Keep only jobs marked remote")
    posted_since: date | None = Field(None, description="Keep jobs posted on or after this date")
    descriptions: bool = Field(False, description="Include each job's full description text")
    max_jobs: int = Field(100, ge=1, le=MAX_JOBS, description="Most jobs to return (1-500)")
    request_id: Annotated[str | None, WithJsonSchema({"type": "string", "maxLength": 128})] = Field(
        None, max_length=128,
        description="Your id, echoed back. Retrying with the same request and request_id within "
        "the recovery window returns the paid result without a second charge.")  # fmt: skip

    @field_validator("company")
    @classmethod
    def _company(cls, v: str) -> str:
        v = v.strip()
        if not v or any(c in v for c in "\r\n\t"):
            raise ValueError("give a board URL, ats:slug, a domain or a company name")
        return v


JOB_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {k: {"type": ["string", "null"]} for k in (
        "job_id", "title", "department", "team", "workplace_type", "employment_type",
        "posted_at", "updated_at", "url", "apply_url", "description")} | {
        "locations": {"type": "array", "items": {"type": "string"}},
        "remote": {"type": ["boolean", "null"]},
        "salary": {"type": ["object", "null"]},
    },
}  # fmt: skip
OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "company": {"type": ["string", "null"]},
        "board": {"type": "string", "description": "ats:slug"},
        "board_url": {"type": "string"},
        "board_source": {"type": "string", "enum": ["given", "directory", "verified_guess"]},
        "jobs_total": {"type": "integer"},
        "jobs_matched": {"type": "integer"},
        "jobs_returned": {"type": "integer"},
        "jobs": {"type": "array", "items": JOB_SCHEMA},
        "checked_at": {"type": "string"},
        "results_sha256": {"type": "string"},
    },
}


def detect(text: str) -> list[tuple[str, str]]:
    """Every (ats, slug) referenced in a URL, in order, unique."""
    out: dict[tuple[str, str], None] = {}
    for ats, rx in PATTERNS:
        for m in rx.finditer(text):
            slug = m.group(1).strip(".").rstrip("/")
            if slug and slug.lower() not in NOT_SLUGS and _SLUG.match(slug):
                out.setdefault((ats, slug), None)
    return list(out)


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _domain(value: str) -> str | None:
    if " " in value or "." not in value:
        return None
    host = urlsplit(value if "://" in value else f"https://{value}").hostname or ""
    host = host.lower().removeprefix("www.")
    return host if re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", host) else None


class Directory:
    """Known public boards: (ats, slug, company, jobs), looked up by slug or company name."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.by_key: dict[str, list[dict[str, Any]]] = {}
        for row in sorted(rows, key=lambda r: -int(r.get("jobs") or 0)):
            for key in {_norm(row["slug"]), _norm(str(row.get("company") or ""))} - {""}:
                self.by_key.setdefault(key, []).append(row)

    @classmethod
    def load(cls, path: Path = DIRECTORY) -> Directory:
        if not path.exists():
            return cls([])
        with gzip.open(path, "rt") as f:
            return cls(json.load(f))

    def find(self, term: str) -> dict[str, Any] | None:
        hits = self.by_key.get(_norm(term))
        return hits[0] if hits else None


def api_url(ats: str, slug: str, content: bool) -> str:
    s = quote(slug, safe="")
    return {
        "greenhouse": f"https://boards-api.greenhouse.io/v1/boards/{s}/jobs"
        + ("?content=true" if content else ""),
        "lever": f"https://api.lever.co/v0/postings/{s}?mode=json",
        "ashby": f"https://api.ashbyhq.com/posting-api/job-board/{s}?includeCompensation=true",
        "workable": f"https://apply.workable.com/api/v1/widget/accounts/{s}",
        "smartrecruiters": f"https://api.smartrecruiters.com/v1/companies/{s}/postings?limit=100",
        "recruitee": f"https://{s}.recruitee.com/api/offers/",
    }[ats]


def board_url(ats: str, slug: str) -> str:
    return {
        "greenhouse": f"https://job-boards.greenhouse.io/{slug}",
        "lever": f"https://jobs.lever.co/{slug}",
        "ashby": f"https://jobs.ashbyhq.com/{slug}",
        "workable": f"https://apply.workable.com/{slug}",
        "smartrecruiters": f"https://jobs.smartrecruiters.com/{slug}",
        "recruitee": f"https://{slug}.recruitee.com",
    }[ats]


def _text(value: Any, limit: int = 20000) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    s = htmllib.unescape(htmllib.unescape(value))
    s = re.sub(r"<(br|/p|/li|/h\d|/div)\s*/?>", "\n", s, flags=re.IGNORECASE)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r"\s*\n\s*", "\n", s).strip()
    return s[:limit] or None


def _iso(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):  # Lever: epoch milliseconds
        return datetime.fromtimestamp(value / 1000, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)


def _remote(location: Any) -> bool | None:
    if not isinstance(location, str):
        return None
    return True if re.search(r"\bremote\b|anywhere", location, re.IGNORECASE) else None


def _job(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"company": None, "job_id": None, "title": None, "department": None,
            "team": None, "locations": [], "remote": None, "workplace_type": None,
            "employment_type": None, "posted_at": None, "updated_at": None, "url": None,
            "apply_url": None, "salary": None, "description": None}  # fmt: skip
    base.update({k: v for k, v in kw.items() if v is not None})
    base["locations"] = [loc for loc in dict.fromkeys(base["locations"]) if loc]
    return base


def _salary(lo: Any, hi: Any, currency: Any, interval: Any) -> dict[str, Any]:
    return {"min": lo, "max": hi, "currency": currency, "interval": interval}


def normalise(ats: str, slug: str, data: Any) -> list[dict[str, Any]]:
    """The board API's response → jobs in one schema."""
    jobs: list[dict[str, Any]] = []
    if ats == "greenhouse":
        for j in (data or {}).get("jobs", []):
            depts = [d.get("name") for d in j.get("departments") or [] if d.get("name")]
            offices = [o.get("name") for o in j.get("offices") or [] if o.get("name")]
            loc = (j.get("location") or {}).get("name")
            jobs.append(_job(company=j.get("company_name"), job_id=str(j.get("id")),
                             title=j.get("title"), department=depts[0] if depts else None,
                             locations=[loc, *offices], remote=_remote(loc),
                             posted_at=_iso(j.get("first_published")),
                             updated_at=_iso(j.get("updated_at")), url=j.get("absolute_url"),
                             apply_url=j.get("absolute_url"),
                             description=_text(j.get("content"))))  # fmt: skip
    elif ats == "lever":
        for j in data if isinstance(data, list) else []:
            cat = j.get("categories") or {}
            sal = j.get("salaryRange") or None
            jobs.append(_job(job_id=j.get("id"), title=j.get("text"),
                             department=cat.get("department"), team=cat.get("team"),
                             locations=[cat.get("location"), *(cat.get("allLocations") or [])],
                             remote=(j.get("workplaceType") == "remote")
                             or _remote(cat.get("location")),
                             workplace_type=j.get("workplaceType"),
                             employment_type=cat.get("commitment"),
                             posted_at=_iso(j.get("createdAt")), url=j.get("hostedUrl"),
                             apply_url=j.get("applyUrl"),
                             salary=_salary(sal.get("min"), sal.get("max"), sal.get("currency"),
                                            sal.get("interval")) if sal else None,
                             description=_text(j.get("descriptionPlain")
                                               or j.get("description"))))  # fmt: skip
    elif ats == "ashby":
        for j in (data or {}).get("jobs", []):
            if j.get("isListed") is False:
                continue
            comp = (j.get("compensation") or {}).get("summaryComponents") or []
            pay = next((c for c in comp if c.get("compensationType") == "Salary"), None)
            jobs.append(_job(job_id=j.get("id"), title=j.get("title"),
                             department=j.get("department"), team=j.get("team"),
                             locations=[j.get("location"), *[s.get("location") for s in
                                                             j.get("secondaryLocations") or []]],
                             remote=j.get("isRemote"), workplace_type=j.get("workplaceType"),
                             employment_type=j.get("employmentType"),
                             posted_at=_iso(j.get("publishedAt")), url=j.get("jobUrl"),
                             apply_url=j.get("applyUrl") or j.get("jobUrl"),
                             salary=_salary(pay.get("minValue"), pay.get("maxValue"),
                                            pay.get("currencyCode"), pay.get("interval"))
                             if pay else None,
                             description=_text(j.get("descriptionPlain")
                                               or j.get("descriptionHtml"))))  # fmt: skip
    elif ats == "workable":
        company = (data or {}).get("name")
        for j in (data or {}).get("jobs", []):
            loc = ", ".join(x for x in (j.get("city"), j.get("state"), j.get("country")) if x)
            jobs.append(_job(company=company, job_id=j.get("shortcode"), title=j.get("title"),
                             department=j.get("department") or None, locations=[loc or None],
                             remote=bool(j.get("telecommuting")),
                             employment_type=j.get("employment_type") or None,
                             posted_at=_iso(j.get("published_on") or j.get("created_at")),
                             url=j.get("url"),
                             apply_url=j.get("application_url") or j.get("url")))  # fmt: skip
    elif ats == "smartrecruiters":
        for j in (data or {}).get("content", []):
            loc = j.get("location") or {}
            where = ", ".join(x for x in (loc.get("city"), loc.get("region"), loc.get("country"))
                              if x)  # fmt: skip
            url = f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}"
            jobs.append(_job(company=(j.get("company") or {}).get("name"), job_id=j.get("id"),
                             title=j.get("name"),
                             department=(j.get("department") or {}).get("label"),
                             locations=[where or None], remote=loc.get("remote"),
                             employment_type=(j.get("typeOfEmployment") or {}).get("label"),
                             posted_at=_iso(j.get("releasedDate")), url=url,
                             apply_url=url))  # fmt: skip
    elif ats == "recruitee":
        for j in (data or {}).get("offers", []):
            loc = ", ".join(x for x in (j.get("city"), j.get("country")) if x)
            jobs.append(_job(company=j.get("company_name"), job_id=str(j.get("id")),
                             title=j.get("title"), department=j.get("department"),
                             locations=[loc or None], remote=j.get("remote"),
                             employment_type=j.get("employment_type_code"),
                             posted_at=_iso(j.get("published_at") or j.get("created_at")),
                             url=j.get("careers_url"),
                             apply_url=j.get("careers_apply_url") or j.get("careers_url"),
                             description=_text(j.get("description"))))  # fmt: skip
    return jobs


def matches(job: dict[str, Any], body: JobsRequest) -> bool:
    title = (job.get("title") or "").lower()
    if body.keywords and not any(k.lower() in title for k in body.keywords):
        return False
    if body.remote_only and not job.get("remote"):
        return False
    if body.locations:
        where = " ".join(job.get("locations") or []).lower()
        if not any(loc.lower() in where for loc in body.locations):
            return False
    if body.posted_since and job.get("posted_at"):
        try:
            posted = datetime.fromisoformat(str(job["posted_at"]).replace("Z", "+00:00"))
        except ValueError:
            return True
        if posted.date() < body.posted_since:
            return False
    return True


def confirms(domain: str, jobs: list[dict[str, Any]]) -> bool:
    """Does a guessed board's own data say it belongs to `domain`'s company?"""
    stem = _norm(domain.split(".")[0])
    if any(_norm(str(j["company"])) == stem for j in jobs if j.get("company")):
        return True
    return any(domain in (str(j.get("description") or "") + str(j.get("url") or "")).lower()
               for j in jobs[:200])  # fmt: skip


class BoardFailed(Exception):
    """A board API failed (not "no such board"): nothing is charged."""


def _sha256(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


async def board_jobs(
    client: Any, ats: str, slug: str, content: bool
) -> list[dict[str, Any]] | None:
    """All jobs on one board; None when the board doesn't exist; BoardFailed on an API error."""

    async def get(url: str) -> Any:
        try:
            r = await client.get(url, timeout=BOARD_TIMEOUT_S, follow_redirects=False)
        except Exception as exc:  # noqa: BLE001 - network failure: refused uncharged
            raise BoardFailed(f"{ats} API unreachable") from exc
        if r.status_code in (404, 410):
            return None
        if r.status_code != 200:
            raise BoardFailed(f"{ats} API answered HTTP {r.status_code}")
        try:
            return r.json()
        except ValueError as exc:
            raise BoardFailed(f"{ats} API returned no JSON") from exc

    data = await get(api_url(ats, slug, content))
    if data is None:
        return None
    if ats == "smartrecruiters":  # paginated; an empty company is indistinguishable from none
        items = list(data.get("content") or [])
        total = int(data.get("totalFound") or 0)
        while len(items) < min(total, 2000):
            page = await get(api_url(ats, slug, content) + f"&offset={len(items)}")
            if not page or not page.get("content"):
                break
            items += page["content"]
        if not items:
            return None
        data = {**data, "content": items}
    return normalise(ats, slug, data)


async def resolve(body: JobsRequest, directory: Directory, client: Any
                  ) -> tuple[str, str, str, list[dict[str, Any]]] | None:  # fmt: skip
    """(ats, slug, board_source, jobs) for the company asked about, or None if no board.
    Boards that don't name their company (Lever, Ashby) get the directory's name."""
    found = await _resolve(body, directory, client)
    if found is not None:
        ats, slug, _, jobs = found
        known = directory.find(slug)
        if known and known["ats"] == ats and known["slug"] == slug and known.get("company"):
            for job in jobs:
                job.setdefault("company", None)
                job["company"] = job["company"] or known["company"]
    return found


async def _resolve(body: JobsRequest, directory: Directory, client: Any
                   ) -> tuple[str, str, str, list[dict[str, Any]]] | None:  # fmt: skip
    value = body.company
    head, _, rest = value.partition(":")
    if head.lower() in ATS and rest and "//" not in rest:
        slug = rest.strip().strip("/")
        if not _SLUG.match(slug):
            return None
        jobs = await board_jobs(client, head.lower(), slug, body.descriptions)
        return (head.lower(), slug, "given", jobs) if jobs is not None else None
    found = detect(value)
    if found:
        ats, slug = found[0]
        jobs = await board_jobs(client, ats, slug, body.descriptions)
        return (ats, slug, "given", jobs) if jobs is not None else None
    domain = _domain(value)
    terms = [domain.split(".")[0], domain.replace(".", "")] if domain else [value]
    for term in terms:
        row = directory.find(term)
        if row is not None:
            jobs = await board_jobs(client, row["ats"], row["slug"], body.descriptions)
            if jobs is not None:
                return row["ats"], row["slug"], "directory", jobs
    if not domain:
        return None
    stem = domain.split(".")[0]
    for slug in dict.fromkeys([stem, stem.replace("-", ""), domain.replace(".", "")]):
        for ats in ("greenhouse", "lever", "ashby"):
            # A guess needs the board's own data to confirm it; Greenhouse names the company
            # only with content, so read it for a guess whatever the buyer asked for.
            jobs = await board_jobs(client, ats, slug, True)
            if jobs and confirms(domain, jobs):
                return ats, slug, "verified_guess", jobs
    return None


async def lookup(body: JobsRequest, directory: Directory, client: Any) -> dict[str, Any] | None:
    found = await resolve(body, directory, client)
    if found is None:
        return None
    ats, slug, how, jobs = found
    matched = [j for j in jobs if matches(j, body)]
    matched.sort(key=lambda j: str(j.get("posted_at") or ""), reverse=True)
    returned = matched[: body.max_jobs]
    if not body.descriptions:
        returned = [{k: v for k, v in j.items() if k != "description"} for j in returned]
    names = [j["company"] for j in jobs if j.get("company")]
    result = {
        "company": names[0] if names else slug,
        "board": f"{ats}:{slug}",
        "board_url": board_url(ats, slug),
        "board_source": how,
        "jobs_total": len(jobs),
        "jobs_matched": len(matched),
        "jobs_returned": len(returned),
        "jobs": [{k: v for k, v in j.items() if k != "company"} for j in returned],
    }
    return {**result, "note": NOTE, "source": SOURCE,
            "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "results_sha256": _sha256(result)}  # fmt: skip


def jobs_task(service: Any, secret: bytes, client: Any = None,
              directory: Directory | None = None) -> Any:  # fmt: skip
    """The Company Jobs task for `service.create_app` (`service` is the loaded Web Read module).
    `client` is an httpx.AsyncClient (injected in tests); `secret` keys the retry identity."""
    if len(secret) < 16:
        raise ValueError("company_jobs_retry_secret_too_short")
    boards = directory or Directory.load()
    holder: dict[str, Any] = {"client": client}
    gate = asyncio.Semaphore(8)  # board reads in flight at once, across all buyers

    def http() -> Any:
        if holder["client"] is None:
            import httpx

            holder["client"] = httpx.AsyncClient(
                headers={"user-agent": "InferrailCompanyJobs/1.0"}
            )
        return holder["client"]

    def idem(body: JobsRequest) -> str:
        message = body.model_dump_json(exclude={"request_id"}) + "\n" + (body.request_id or "")
        return hmac.new(secret, message.encode(), hashlib.sha256).hexdigest()

    async def deliver(body: JobsRequest, event: Callable[[str, str], None]
                      ) -> tuple[int, dict[str, Any]]:  # fmt: skip
        try:
            async with gate:
                row = await lookup(body, boards, http())
        except BoardFailed as exc:
            event("refused", "upstream_failed")
            return 502, {"error": "upstream_failed", "detail": exc.args[0], "charged": False}
        if row is None:
            event("refused", "no_job_board_found")
            return 404, {"error": "no_job_board_found", "charged": False,
                         "detail": "no public job board found for this company; give its board "
                                   "URL (e.g. https://jobs.lever.co/acme) or ats:slug"}  # fmt: skip
        return 200, row

    def example(price_usd: str) -> dict[str, Any]:
        job = {"job_id": "4012345", "title": "Senior Backend Engineer", "department": "Engineering",
               "team": None, "locations": ["Remote - US"], "remote": True,
               "workplace_type": "remote", "employment_type": "Full-time",
               "posted_at": "2026-11-20T15:04:05Z", "updated_at": None,
               "url": "https://job-boards.greenhouse.io/acme/jobs/4012345",
               "apply_url": "https://job-boards.greenhouse.io/acme/jobs/4012345",
               "salary": {"min": 180000, "max": 220000, "currency": "USD", "interval": "year"}}
        result = {"company": "Acme", "board": "greenhouse:acme",
                  "board_url": "https://job-boards.greenhouse.io/acme", "board_source": "directory",
                  "jobs_total": 42, "jobs_matched": 1, "jobs_returned": 1, "jobs": [job]}
        return {**result, "note": NOTE, "source": SOURCE, "checked_at": "2026-11-28T00:00:00Z",
                "results_sha256": _sha256(result),
                "receipt": {"payment_ref": "0xpayer:0xnonce", "price_usd": price_usd}}  # fmt: skip

    def guide(settings: Any) -> str:
        return (
            "# Inferrail Company Jobs\n\n"
            f"> {DESCRIPTION}\n\n"
            f'POST {settings.resource_url} with JSON {{"company": "stripe.com", '
            '"request_id": "..."}. company is a job board URL, "ats:slug" (ats one of '
            f'{", ".join(ATS)}), a company domain or a company name. Optional filters: '
            '"keywords" (title contains any), "locations", "remote_only", "posted_since" '
            '(YYYY-MM-DD), "descriptions": true for full text, "max_jobs" (1-500, default 100; '
            "newest first).\n"
            f"Price: ${settings.price_usd} per delivered company lookup, whatever the number of "
            "jobs. The first response is HTTP 402.\n"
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
            + "HTTP 200 = the company's board was found and read, including when no job matches "
            "the filters (jobs_matched: 0). 404 {error: no_job_board_found}, 502 "
            "{error: upstream_failed} and 422 (invalid request) are not charged.\n"
            f"Data: {SOURCE}\n"
            f"Lost the response? Send the same request and request_id again within "
            f"{settings.recovery_s // 60} minutes from the same wallet: no second charge.\n"
        )

    return service.Task(
        result_noun="company lookup",
        credits_ref="company-jobs",
        path="/v1/company",
        request_model=JobsRequest,
        service_name="Inferrail Company Jobs",
        listing_name="Company job openings",
        description=DESCRIPTION,
        mpp_description=MPP_DESCRIPTION,
        tags=["jobs", "job postings", "hiring signals", "greenhouse", "lever", "ashby"],
        input_example={"company": "stripe.com", "keywords": ["engineer"]},
        output_example=example,
        output_schema=OUTPUT_SCHEMA,
        idem=idem,
        deliver=deliver,
        ledger_fields=lambda row: (None, None, len(json.dumps(row["jobs"]).encode()),
                                   row["jobs_returned"], row["results_sha256"]),  # fmt: skip
        guide=guide,
    )
