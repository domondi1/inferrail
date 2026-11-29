"""Inferrail Robust Read: one paid call that tries the least expensive legitimate method able to
return a source's content, and says which one it used.

Web Read (`/read/v1/page`, $0.002) reads a page with one plain HTTP fetch and refuses what that
fetch can't read. Robust Read is a separate product on its own route that escalates in order:

1. **Official interface** for sources whose public pages refuse cloud clients but publish an API
   meant for programs: npm packages (registry.npmjs.org) and Stack Exchange questions
   (api.stackexchange.com). The API host is fixed in code; the buyer's URL only supplies a
   validated package name or question id, so no buyer input ever chooses where we connect.
2. **The Web Read reader**: the same policy-respecting fetch (robots.txt, public addresses only,
   size and time limits) and extraction.
3. **Embedded article text**: when the HTML has no readable text without JavaScript, the page's
   own schema.org JSON-LD `articleBody` (or `text`), when it is substantial.
4. **A renderer** for pages that need a browser or are too large for the reader, when one is
   configured (`renderer`, off by
   default; it must enforce the same policy checks itself).

Robots.txt refusals, private addresses and unsupported URLs are never escalated: policy refusals
stay refusals. A delivery is charged only when content is returned; every refusal is free.
Every result says how it was obtained (`method`), whether it is the whole source (`complete`)
and, for licensed sources, the licence and attribution to keep (`source`).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote, urlsplit

import httpx
from pydantic import BaseModel, Field, WithJsonSchema, field_validator

DESCRIPTION = (
    "Robust page read: returns a source's content as Markdown using the cheapest legitimate "
    "method that works, from a plain fetch to an official API (npm, Stack Overflow) or embedded "
    "article data, and says which method was used and whether the result is complete. Use it "
    "when a plain page read is refused or comes back empty. Charged only when content is "
    "delivered; robots.txt refusals and failures are free."
)
MPP_DESCRIPTION = "Robust page read: cheapest working method, method and completeness reported"

# Policy refusals are never escalated to another method.
POLICY_REFUSALS = frozenset({"disallowed_by_robots_txt", "non_public_address", "unsupported_url",
                             "dns_failed", "invalid_request"})  # fmt: skip
# Refusals a browser renderer may fix. `too_large` is included: the renderer returns bounded text
# with `complete: false`, which beats refusing a page whose HTML exceeds the reader's byte cap.
RENDERABLE = frozenset({"no_readable_content", "bot_check", "upstream_status", "too_large"})
MCP_TOOL = "robust_read"
MCP_DESCRIPTION = (
    "Read a web page a plain read can't get (a bot check, a page with no text without JavaScript, "
    "an npm or Stack Overflow URL) as markdown, by the cheapest legitimate method that works: an "
    "official API, the page's embedded article data, a plain fetch or a browser render, reported "
    "in `method`, with `complete` and the licence to keep. Paid per delivered result over x402; "
    "robots.txt refusals and sources no method can read cost nothing."
)
# RenderBudget's answers when it skips the renderer (nothing was spent).
RENDER_SKIPPED = frozenset({"render_budget_used", "render_paused_low_yield"})
API_TIMEOUT_S = 10.0
API_MAX_BYTES = 2_000_000
EMBEDDED_MIN_WORDS = 80
STACKEXCHANGE_DAILY_UNKEYED = 280  # the API allows 300 a day per IP without a key; keep headroom

NPM_NAME = re.compile(r"^(@[a-z0-9][a-z0-9._~-]{0,213}/)?[a-z0-9][a-z0-9._~-]{0,213}$")
SE_SITES = {"stackoverflow.com": "stackoverflow", "superuser.com": "superuser",
            "serverfault.com": "serverfault", "askubuntu.com": "askubuntu",
            "mathoverflow.net": "mathoverflow.net"}  # fmt: skip
SE_SUBDOMAIN = re.compile(r"^([a-z0-9-]{2,40})\.stackexchange\.com$")


class RobustRequest(BaseModel):
    url: str = Field(..., min_length=8, max_length=2048,
                     description="A public http(s) URL to read")  # fmt: skip
    request_id: Annotated[str | None, WithJsonSchema({"type": "string", "maxLength": 128})] = Field(
        None, max_length=128,
        description="Your id, echoed back. Retrying with the same url and request_id within the "
        "recovery window returns the paid result without a second charge.")  # fmt: skip

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        v = v.strip()
        if any(c in v for c in " \r\n\t") or not v.lower().startswith(("http://", "https://")):
            raise ValueError("give a public http(s) URL")
        return v


OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "url": {"type": "string"},
        "final_url": {"type": "string"},
        "title": {"type": "string"},
        "content_markdown": {"type": "string"},
        "word_count": {"type": "integer"},
        "content_sha256": {"type": "string"},
        "fetched_at": {"type": "string"},
        "method": {"type": "string", "enum": ["official_api", "http", "embedded_jsonld",
                                              "render"]},
        "complete": {"type": "boolean"},
        "source": {"type": ["object", "null"], "properties": {
            "api": {"type": "string"}, "license": {"type": ["string", "null"]},
            "attribution": {"type": ["string", "null"]}}},
        "receipt": {"type": "object"},
    },
    "required": ["url", "final_url", "content_markdown", "word_count", "content_sha256",
                 "method", "complete"],
}  # fmt: skip


def _row(url: str, final_url: str, title: str, content: str, method: str, complete: bool,
         source: dict[str, Any] | None, nbytes: int) -> dict[str, Any]:  # fmt: skip
    return {
        "url": url, "final_url": final_url, "title": title, "content_markdown": content,
        "word_count": len(content.split()),
        "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
        "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "method": method, "complete": complete, "source": source, "bytes": nbytes,
    }  # fmt: skip


# -- official interfaces -------------------------------------------------------------------------


def npm_package(url: str) -> str | None:
    """The package name of an npmjs.com package page, else None."""
    parts = urlsplit(url)
    if (parts.hostname or "").lower().removeprefix("www.") != "npmjs.com":
        return None
    m = re.match(r"^/package/((?:@[^/]+/)?[^/]+)", parts.path)
    name = m.group(1).lower() if m else ""
    return name if NPM_NAME.match(name) else None


def se_question(url: str) -> tuple[str, int] | None:
    """(site parameter, question id) of a Stack Exchange question URL, else None."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().removeprefix("www.")
    site = SE_SITES.get(host)
    if site is None and (m := SE_SUBDOMAIN.match(host)):
        site = m.group(1)
    q = re.match(r"^/(?:questions|q)/(\d{1,12})(?:/|$)", parts.path)
    return (site, int(q.group(1))) if site and q else None


class Adapters:
    """Official-interface reads. Hosts are constants; requests are paced and size-capped."""

    def __init__(self, user_agent: str, transport: httpx.AsyncBaseTransport | None = None,
                 stackexchange_key: str | None = None,
                 html_to_markdown: Any = None) -> None:  # fmt: skip
        self._client = httpx.AsyncClient(
            transport=transport, timeout=API_TIMEOUT_S, follow_redirects=False,
            headers={"User-Agent": user_agent, "Accept": "application/json"},
        )  # fmt: skip
        self._se_key = stackexchange_key
        self._se_day: tuple[str, int] = ("", 0)
        self._lock = asyncio.Lock()
        self._html_to_markdown = html_to_markdown

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _json(self, url: str) -> Any:
        r = await self._client.get(url)
        if r.status_code != 200 or len(r.content) > API_MAX_BYTES:
            raise LookupError(f"http_{r.status_code}")
        return r.json()

    async def npm(self, url: str, name: str) -> dict[str, Any]:
        doc = await self._json(f"https://registry.npmjs.org/{quote(name, safe='@')}/latest")
        if not isinstance(doc, dict) or doc.get("name") != name:
            raise LookupError("unexpected_response")
        repo = doc.get("repository")
        repo = repo.get("url") if isinstance(repo, dict) else repo
        deps = sorted((doc.get("dependencies") or {}).items())
        lines = [f"# {name} {doc.get('version', '')}".strip(), "",
                 str(doc.get("description") or "").strip(), "",
                 f"- Latest version: {doc.get('version')}",
                 f"- License: {doc.get('license') or 'not declared'}",
                 f"- Homepage: {doc.get('homepage') or 'not declared'}",
                 f"- Repository: {repo or 'not declared'}",
                 f"- Keywords: {', '.join(doc.get('keywords') or []) or 'none'}",
                 f"- Dependencies ({len(deps)}): "
                 + (", ".join(f"{k} {v}" for k, v in deps) or "none")]  # fmt: skip
        content = "\n".join(lines).strip()
        return _row(url, f"https://www.npmjs.com/package/{name}", f"{name} - npm", content,
                    "official_api", False,
                    {"api": "registry.npmjs.org", "license": None,
                     "attribution": "Package metadata from the npm public registry; the README "
                                    "is not included"}, len(content))  # fmt: skip

    async def stackexchange(self, url: str, site: str, qid: int) -> dict[str, Any]:
        async with self._lock:  # pace unkeyed use so one IP never exceeds the daily allowance
            day = time.strftime("%Y-%m-%d", time.gmtime())
            used = self._se_day[1] if self._se_day[0] == day else 0
            if self._se_key is None and used + 2 > STACKEXCHANGE_DAILY_UNKEYED:
                raise LookupError("daily_allowance_used")
            self._se_day = (day, used + 2)
        key = f"&key={quote(self._se_key)}" if self._se_key else ""
        base = "https://api.stackexchange.com/2.3/questions"
        q = await self._json(f"{base}/{qid}?site={quote(site)}&filter=withbody{key}")
        items = q.get("items") if isinstance(q, dict) else None
        if not items:
            raise LookupError("not_found")
        question = items[0]
        a = await self._json(f"{base}/{qid}/answers?site={quote(site)}&filter=withbody"
                             f"&sort=votes&order=desc&pagesize=5{key}")  # fmt: skip
        answers = a.get("items") or [] if isinstance(a, dict) else []
        md = self._html_to_markdown or (lambda h, u: ("", re.sub(r"<[^>]+>", " ", h)))

        def body(html: str) -> str:
            return md(html, url)[1].strip()

        title = re.sub(r"\s+", " ", str(question.get("title") or "")).strip()
        parts = [f"# {title}", "", body(str(question.get("body") or ""))]
        for ans in answers:
            mark = "Accepted answer" if ans.get("is_accepted") else "Answer"
            parts += ["", f"## {mark} (score {ans.get('score', 0)})", "",
                      body(str(ans.get("body") or ""))]  # fmt: skip
        content = "\n".join(parts).strip()
        link = str(question.get("link") or url)
        complete = len(answers) >= int(question.get("answer_count") or 0)
        return _row(url, link, title, content, "official_api", complete,
                    {"api": "api.stackexchange.com", "license": "CC BY-SA 4.0",
                     "attribution": f"From {link} (Stack Exchange); keep this link and the "
                                    "authors' attribution when reusing"}, len(content))  # fmt: skip


# -- the task ------------------------------------------------------------------------------------


def embedded_article(html: str, meta: Any) -> tuple[str, str] | None:
    """(headline, text) from the page's own schema.org JSON-LD article body, when substantial."""
    blocks = re.findall(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
                        html, flags=re.S | re.I)  # fmt: skip
    for obj in meta._jsonld_objects(blocks):
        text = obj.get("articleBody") or obj.get("text")
        if isinstance(text, str) and len(text.split()) >= EMBEDDED_MIN_WORDS:
            return str(obj.get("headline") or obj.get("name") or ""), text.strip()
    return None


async def _policy_allows(service: Any, reader: Any, url: str) -> bool:
    """The reader's own policy for a URL a renderer ended up on: robots.txt for our user agent and
    a public address. Fails closed: any error means not allowed."""
    try:
        await service.fetch._check_host(url)
        allowed = getattr(reader, "_allowed", None)
        return bool(await allowed(url)) if allowed is not None else True
    except Exception:  # noqa: BLE001 - unknown means no
        return False


async def robust_read(
    service: Any, reader: Any, adapters: Adapters, url: str, event: Callable[[str, str], None],
    renderer: Callable[[str], Awaitable[tuple[int, dict[str, Any]]]] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Deliver `url` with the first method that works: (200, row), or the reader's refusal."""
    try:
        if name := npm_package(url):
            return 200, await adapters.npm(url, name)
        if q := se_question(url):
            return 200, await adapters.stackexchange(url, *q)
    except (LookupError, httpx.HTTPError, ValueError):
        event("robust", "official_api_failed")  # falls through to the reader
    status, row = await service.read_page(reader, url, event)
    if status == 200:
        return 200, {**row, "method": "http", "complete": True, "source": None}
    code = row.get("error")
    if code in POLICY_REFUSALS:
        return status, row
    if code == "no_readable_content":
        try:
            got = await reader.fetch(url.strip())
            html = got.body.decode(got.encoding, "replace")
        except Exception:  # noqa: BLE001 - the original refusal stands
            html = ""
        found = embedded_article(html, service.meta) if html else None
        if found:
            title, text = found
            return 200, _row(url, got.final_url, title, text, "embedded_jsonld", False,
                             None, len(got.body))  # fmt: skip
    if renderer is not None and code in RENDERABLE:
        r_status, r_row = await renderer(url)
        if r_status == 503 and r_row.get("error") in RENDER_SKIPPED:
            event("robust", r_row["error"])  # skipped: the reader's own refusal stands, free
            return status, row
        event("robust", "render_attempt")
        if r_status != 200:
            event("robust", "render_failed")
        if r_status == 200:
            final = str(r_row.get("final_url") or url)
            if final != url and not await _policy_allows(service, reader, final):
                # A browser follows redirects on its own: re-apply the reader's policy to where
                # it ended up, so a redirect can never deliver a disallowed or private page.
                event("refused", "disallowed_by_robots_txt")
                return 422, {"error": "disallowed_by_robots_txt", "charged": False,
                             "detail": "the page redirected to a URL robots.txt disallows or "
                                       "that isn't a public address"}  # fmt: skip
            if hasattr(renderer, "record_delivery"):
                renderer.record_delivery()
            return 200, {**r_row, "method": "render", "source": None,
                         "complete": bool(r_row.get("complete", True))}  # fmt: skip
    return status, row


class RenderBudget:
    """At most `daily_max` renderer calls per UTC day, whatever their outcome, and none once the
    day's renders stop paying for themselves.

    A refused render is free to the buyer but costs us the renderer's compute, so the number of
    renders, not revenue, bounds what Robust Read can spend in a day. Past the cap the hook is
    skipped and the reader's own refusal stands (free); delivered reads keep working.

    Margin guard: after `min_sample` renders in a day, rendering pauses for the rest of that day
    if fewer than `min_yield` of them were delivered (sold). With min_yield = 2 x cost / price,
    a day of mostly walled pages can't turn rendering into a loss, whatever the supplier's free
    allowance.

    With `state_path`, the day's counts survive a restart or redeploy (written before each render
    runs, atomically), so restarting can't reset the cap or the yield measurement. A state file
    that exists but can't be read fails closed: no renders until the next UTC day."""

    def __init__(self, renderer: Callable[[str], Awaitable[tuple[int, dict[str, Any]]]],
                 daily_max: int, *, min_sample: int = 20, min_yield: float = 0.0,
                 state_path: str | Path | None = None) -> None:  # fmt: skip
        self._renderer, self.daily_max = renderer, max(0, daily_max)
        self.min_sample, self.min_yield = max(1, min_sample), max(0.0, min(1.0, min_yield))
        self._day, self.used, self.delivered = "", 0, 0
        self._state = Path(state_path) if state_path else None
        self._lock = asyncio.Lock()
        self._load()

    def _load(self) -> None:
        if self._state is None or not self._state.exists():
            return
        today = time.strftime("%Y-%m-%d", time.gmtime())
        try:
            d = json.loads(self._state.read_text())
            day, used, delivered = str(d["day"]), int(d["used"]), int(d["delivered"])
            self._day, self.used, self.delivered = day, used, delivered
        except (OSError, ValueError, KeyError, TypeError):
            # Unknown spend today: stop rendering until tomorrow rather than risk the cap.
            self._day, self.used, self.delivered = today, self.daily_max, 0

    def _save(self) -> None:
        if self._state is None:
            return
        tmp = self._state.with_suffix(self._state.suffix + ".tmp")
        self._state.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps({"day": self._day, "used": self.used,
                                   "delivered": self.delivered}))  # fmt: skip
        os.replace(tmp, self._state)

    def _roll(self) -> None:
        day = time.strftime("%Y-%m-%d", time.gmtime())
        if day != self._day:
            self._day, self.used, self.delivered = day, 0, 0

    @property
    def paused(self) -> bool:
        """True when today's delivered share is under the floor after enough renders."""
        return self.used >= self.min_sample and self.delivered < self.min_yield * self.used

    def record_delivery(self) -> None:
        """A render that was delivered (sold), after every policy check."""
        self._roll()
        self.delivered += 1
        try:
            self._save()
        except OSError:
            pass  # an unrecorded sale only makes the guard more cautious

    async def __call__(self, url: str) -> tuple[int, dict[str, Any]]:
        async with self._lock:
            self._roll()
            if self.used >= self.daily_max:
                return 503, {"error": "render_budget_used", "charged": False}
            if self.paused:
                return 503, {"error": "render_paused_low_yield", "charged": False}
            self.used += 1
            try:
                self._save()  # counted before the render runs, so a crash mid-render counts
            except OSError:
                self.used -= 1  # can't record the spend: don't spend (the free refusal stands)
                return 503, {"error": "render_budget_used", "charged": False}
        return await self._renderer(url)


def robust_task(service: Any, secret: bytes, reader: Any = None, adapters: Adapters | None = None,
                renderer: Any = None, stackexchange_key: str | None = None) -> Any:  # fmt: skip
    """The Robust Read task for `service.create_app` (`service` is the loaded Web Read module)."""
    if len(secret) < 16:
        raise ValueError("robust_read_retry_secret_too_short")
    holder: dict[str, Any] = {"reader": reader, "adapters": adapters}

    def parts() -> tuple[Any, Adapters]:
        if holder["reader"] is None:
            holder["reader"] = service.fetch.Fetcher(service.Settings.user_agent, pdf=True)
        if holder["adapters"] is None:
            holder["adapters"] = Adapters(service.Settings.user_agent,
                                          stackexchange_key=stackexchange_key,
                                          html_to_markdown=service.extract.html_to_markdown,
                                          )  # fmt: skip
        return holder["reader"], holder["adapters"]

    def idem(body: RobustRequest) -> str:
        message = json.dumps([body.url, body.request_id or ""]).encode()
        return hmac.new(secret, message, hashlib.sha256).hexdigest()

    async def deliver(body: RobustRequest, event: Callable[[str, str], None]
                      ) -> tuple[int, dict[str, Any]]:  # fmt: skip
        r, a = parts()
        status, row = await robust_read(service, r, a, body.url, event, renderer)
        if status == 200:
            event("robust", f"delivered_{row['method']}")
        return status, row

    def example(price_usd: str) -> dict[str, Any]:
        content = "# How do I ...?\n\nQuestion text\n\n## Accepted answer (score 42)\n\nAnswer text"
        row = _row("https://stackoverflow.com/questions/1", "https://stackoverflow.com/q/1",
                   "How do I ...?", content, "official_api", True,
                   {"api": "api.stackexchange.com", "license": "CC BY-SA 4.0",
                    "attribution": "From https://stackoverflow.com/q/1 (Stack Exchange)"},
                   len(content))  # fmt: skip
        row["fetched_at"] = "2026-11-29T00:00:00Z"
        row.pop("bytes")
        return {**row, "receipt": {"payment_ref": "0xpayer:0xnonce", "price_usd": price_usd}}

    def guide(settings: Any) -> str:
        pay = []
        if settings.x402:
            pay.append(f"x402 v2 exact, ${settings.price_usd} USDC on {settings.network} to "
                       f"{settings.x402_recipient}: sign the 402 and repeat with "
                       "PAYMENT-SIGNATURE.")
        if settings.mpp:
            pay.append(f"MPP on Tempo (chain {settings.mpp.chain_id}): repeat the request with "
                       "Authorization: Payment <credential>.")
        return (
            "# Inferrail Robust Read\n\n"
            f"> {DESCRIPTION}\n\n"
            f'POST {settings.resource_url} with JSON '
            '{"url": "https://...", "request_id": "..."}.\n'
            f"Price: ${settings.price_usd} per delivered result. The first response is HTTP 402.\n"
            + "".join(f"Pay with {p}\n" for p in pay)
            + "HTTP 200 = content_markdown plus `method` (official_api | http | embedded_jsonld | "
            "render), `complete` (false when only part of the source is returned, e.g. package "
            "metadata without the README) and `source` (API, licence, attribution to keep).\n"
            "Not charged: robots.txt refusals, private or unsupported URLs, and any source no "
            "method can read (422/502/504 with `error`).\n"
            "When to use which: Web Read ($0.002) for ordinary pages; Robust Read when Web Read "
            "returns upstream_status, no_readable_content or bot_check, or for npm and Stack "
            "Overflow URLs.\n"
            f"Lost the response? Repeat the same request and request_id within "
            f"{settings.recovery_s // 60} minutes from the same wallet: no second charge.\n"
            + (
                f"Also an MCP tool: {settings.resource_url.rsplit('/v1/', 1)[0]}/mcp/ (MCP "
                f"streamable HTTP) has the tool {MCP_TOOL}(url, request_id?). Call it unpaid to "
                "get the x402 PaymentRequired; pay by repeating the call with "
                '_meta["x402/payment"]. Settled only after content is delivered.\n'
                if getattr(settings, "mcp", False)
                else ""
            )
        )

    return service.Task(
        result_noun="robust read",
        credits_ref="robust-read",
        path="/v1/read",
        request_model=RobustRequest,
        service_name="Inferrail Robust Read",
        listing_name="Robust web page to Markdown",
        mcp_tool=MCP_TOOL,
        mcp_title="Inferrail Robust Read",
        mcp_server_name="inferrail-robust-read",
        mcp_description=MCP_DESCRIPTION,
        description=DESCRIPTION,
        mpp_description=MPP_DESCRIPTION,
        tags=["web scraping", "web page to markdown", "markdown", "npm", "stack overflow"],
        input_example={"url": "https://stackoverflow.com/questions/231767"},
        output_example=example,
        output_schema=OUTPUT_SCHEMA,
        idem=idem,
        deliver=deliver,
        ledger_fields=lambda row: (row["url"], row["final_url"], row.get("bytes"),
                                   row["word_count"], row["content_sha256"]),  # fmt: skip
        guide=guide,
    )
