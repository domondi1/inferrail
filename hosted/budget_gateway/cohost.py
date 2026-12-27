"""Run Inferrail Hosted inside the existing trial gateway's process (one Render service).

    /          -> hosted/cost_gateway (the /try/ trial API, unchanged)
    /hosted/*  -> hosted/budget_gateway (Inferrail Hosted)
    /read/*    -> hosted/web_read (Inferrail Web Read), only when READ_PAY_TO is set
    /search/*  -> hosted/web_read/search.py (Inferrail Web Search, a Web Read task), only when
                  WEB_SEARCH_PAY_TO and its supplier approvals are set
    /ops/*     -> hosted/web_read/godmode.py (the operator's private commercial view), only when
                  READ_COMMERCE_EVENTS=1 and GODMODE_PASSKEYS=1 (or the older
                  GODMODE_LOGIN_SECRET) are set; never listed
    /openapi.json -> Hosted's operations, for agent catalogs (see origin_openapi)

Why one process: it reuses an already-paid instance. Both apps are small (measured in this
module's tests and the PR). Isolation holds in one process because:
- **separate code:** each app is loaded from its own directory under its own module name, and
  the trial app never imports payment code;
- **separate state:**
  - trial data stays in `COST_GATEWAY_DATA_DIR` (ephemeral by design: trials expire);
  - Hosted's money-critical state stays in `BG_DATA_DIR`, which must be the persistent disk;
- **separate credentials:** trial bearer tokens are unknown to Hosted, and Hosted workspace keys
  are unknown to the trial;
- **separate lifecycles:** both apps' startup/shutdown (the trial purge loop, Hosted's chain
  reconciliation) run under one combined lifespan.

The single-instance guarantee is unchanged: Hosted's `flock` on `BG_DATA_DIR` refuses a second
process. Run with one worker:

    python hosted/budget_gateway/cohost.py
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import hmac
import importlib.util
import json
import logging
import os
import secrets
import sys
import time
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from starlette.routing import Mount, Route

HOSTED_DIR = Path(__file__).resolve().parent
TRIAL_DIR = HOSTED_DIR.parent / "cost_gateway"
PREFIX = "/hosted"
READ_PREFIX = "/read"
SEARCH_PREFIX = "/search"
FIND_PREFIX = "/find"
PKG_PREFIX = "/pkg"
DOMAIN_PREFIX = "/domain"
JOBS_PREFIX = "/jobs"
JOBSEARCH_PREFIX = "/job-search"
TECH_PREFIX = "/tech"
CONTACTS_PREFIX = "/contacts"
ROBUST_PREFIX = "/robust"
INTEL_PREFIX = "/intel"
OPS_PREFIX = "/ops"
SITE = "https://tryinferrail.com"
REPO = "https://github.com/domondi1/inferrail"
MEMORY_LOG_S = 900  # one `memory` log line every 15 minutes
log = logging.getLogger("inferrail.cohost")


def process_memory() -> dict[str, int | None]:
    """This process's resident memory now and at its peak, in MB (Linux; None elsewhere)."""
    rss: int | None = None
    try:
        with open("/proc/self/statm") as f:
            rss = int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") // 2**20
    except (OSError, ValueError, IndexError):
        pass
    try:
        import resource

        peak: int | None = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024  # KiB
    except (ImportError, OSError):
        peak = None
    # The two readings come from different counters (statm pages vs ru_maxrss KiB) and round
    # separately, so "now" can read 1 MB above "peak". The peak is never below the current value.
    if rss is not None and peak is not None:
        peak = max(peak, rss)
    return {"rss_mb": rss, "peak_rss_mb": peak}


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


TRIAL_FLAT_MODULES = ("trial", "keys", "tenant_store", "auth", "demo_provider")


def load_modules() -> tuple[ModuleType, ModuleType]:
    """(trial service module, hosted service module), each under a unique name. The trial's
    flat helper modules are loaded explicitly from its own directory, so a same-named module
    from another hosted service (e.g. ap_exceptions' `auth`) can never be picked up."""
    for name in TRIAL_FLAT_MODULES:
        _load(name, TRIAL_DIR / f"{name}.py")
    trial = _load("cost_gateway_service", TRIAL_DIR / "service.py")
    hosted = _load("budget_gateway_service", HOSTED_DIR / "service.py")
    return trial, hosted


class _FirecrawlScrape:
    """Firecrawl's scrape endpoints (POST /v1/scrape and /v2/scrape, at the origin and under
    /read), for code already written against a Firecrawl client: point its api_url at this
    origin and use an Inferrail workspace key as the API key. Each call is a Web Read paid from
    the key's credits, in Firecrawl's response shape; nothing else changes. Firecrawl's other
    options (onlyMainContent, timeout, ...) are accepted and ignored; any format but markdown
    is refused before anything is read or charged. No key: the credits route's own 401.

    It re-enters the app at Web Read's credits route with {"url", "formats": ["markdown"]}, so
    authentication, the credit hold, delivery, retry recovery and refunds are that route's own.
    Errors keep their fields and add Firecrawl's `success: false` and a readable `error`."""

    TARGET = f"{READ_PREFIX}/credits/v1/page"
    MAX_BODY = 64 * 1024  # a scrape request is a URL and options; nothing upstream caps it

    def __init__(self, app: Any) -> None:
        self.app = app

    @staticmethod
    async def _reply(send: Any, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode()
        await send({"type": "http.response.start", "status": status, "headers": [
            (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("method") != "POST":
            await self._reply(send, 405, {"success": False, "error": "use POST"})
            return
        buf = bytearray()
        while True:
            message = await receive()
            buf += message.get("body", b"")
            if len(buf) > self.MAX_BODY:
                await self._reply(send, 413, {"success": False, "charged": False,
                                              "error": "request body over 64 KiB"})  # fmt: skip
                return
            if not message.get("more_body"):
                break
        raw = bytes(buf)
        try:
            asked = json.loads(raw or b"{}")
            url = asked["url"]
            if not isinstance(url, str):
                raise TypeError("url")
        except (ValueError, KeyError, TypeError):
            await self._reply(send, 400, {"success": False, "error": "send JSON with a url",
                                          "charged": False})  # fmt: skip
            return
        formats = asked.get("formats")
        if formats is not None and (not isinstance(formats, list)
                                    or any(f != "markdown" for f in formats)):  # fmt: skip
            await self._reply(send, 400, {
                "success": False, "charged": False,
                "error": 'only formats ["markdown"] is supported: the page as Markdown with its '
                         "metadata"})  # fmt: skip
            return
        forward: dict[str, Any] = {"url": url, "formats": ["markdown"]}
        rid = asked.get("request_id")
        if isinstance(rid, str) and 0 < len(rid) <= 128:
            forward["request_id"] = rid  # the caller's own retry identity
        elif asked.get("maxAge") == 0:
            # Firecrawl's "no cached copy": a new identity, so this is a fresh read, charged once,
            # not the stored result of an earlier scrape of the same URL by the same key.
            forward["request_id"] = "fresh-" + secrets.token_hex(12)
        body = json.dumps(forward).encode()
        headers = [(k, v) for k, v in scope.get("headers", [])
                   if k not in (b"content-length", b"content-type")]  # fmt: skip
        headers += [(b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode())]  # fmt: skip
        inner = {**scope, "path": self.TARGET, "raw_path": self.TARGET.encode(),
                 "query_string": b"", "headers": headers}  # fmt: skip
        sent = False

        async def once() -> dict[str, Any]:
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        start: dict[str, Any] = {}
        chunks: list[bytes] = []

        async def keep(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                start.update(message)
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        try:
            await self.app(inner, once, keep)
        except Exception:
            log.exception("Firecrawl scrape failed inside Web Read")
            await self._reply(send, 500, {"success": False, "error": "internal error"})
            return
        status, out = start.get("status", 500), b"".join(chunks)
        if status == 200:
            extra = [(k, v) for k, v in start.get("headers", [])
                     if k.lower() not in (b"content-length", b"content-type")]  # fmt: skip
            await send({"type": "http.response.start", "status": 200, "headers": [
                *extra, (b"content-type", b"application/json"),
                (b"content-length", str(len(out)).encode())]})  # fmt: skip
            await send({"type": "http.response.body", "body": out})
            return
        try:
            row = json.loads(out)
            row = row if isinstance(row, dict) else {"detail": row}
        except ValueError:
            row = {}
        said = row.get("detail") or row.get("error") or "the page was not delivered"
        if isinstance(said, list):  # a validation error: its messages, not a Python repr
            said = "; ".join(str(d.get("msg", d)) if isinstance(d, dict) else str(d) for d in said)
        if status == 409:
            said = f"{said} (Firecrawl clients: retry in a few seconds, or send maxAge: 0 for a "
            said += "fresh read)"
        await self._reply(send, status, {**row, "success": False, "error": str(said),
                                         "code": row.get("error")})  # fmt: skip


class _Late:
    """An ASGI app whose target is set once the app it belongs to has been built."""

    target: Any = None

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        await self.target(scope, receive, send)


def create_combined_app(
    trial_data_dir: Path,
    hosted_settings: Any,
    *,
    facilitator: Any | None = None,
    modules: tuple[ModuleType, ModuleType] | None = None,
    web_read: Any = "env",
    web_search: Any = "env",
    finder: Any = "env",
    packages: Any = "env",
    domains: Any = "env",
    godmode: Any = "env",
    jobs: Any = "env",
    job_search: Any = "env",
    tech: Any = "env",
    contacts: Any = "env",
    robust: Any = "env",
    intel: Any = "env",
) -> Starlette:
    trial_mod, hosted_mod = modules or load_modules()
    hosted_app = hosted_mod.create_app(hosted_settings, facilitator=facilitator)
    read_credits = None
    market = market_from_env()
    if web_read == "env":
        read_credits = read_credits_from_env(hosted_app, hosted_settings)
        web_read = web_read_from_env(hosted_settings, credits=read_credits, market=market)
    read_batch = web_read_batch_from_env(
        hosted_settings, claim_payment=hosted_app.state.ledger.claim_payment
    ) if web_read is not None else None  # fmt: skip
    if web_search == "env":
        web_search = web_search_from_env(hosted_settings, credits=read_credits)
    if finder == "env":
        finder = finder_from_env(hosted_settings)
    if packages == "env":
        packages = package_check_from_env(hosted_settings, credits=read_credits, market=market)
    if domains == "env":
        domains = domain_check_from_env(hosted_settings, credits=read_credits, market=market)
    if jobs == "env":
        jobs = company_jobs_from_env(hosted_settings, credits=read_credits, market=market)
    if job_search == "env":
        job_search = jobs_search_from_env(hosted_settings, credits=read_credits, market=market)
    if tech == "env":
        tech = tech_stack_from_env(hosted_settings, credits=read_credits, market=market)
    if contacts == "env":
        contacts = contact_finder_from_env(hosted_settings, credits=read_credits, market=market)
    if robust == "env":
        robust = robust_read_from_env(hosted_settings, credits=read_credits)
    if intel == "env":
        intel = intel_from_env(hosted_settings, credits=read_credits)
    if godmode == "env":
        godmode = godmode_from_env(web_read)
    trial_app = trial_mod.create_app(trial_data_dir)
    started = time.monotonic()

    def memory() -> dict[str, Any]:
        catalog = getattr(finder[0].state, "finder_catalog", None) if finder else None
        entries = len(catalog.entries) if catalog is not None else None
        return {**process_memory(), "finder_catalog_entries": entries}

    async def log_memory() -> None:
        """A `memory` line at startup and every MEMORY_LOG_S, so memory growth shows up in the
        host's logs long before it reaches the instance limit."""
        while True:
            try:
                trial_mod._log_event(logging.INFO, "memory", **memory())
            except Exception:  # noqa: BLE001 - observability never takes the service down
                pass
            await asyncio.sleep(MEMORY_LOG_S)

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        memory_task = asyncio.get_running_loop().create_task(log_memory())
        try:
            async with contextlib.AsyncExitStack() as stack:
                await stack.enter_async_context(trial_app.router.lifespan_context(trial_app))
                await stack.enter_async_context(hosted_app.router.lifespan_context(hosted_app))
                # paid MCP tools: READ_MCP=1, ROBUST_MCP=1, INTEL_MCP=1
                for mounted in (web_read, robust, intel):
                    mcp_server = getattr(mounted[0].state, "mcp", None) if mounted else None
                    if mcp_server is not None:
                        await stack.enter_async_context(mcp_server.session_manager.run())
                yield
        finally:
            memory_task.cancel()
            hosted_app.state.release_instance_lock()

    async def operator_memory(request: Request) -> JSONResponse:
        """Operator only (BG_OPERATOR_TOKEN): process memory, for checking headroom."""
        expected = hosted_settings.operator_token
        if not expected:
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(token.encode(), expected.encode()):
            return JSONResponse({"detail": "operator token required"}, status_code=401)
        return JSONResponse({**memory(), "uptime_s": int(time.monotonic() - started)})

    async def openapi(_: Request) -> JSONResponse:
        return JSONResponse(origin_openapi(app))

    async def openapi_market(_: Request) -> JSONResponse:
        if not app.state.market:
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        return JSONResponse(market_openapi(app))

    async def home(_: Request) -> HTMLResponse:
        return HTMLResponse(origin_home(app))

    async def api_catalog(_: Request) -> JSONResponse:
        return JSONResponse(origin_api_catalog(app), media_type="application/linkset+json")

    async def llms(_: Request) -> PlainTextResponse:
        return PlainTextResponse(origin_llms(app))

    async def x402_manifest(_: Request) -> JSONResponse:
        headers = {"access-control-allow-origin": "*", "cache-control": "public, max-age=3600"}
        return JSONResponse(origin_x402_manifest(app), headers=headers)

    async def robots(_: Request) -> PlainTextResponse:
        return PlainTextResponse(origin_robots(app))

    async def favicon(_: Request) -> RedirectResponse:
        return RedirectResponse(SITE + "/favicon.ico", status_code=301)

    routes = [
        Route("/openapi.json", openapi),
        Route("/market/openapi.json", openapi_market),
        Route("/", home),
        Route("/llms.txt", llms),
        Route("/.well-known/api-catalog", api_catalog),
        Route("/.well-known/x402", x402_manifest),
        Route("/.well-known/x402.json", x402_manifest),
        Route("/robots.txt", robots),
        Route("/favicon.ico", favicon),
        Route("/v1/operator/memory", operator_memory),
        Mount(PREFIX, app=hosted_app),
    ]
    if read_batch is not None:  # an exact path ahead of Web Read's mount, which it doesn't touch
        routes.append(Route(f"{READ_PREFIX}/v1/pages", endpoint=read_batch[0], methods=["POST"]))
    if web_read is not None:
        read_app = web_read[0]
        if robust is not None:  # point the refusals Robust Read can help with at it
            read_app = _RobustHint(read_app, robust[1],
                                   hosted_settings.public_base_url.removesuffix(PREFIX))
        if read_credits is not None:  # Firecrawl clients pay with a key: credits only
            scrape = _Late()
            for path in ("/v1/scrape", "/v2/scrape", f"{READ_PREFIX}/v1/scrape",
                         f"{READ_PREFIX}/v2/scrape"):  # fmt: skip
                routes.append(Route(path, endpoint=scrape, methods=["POST", "GET"]))
        routes.append(Mount(READ_PREFIX, app=read_app))
    if web_search is not None:
        routes.append(Mount(SEARCH_PREFIX, app=web_search[0]))
    if finder is not None:
        routes.append(Mount(FIND_PREFIX, app=finder[0]))
    if packages is not None:
        routes.append(Mount(PKG_PREFIX, app=packages[0]))
    if domains is not None:
        routes.append(Mount(DOMAIN_PREFIX, app=domains[0]))
    if jobs is not None:
        routes.append(Mount(JOBS_PREFIX, app=jobs[0]))
    if job_search is not None:
        routes.append(Mount(JOBSEARCH_PREFIX, app=job_search[0]))
    if tech is not None:
        routes.append(Mount(TECH_PREFIX, app=tech[0]))
    if contacts is not None:
        routes.append(Mount(CONTACTS_PREFIX, app=contacts[0]))
    if robust is not None:
        routes.append(Mount(ROBUST_PREFIX, app=robust[0]))
    if intel is not None:
        routes.append(Mount(INTEL_PREFIX, app=intel[0]))
    if godmode is not None:
        routes.append(Mount(OPS_PREFIX, app=godmode))
    app = Starlette(routes=[*routes, Mount("/", app=trial_app)], lifespan=lifespan)
    for route in routes:  # the scrape routes re-enter this app, which exists only now
        if isinstance(getattr(route, "app", None), _Late):
            route.app.target = _FirecrawlScrape(app)
    app.state.trial_app, app.state.hosted_app = trial_app, hosted_app
    app.state.hosted_settings = hosted_settings
    app.state.wallet_key_recovery = bool(getattr(hosted_app.state, "wallet_key_recovery", False))
    app.state.web_read_settings = web_read[1] if web_read is not None else None
    app.state.read_credits = web_read is not None and read_credits is not None
    app.state.market = market is not None
    app.state.web_read_batch_settings = read_batch[1] if read_batch is not None else None
    app.state.web_search_settings = web_search[1] if web_search is not None else None
    app.state.web_search_credits = web_search is not None and read_credits is not None
    app.state.finder_settings = finder[1] if finder is not None else None
    app.state.package_settings = packages[1] if packages is not None else None
    app.state.domain_settings = domains[1] if domains is not None else None
    app.state.jobs_settings = jobs[1] if jobs is not None else None
    app.state.job_search_settings = job_search[1] if job_search is not None else None
    app.state.tech_settings = tech[1] if tech is not None else None
    app.state.contacts_settings = contacts[1] if contacts is not None else None
    app.state.robust_settings = robust[1] if robust is not None else None
    app.state.intel_settings = intel[1] if intel is not None else None
    app.state.intel_index = intel is not None
    # Another app sharing this origin adds its paid operations here: callables returning
    # OpenAPI `paths` entries keyed by full origin path.
    app.state.discovery_paths = []
    if web_read is not None:
        app.state.discovery_paths.append(lambda: _web_read_paths(web_read[1]))
    if read_batch is not None:
        app.state.discovery_paths.append(lambda: _web_read_batch_paths(read_batch[1]))
    if web_search is not None:
        app.state.discovery_paths.append(lambda: _web_search_paths(web_search[1]))
    if finder is not None:
        app.state.discovery_paths.append(lambda: _finder_paths(finder[1]))
    if packages is not None:
        app.state.discovery_paths.append(lambda: _package_paths(packages[1]))
    if domains is not None:
        app.state.discovery_paths.append(lambda: _domain_paths(domains[1]))
    if jobs is not None:
        app.state.discovery_paths.append(lambda: _jobs_paths(jobs[1]))
    if job_search is not None:
        app.state.discovery_paths.append(lambda: _job_search_paths(job_search[1]))
    if tech is not None:
        app.state.discovery_paths.append(lambda: _tech_paths(tech[1]))
    if contacts is not None:
        app.state.discovery_paths.append(lambda: _contacts_paths(contacts[1]))
    if robust is not None:
        app.state.discovery_paths.append(lambda: _robust_paths(robust[1]))
    if intel is not None:
        app.state.discovery_paths.append(lambda: _intel_paths(intel[1]))
    return app


class HostedCredits:
    """Web Read's view of Hosted's workspace ledger (credits_rail.Credits): authenticate a key,
    hold and finish a spend. Nothing else of the ledger is reachable from Web Read."""

    def __init__(
        self,
        ledger: Any,
        origin: str,
        *,
        units_per_result: int,
        card: bool,
        trial: int = 0,
        bundle: tuple[str, int] | None = None,
        keyless: bool = False,
        wallet_key: bool = False,
        sales: Any = None,
    ) -> None:
        self._ledger = ledger
        self.sales = sales  # service.WalletSales: keyless bundles another route may sell
        # Where a wallet that bought with no key signs in for a new key, while that is served.
        self.wallet_key_url = f"POST {origin}{PREFIX}/v1/wallet/key" if wallet_key else None
        # Where a wallet that bought with no key gets a new key (keyless bundle sales on).
        self.keyless_recover = (
            f"POST {origin}{PREFIX}/v1/wallet/key" if keyless and bundle else None
        )
        self.units_per_result = units_per_result
        self.bundle = bundle  # (price_usd, credits) of the prepaid bundle, when one is sold
        self.trial_credits = trial  # BG_TRIAL_CREDITS: free credits on a new key (0 = none)
        free = f" (a new key includes {trial} free trial credits)" if trial else ""
        self.top_up = {
            "start": f"{origin}{PREFIX}/v1/start (browser: create a key and pay by card)",
            "create_key": f"POST {origin}{PREFIX}/v1/workspaces{free}",
            "x402": f"POST {origin}{PREFIX}/v1/credits/x402 (USDC on Base, 1,000 credits = $1)",
        }
        if card:
            self.top_up["card"] = f"POST {origin}{PREFIX}/v1/credits/checkout"
        if bundle:
            price, n = bundle
            self.top_up["x402_bundle"] = (
                f"POST {origin}{PREFIX}/v1/credits/x402/bundle (USDC on Base, {n:,} credits "
                f"= ${price} in one payment)"
            )

    def authenticate(self, api_key: str) -> str | None:
        return self._ledger.authenticate(api_key)

    def hold(
        self, workspace_id: str, ref: str, units: int, fresh_after_s: float | None = None
    ) -> tuple[str, int]:
        return self._ledger.hold_spend(workspace_id, ref, units, fresh_after_s)

    def finish(self, ref: str, delivered: bool) -> None:
        self._ledger.finish_spend(ref, delivered)

    def wallet_credits(self, address: str) -> int | None:
        """Credits left in the workspace `address` bought without a key, or None if it has
        none. Only Web Read's paid answer to that same, verified payer asks (entitlement note)."""
        workspace_id = self._ledger.wallet_workspace(address)
        return None if workspace_id is None else self._ledger.balance(workspace_id)

    def wallet_workspace(self, address: str) -> str | None:
        """The workspace `address` bought credits into without a key, for a sign-in by that
        same wallet on Web Read's paid route (siwx_credits.py). Never a keyed workspace."""
        return self._ledger.wallet_workspace(address)

    def workspace_balance(self, workspace_id: str) -> int:
        return int(self._ledger.balance(workspace_id) or 0)

    def use_siwx_nonce(self, nonce: str) -> bool:
        """Mark a sign-in nonce used (persistent, shared by every worker); False on a replay."""
        return bool(self._ledger.use_nonce(nonce))

    def claim_payment(self, ref: str, use: str, valid_before: int, **kw: bool) -> bool:
        """Whether a signed payment may be used this way (WorkspaceLedger.claim_payment)."""
        return bool(self._ledger.claim_payment(ref, use, valid_before, **kw))

    def paid(self, workspace_id: str) -> bool:
        return self._ledger.has_paid_grant(workspace_id)

    def mark(self, workspace_id: str, kind: str) -> None:
        """Count one payload-free per-workspace event (a channel mark) for the operator report."""
        self._ledger.count_event(workspace_id, kind)


def read_credits_from_env(
    hosted_app: Any, hosted_settings: Any, env: dict[str, str] | None = None
) -> Any:
    """Hosted credits for Web Read when READ_CREDITS=1 (default off). A Web Read page costs
    READ_CREDITS_PER_PAGE credits (default 2: Hosted credits are $0.001, a page is $0.002)."""
    e = dict(os.environ if env is None else env)
    if e.get("READ_CREDITS") != "1":
        return None
    ledger = getattr(hosted_app.state, "ledger", None)
    if ledger is None:
        log.error("READ_CREDITS=1 but Hosted has no workspace ledger; credits rail off")
        return None
    origin = hosted_settings.public_base_url.removesuffix(PREFIX)
    per_page = int(e.get("READ_CREDITS_PER_PAGE", "2"))
    if per_page < 1:
        raise RuntimeError("READ_CREDITS_PER_PAGE must be at least 1")
    card = getattr(hosted_settings, "stripe", None) is not None
    trial = int(getattr(hosted_settings, "trial_credits", 0) or 0)
    price = getattr(hosted_settings, "x402_bundle_price_usd", None)
    bundle: tuple[str, int] | None = None
    if price and getattr(hosted_settings, "x402_pay_to", None):
        # What one bundle buys, bonus included: what Web Read's prepaid note counts pages by.
        bonus = int(getattr(hosted_settings, "x402_bundle_bonus_credits", 0) or 0)
        bundle = (str(price), int(hosted_settings.x402_bundle_credits) + bonus)
    keyless = bool(getattr(hosted_settings, "x402_bundle_keyless", False))
    return HostedCredits(
        ledger, origin, units_per_result=per_page, card=card, trial=trial, bundle=bundle,
        keyless=keyless, wallet_key=bool(getattr(hosted_app.state, "wallet_key_recovery", False)),
        sales=getattr(hosted_app.state, "wallet_sales", None),
    )


def market_from_env(env: dict[str, str] | None = None) -> Any:
    """The API-marketplace listing (RapidAPI) when RAPIDAPI_PROXY_SECRET is set, else None.

    Web Read, Package Check and Domain Check are then also served at <prefix>/market/<path> to
    requests that carry the marketplace gateway's proxy secret; the marketplace bills its own
    subscribers. Off by default.
    """
    e = dict(os.environ if env is None else env)
    secret = e.get("RAPIDAPI_PROXY_SECRET", "").strip()
    if not secret:
        return None
    if len(secret) < 16:
        log.error("RAPIDAPI_PROXY_SECRET is too short; marketplace rail off")
        return None
    mod = _load("web_read_market_rail", HOSTED_DIR.parent / "web_read" / "market_rail.py")
    return mod.Market(secret=secret)


def web_read_from_env(
    hosted_settings: Any, env: dict[str, str] | None = None, credits: Any = None,
    market: Any = None,
) -> Any:
    """(app, settings) for Inferrail Web Read when READ_PAY_TO is set, else None.

    Fail-isolated: a Web Read configuration error is logged and Web Read stays unmounted, so it
    can never take Hosted or the trial down. Its receiving address must differ from Hosted's and
    Search's: an EIP-3009 transfer binds to a merchant and amount, not an endpoint.
    """
    e = dict(os.environ if env is None else env)
    if not e.get("READ_PAY_TO"):
        return None
    try:
        mod = _load("web_read_service", HOSTED_DIR.parent / "web_read" / "service.py")
        origin = hosted_settings.public_base_url.removesuffix(PREFIX)
        e.setdefault("READ_RESOURCE_URL", f"{origin}{READ_PREFIX}/v1/page")
        e["READ_MOUNT_PREFIX"] = READ_PREFIX
        e.setdefault("READ_NETWORK", hosted_settings.x402_network)
        e.setdefault("READ_DATA_DIR", str(Path(hosted_settings.data_dir).parent / "web-read"))
        settings = mod.Settings.from_env(e)
        taken = {a.lower() for a in (hosted_settings.x402_pay_to, e.get("SEARCH_PAY_TO")) if a}
        if settings.pay_to.lower() in taken:
            raise RuntimeError("READ_PAY_TO must differ from Hosted's and Search's payTo")
        return mod.create_app(settings, credits=credits, market=market), settings
    except Exception:
        log.exception("Web Read not mounted: configuration error")
        return None


def web_read_batch_from_env(
    hosted_settings: Any, env: dict[str, str] | None = None, claim_payment: Any = None
) -> Any:
    """(app, settings) for Web Read's batch (`POST /read/v1/pages`) when READ_BATCH=1, else None.

    The same product, price per page and receiving addresses as Web Read (READ_* settings), with
    its own ledger. Sharing the address is safe because every payment is bound to one request:
    an x402 authorization's amount is the batch's exact price and its nonce settles once on
    chain (a reused one fails to settle and the result is withheld); an MPP challenge is bound
    to the route path and amount; the retry identity is namespaced and per payer. Off by
    default: turning it on is a production pricing change. Fail-isolated like Web Read."""
    e = dict(os.environ if env is None else env)
    if e.get("READ_BATCH") != "1" or not e.get("READ_PAY_TO"):
        return None
    try:
        mod = sys.modules.get("web_read_service") or _load(
            "web_read_service", HOSTED_DIR.parent / "web_read" / "service.py"
        )
        batch = _load("web_read_batch", HOSTED_DIR.parent / "web_read" / "batch.py")
        origin = hosted_settings.public_base_url.removesuffix(PREFIX)
        e["READ_RESOURCE_URL"] = f"{origin}{READ_PREFIX}/v1/pages"
        e["READ_MOUNT_PREFIX"] = ""  # the task's path is the full path (served by a Route)
        e.setdefault("READ_NETWORK", hosted_settings.x402_network)
        e["READ_DATA_DIR"] = str(
            Path(e.get("READ_BATCH_DATA_DIR") or Path(hosted_settings.data_dir).parent
                 / "web-read-batch")
        )  # fmt: skip
        e["READ_MCP"] = "0"
        e["READ_ALLOW_GET"] = "0"
        e["READ_AWS_PRODUCT_ID"] = ""  # AWS Agentic Commerce sells the single-page route only
        # Sign-in credits (READ_SIWX_CREDITS) are served on the single-page route only: the batch
        # route never takes credits, so it would otherwise inherit the mode with no credits adapter
        # and log a startup error. Its 402 never advertised a sign-in; nothing else changes.
        e["READ_SIWX_CREDITS"] = "off"
        settings = mod.Settings.from_env(e)
        taken = {a.lower() for a in (hosted_settings.x402_pay_to, e.get("SEARCH_PAY_TO")) if a}
        if settings.pay_to.lower() in taken:
            raise RuntimeError("READ_PAY_TO must differ from Hosted's and Search's payTo")
        reader = mod.fetch.Fetcher(settings.user_agent, pdf=settings.pdf)
        if settings.bundle_offers == "off":
            claim_payment = None  # signatures identify nobody, so there is nothing to keep apart
        settings = dataclasses.replace(settings, bundle_offers="off")  # the page route's only
        return mod.create_app(
            settings, task=batch.batch_task(mod, reader), claim_payment=claim_payment
        ), settings
    except Exception:
        log.exception("Web Read batch not mounted: configuration error")
        return None


def intel_from_env(
    hosted_settings: Any, env: dict[str, str] | None = None, credits: Any = None
) -> Any:
    """(app, paid settings or None) for Inferrail Machine Economy
    Intelligence when INTEL_UPLOAD_SECRET or INTEL_PAY_TO is set, else None (off).

    The free Open Machine Economy Index (GET /intel/v1/index, snapshots, schemas) is served as soon
    as a snapshot has been uploaded (POST /intel/ops/v1/snapshot, signed with
    INTEL_UPLOAD_SECRET, at least 32 characters). The paid address profile (/intel/v1/address)
    is on only with INTEL_PAY_TO: INTEL_PRICE_USD (default 0.01) per delivered profile, MPP only
    unless INTEL_X402=1, which pays INTEL_X402_PAY_TO, an address no other x402 service uses.
    No supplier cost: a profile is one indexed read of the uploaded snapshot. Snapshots live in
    INTEL_DATA_DIR (default: next to Hosted's data, on the persistent disk). Fail-isolated.
    """
    e = dict(os.environ if env is None else env)
    secret = e.get("INTEL_UPLOAD_SECRET", "")
    if not secret and not e.get("INTEL_PAY_TO"):
        return None
    try:
        intel = _load("machine_intel_service", HOSTED_DIR.parent / "machine_intel" / "service.py")
        if secret and len(secret) < 32:
            raise RuntimeError("INTEL_UPLOAD_SECRET must be at least 32 characters")
        root = Path(e.get("INTEL_DATA_DIR") or Path(hosted_settings.data_dir).parent / "intel")
        store = intel.Store(root)
        usage = intel._Usage(root / "usage.sqlite3")
        schema_dir = HOSTED_DIR.parent.parent / "docs" / "machine-economy" / "schema"
        schemas = {}
        if schema_dir.is_dir():
            schemas = {p.name: p.read_bytes() for p in schema_dir.glob("*.json")}
        settings = task_app = None
        if e.get("INTEL_PAY_TO"):
            # A wrong payment setting leaves the paid route off, never the free index.
            try:
                settings, task_app = _intel_paid(e, hosted_settings, intel, store, root, credits)
            except Exception:
                log.exception("Address Intelligence (paid) not mounted: configuration error")
        app = intel.intel_app(task_app, store, secret.encode() if secret else None,
                              INTEL_PREFIX, schemas, usage,
                              operator_token=e.get("BG_OPERATOR_TOKEN") or None)  # fmt: skip
        return app, settings
    except Exception:
        log.exception("Machine Economy Intelligence not mounted: configuration error")
        return None


def _intel_paid(
    e: dict[str, str], hosted_settings: Any, intel: Any, store: Any, root: Path, credits: Any
) -> tuple[Any, Any]:
    """(settings, app) of the paid address profile. Raises on any invalid payment setting."""
    mod = sys.modules.get("web_read_service") or _load(
        "web_read_service", HOSTED_DIR.parent / "web_read" / "service.py"
    )
    origin = hosted_settings.public_base_url.removesuffix(PREFIX)
    e.setdefault("INTEL_RESOURCE_URL", f"{origin}{INTEL_PREFIX}/v1/address")
    e["INTEL_MOUNT_PREFIX"] = INTEL_PREFIX
    e.setdefault("INTEL_NETWORK", hosted_settings.x402_network)
    e.setdefault("INTEL_X402", "0")
    e.setdefault("INTEL_PRICE_USD", "0.01")
    e.setdefault("INTEL_ALLOW_GET", "1")
    e.setdefault("INTEL_DATA_DIR", str(root))
    settings = mod.Settings.from_env(e, prefix="INTEL_")
    if settings.x402:
        taken = {
            a.lower()
            for a in (hosted_settings.x402_pay_to, e.get("READ_PAY_TO"),
                      e.get("SEARCH_PAY_TO"), e.get("WEB_SEARCH_PAY_TO"),
                      e.get("FINDER_X402_PAY_TO"), e.get("PKG_X402_PAY_TO"),
                      e.get("DOMAIN_X402_PAY_TO"), e.get("JOBS_X402_PAY_TO"),
                      e.get("JOBSEARCH_X402_PAY_TO"), e.get("TECH_X402_PAY_TO"),
                      e.get("CONTACTS_X402_PAY_TO"), e.get("ROBUST_X402_PAY_TO"))
            if a
        }  # fmt: skip
        if settings.x402_recipient.lower() in taken:
            raise RuntimeError("INTEL_X402=1 needs its own INTEL_X402_PAY_TO")
    credits_n = int(Decimal(settings.price_usd) * 1000)
    task = dataclasses.replace(
        intel.intel_task(mod, _intel_retry_secret(e), store), credits_per_result=credits_n
    )
    task_app = mod.create_app(settings, task=task, credits=credits)
    return settings, task_app


def _intel_retry_secret(e: dict[str, str]) -> bytes:
    """INTEL_RETRY_SECRET, or one derived from BG_OPERATOR_TOKEN (stable across restarts)."""
    if e.get("INTEL_RETRY_SECRET"):
        return e["INTEL_RETRY_SECRET"].encode()
    seed = e.get("BG_OPERATOR_TOKEN") or e.get("CDP_API_KEY_SECRET")
    if not seed:
        raise RuntimeError("Address Intelligence needs INTEL_RETRY_SECRET or BG_OPERATOR_TOKEN")
    return hashlib.sha256(f"inferrail-address-intel-retry|{seed}".encode()).digest()


def godmode_from_env(web_read: Any, env: dict[str, str] | None = None) -> Any:
    """The private operator view (hosted/web_read/godmode.py) when GODMODE_PASSKEYS=1 or
    GODMODE_LOGIN_SECRET is set, else None. It needs Web Read mounted with READ_COMMERCE_EVENTS=1
    (the event history it shows). Fail-isolated like Web Read: a configuration error leaves it
    unmounted."""
    e = dict(os.environ if env is None else env)
    wanted = e.get("GODMODE_PASSKEYS") == "1" or e.get("GODMODE_LOGIN_SECRET")
    if not wanted or web_read is None:
        return None
    try:
        mod = _load("web_read_godmode", HOSTED_DIR.parent / "web_read" / "godmode.py")
        settings = mod.GodModeSettings.from_env(e)
        app, read_settings = web_read
        store = app.state.commerce_events
        if not hasattr(store, "append"):
            raise RuntimeError("God Mode needs READ_COMMERCE_EVENTS=1")
        hosted_dir = e.get("BG_DATA_DIR")
        hosted_ledger = Path(hosted_dir) / "workspaces.sqlite3" if hosted_dir else None
        return mod.create_app(store, app.state.ledger_path, read_settings, settings,
                              hosted_ledger_path=hosted_ledger)  # fmt: skip
    except Exception:
        log.exception("God Mode not mounted: configuration error")
        return None


def _credit_price(hosted_settings: Any, price_usd: Any) -> Decimal:
    """The least one result priced at price_usd earns when paid in prepaid credits. A bundle's
    bonus makes each credit earn paid / (paid + bonus) of $0.001 (paid credits are always price
    x 1000). A card pack sold below $0.001 a credit counts too, after Stripe's highest usual fee
    (5.4% + $0.30: a foreign card with conversion); at the full rate it changes nothing."""
    paid = int(getattr(hosted_settings, "x402_bundle_credits", 0) or 0)
    bonus = int(getattr(hosted_settings, "x402_bundle_bonus_credits", 0) or 0)
    price = Decimal(str(price_usd))
    earned = price * paid / (paid + bonus) if bonus and paid else price
    card = getattr(hosted_settings, "stripe", None)
    if card is not None:
        cents = Decimal(card.pack_price_cents)
        full = (card.pack_runs + card.pack_bonus) / Decimal(10)  # its credits at $0.001, in cents
        if cents < full:
            kept = max(cents - cents * Decimal("0.054") - 30, Decimal(0))
            earned = min(earned, price * kept / full)
    return earned


def _bonus_covers_cost(hosted_settings: Any, price_usd: Any, cost_usd: Decimal, what: str) -> bool:
    """Whether a supplier-cost result bought with bundle credits still earns more than it costs.
    Credits buy every credits route, so a bonus must never sell a search or render at a loss.
    When it would, the route is sold without the credits rail (x402 and MPP keep the full price)
    and the operator is told why."""
    earned = _credit_price(hosted_settings, price_usd)
    if earned > cost_usd:
        return True
    log.warning(
        "%s is sold without credits: with bonus credits a result bought with them "
        "earns $%.5f, not above its $%s supplier cost", what, earned, cost_usd
    )
    return False


def web_search_from_env(
    hosted_settings: Any, env: dict[str, str] | None = None, credits: Any = None
) -> Any:
    """(app, settings) for Inferrail Web Search when WEB_SEARCH_PAY_TO is set, else None.

    Sold only with written supplier permission (WEB_SEARCH_SUPPLIER_RIGHTS_CONFIRMED=1), the
    supplier key and its verified all-in cost per search (WEB_SEARCH_SUPPLIER_CREDIT_USD, from
    the paid invoice), at a price above that cost. MPP only unless WEB_SEARCH_X402=1, which
    needs a receiving address of its own (an EIP-3009 transfer binds a merchant and amount, not
    an endpoint). Fail-isolated like Web Read: a configuration error leaves it unmounted.
    """
    e = dict(os.environ if env is None else env)
    if not e.get("WEB_SEARCH_PAY_TO"):
        return None
    try:
        if e.get("WEB_SEARCH_SUPPLIER_RIGHTS_CONFIRMED") != "1":
            raise RuntimeError("Web Search needs WEB_SEARCH_SUPPLIER_RIGHTS_CONFIRMED=1")
        mod = sys.modules.get("web_read_service") or _load(
            "web_read_service", HOSTED_DIR.parent / "web_read" / "service.py"
        )
        search = _load("web_read_search", HOSTED_DIR.parent / "web_read" / "search.py")
        suppliers, contract = search.load_suppliers()
        supplier_name = e.get("WEB_SEARCH_SUPPLIER", "serpex")
        if supplier_name not in ("serpex", "mojeek"):
            raise RuntimeError("WEB_SEARCH_SUPPLIER must be serpex or mojeek")
        credit = contract.atomic(e["WEB_SEARCH_SUPPLIER_CREDIT_USD"])
        origin = hosted_settings.public_base_url.removesuffix(PREFIX)
        e.setdefault("WEB_SEARCH_RESOURCE_URL", f"{origin}{SEARCH_PREFIX}/v1/web")
        e["WEB_SEARCH_MOUNT_PREFIX"] = SEARCH_PREFIX
        e.setdefault("WEB_SEARCH_NETWORK", hosted_settings.x402_network)
        e.setdefault("WEB_SEARCH_X402", "0")
        e.setdefault(
            "WEB_SEARCH_DATA_DIR", str(Path(hosted_settings.data_dir).parent / "web-search")
        )
        settings = mod.Settings.from_env(e, prefix="WEB_SEARCH_")
        if contract.atomic(settings.price_usd) <= credit:
            raise RuntimeError("WEB_SEARCH_PRICE_USD must exceed the supplier's cost per search")
        cost = Decimal(e["WEB_SEARCH_SUPPLIER_CREDIT_USD"])
        if credits is not None and not _bonus_covers_cost(
            hosted_settings, settings.price_usd, cost, "Web Search"
        ):
            credits = None
        if settings.x402:
            taken = {
                a.lower()
                for a in (hosted_settings.x402_pay_to, e.get("READ_PAY_TO"), e.get("SEARCH_PAY_TO"))
                if a
            }
            if settings.pay_to.lower() in taken:
                raise RuntimeError("WEB_SEARCH_X402=1 needs its own WEB_SEARCH_PAY_TO")
        if supplier_name == "mojeek":
            # Mojeek's API terms allow commercial use without attribution; without a storage-rights
            # plan, data may be cached only to serve the same user, for up to an hour. Recovery
            # (a paid retry served from the stored copy) is exactly that, so it is capped at 1 hour.
            if settings.recovery_s > 3600:
                raise RuntimeError("Mojeek results may be kept at most 1 hour")
            supplier = suppliers.MojeekBusinessSearch(e["WEB_SEARCH_SUPPLIER_KEY"], credit)
        else:
            supplier = suppliers.SerpexSearch(e["WEB_SEARCH_SUPPLIER_KEY"], credit)
        task = search.search_task(mod, supplier, _search_retry_secret(e))
        if credits is not None:
            # The API-key rail charges the same price as x402/MPP, in whole $0.001 credits; the
            # credits are held before the supplier is called, so no search goes unpaid.
            per = Decimal(settings.price_usd) * 1000
            if per != per.to_integral_value():
                raise RuntimeError("WEB_SEARCH_PRICE_USD must be whole $0.001 credits")
            task = dataclasses.replace(task, credits_per_result=int(per), trial_ok=False)
        return mod.create_app(settings, task=task, credits=credits), settings
    except Exception:
        log.exception("Web Search not mounted: configuration error")
        return None


def finder_from_env(hosted_settings: Any, env: dict[str, str] | None = None) -> Any:
    """(app, settings) for Inferrail x402 Finder when FINDER_PAY_TO is set, else None.

    x402 (FINDER_X402=1) pays FINDER_X402_PAY_TO, an address no other x402 service uses; MPP keeps
    paying FINDER_PAY_TO. No supplier cost (the catalog is the CDP Bazaar's free discovery API).
    Mounted only with
    FINDER_CATALOG_RIGHTS_CONFIRMED=1: the operator's confirmation that the CDP terms permit
    serving answers built from that data. MPP only unless
    FINDER_X402=1, which needs a receiving address of its own, like Web Search. Fail-isolated:
    a configuration error leaves it unmounted.
    """
    e = dict(os.environ if env is None else env)
    if not e.get("FINDER_PAY_TO"):
        return None
    try:
        # The catalog is CDP Bazaar data; serving answers built from it needs the operator's
        # confirmation that the CDP terms allow this use (like Web Search's supplier rights).
        if e.get("FINDER_CATALOG_RIGHTS_CONFIRMED") != "1":
            raise RuntimeError("x402 Finder needs FINDER_CATALOG_RIGHTS_CONFIRMED=1")
        mod = sys.modules.get("web_read_service") or _load(
            "web_read_service", HOSTED_DIR.parent / "web_read" / "service.py"
        )
        finder = _load("web_read_finder", HOSTED_DIR.parent / "web_read" / "finder.py")
        origin = hosted_settings.public_base_url.removesuffix(PREFIX)
        e.setdefault("FINDER_RESOURCE_URL", f"{origin}{FIND_PREFIX}/v1/find")
        e["FINDER_MOUNT_PREFIX"] = FIND_PREFIX
        e.setdefault("FINDER_NETWORK", hosted_settings.x402_network)
        e.setdefault("FINDER_X402", "0")
        e.setdefault("FINDER_DATA_DIR", str(Path(hosted_settings.data_dir).parent / "finder"))
        settings = mod.Settings.from_env(e, prefix="FINDER_")
        if settings.x402:
            taken = {
                a.lower()
                for a in (hosted_settings.x402_pay_to, e.get("READ_PAY_TO"),
                          e.get("SEARCH_PAY_TO"), e.get("WEB_SEARCH_PAY_TO"),
                          e.get("PKG_X402_PAY_TO"), e.get("DOMAIN_X402_PAY_TO"))
                if a
            }  # fmt: skip
            if settings.x402_recipient.lower() in taken:
                raise RuntimeError("FINDER_X402=1 needs its own FINDER_X402_PAY_TO")
        catalog = finder.Catalog()
        task = finder.finder_task(mod, catalog, _finder_retry_secret(e))
        app = mod.create_app(settings, task=task)
        app.state.finder_catalog = catalog

        @app.middleware("http")
        async def warm_catalog(request: Any, call_next: Any) -> Any:
            catalog.ensure_fresh()  # any request (even an unpaid quote) starts the first load
            return await call_next(request)

        @app.get("/v1/catalog", include_in_schema=False)
        async def catalog_status() -> dict[str, Any]:
            """Free: whether the catalog is loaded and how fresh it is (no picks, no charge)."""
            as_of = catalog.as_of
            return {"loaded": as_of is not None, "entries": len(catalog.entries),
                    "as_of": None if as_of is None else time.strftime(
                        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(as_of))}  # fmt: skip

        return app, settings
    except Exception:
        log.exception("x402 Finder not mounted: configuration error")
        return None


def package_check_from_env(
    hosted_settings: Any, env: dict[str, str] | None = None, credits: Any = None,
    market: Any = None,
) -> Any:
    """(app, settings) for Inferrail Package Check when PKG_PAY_TO is set, else None.

    Data is OSV.dev's free public API (no key); no supplier cost. MPP only unless PKG_X402=1,
    which pays PKG_X402_PAY_TO, an address no other x402 service uses (an EIP-3009 transfer binds
    a merchant, not a route); MPP keeps paying PKG_PAY_TO. Fail-isolated: a configuration error
    leaves it unmounted.
    """
    e = dict(os.environ if env is None else env)
    if not e.get("PKG_PAY_TO"):
        return None
    try:
        mod = sys.modules.get("web_read_service") or _load(
            "web_read_service", HOSTED_DIR.parent / "web_read" / "service.py"
        )
        packages = _load("web_read_packages", HOSTED_DIR.parent / "web_read" / "packages.py")
        origin = hosted_settings.public_base_url.removesuffix(PREFIX)
        e.setdefault("PKG_RESOURCE_URL", f"{origin}{PKG_PREFIX}/v1/check")
        e["PKG_MOUNT_PREFIX"] = PKG_PREFIX
        e.setdefault("PKG_NETWORK", hosted_settings.x402_network)
        e.setdefault("PKG_X402", "0")
        e.setdefault("PKG_DATA_DIR", str(Path(hosted_settings.data_dir).parent / "packages"))
        settings = mod.Settings.from_env(e, prefix="PKG_")
        if settings.x402:
            taken = {
                a.lower()
                for a in (hosted_settings.x402_pay_to, e.get("READ_PAY_TO"),
                          e.get("SEARCH_PAY_TO"), e.get("WEB_SEARCH_PAY_TO"),
                          e.get("FINDER_X402_PAY_TO"), e.get("DOMAIN_X402_PAY_TO"))
                if a
            }  # fmt: skip
            if settings.x402_recipient.lower() in taken:
                raise RuntimeError("PKG_X402=1 needs its own PKG_X402_PAY_TO")
        task = packages.package_task(mod, _package_retry_secret(e))
        return mod.create_app(settings, task=task, credits=credits, market=market), settings
    except Exception:
        log.exception("Package Check not mounted: configuration error")
        return None


def _package_retry_secret(e: dict[str, str]) -> bytes:
    """Keys the retry identity (an HMAC of the package list). Stable across restarts."""
    if e.get("PKG_RETRY_SECRET"):
        return e["PKG_RETRY_SECRET"].encode()
    seed = e.get("CDP_API_KEY_SECRET") or e.get("BG_OPERATOR_TOKEN")
    if not seed:
        raise RuntimeError("Package Check needs PKG_RETRY_SECRET or BG_OPERATOR_TOKEN")
    return hashlib.sha256(f"inferrail-package-check-retry|{seed}".encode()).digest()


def domain_check_from_env(
    hosted_settings: Any, env: dict[str, str] | None = None, credits: Any = None,
    market: Any = None,
) -> Any:
    """(app, settings) for Inferrail Domain Check when DOMAIN_PAY_TO is set, else None.

    Data is Cloudflare's public DNS-over-HTTPS resolver and registry RDAP services (no key, no
    supplier cost). MPP only unless DOMAIN_X402=1, which pays DOMAIN_X402_PAY_TO, an address no
    other x402 service uses (an EIP-3009 transfer binds a merchant, not a route); MPP keeps paying
    DOMAIN_PAY_TO. Fail-isolated: a configuration error leaves it unmounted.
    """
    e = dict(os.environ if env is None else env)
    if not e.get("DOMAIN_PAY_TO"):
        return None
    try:
        mod = sys.modules.get("web_read_service") or _load(
            "web_read_service", HOSTED_DIR.parent / "web_read" / "service.py"
        )
        domains = _load("web_read_domains", HOSTED_DIR.parent / "web_read" / "domains.py")
        origin = hosted_settings.public_base_url.removesuffix(PREFIX)
        e.setdefault("DOMAIN_RESOURCE_URL", f"{origin}{DOMAIN_PREFIX}/v1/lookup")
        e["DOMAIN_MOUNT_PREFIX"] = DOMAIN_PREFIX
        e.setdefault("DOMAIN_NETWORK", hosted_settings.x402_network)
        e.setdefault("DOMAIN_X402", "0")
        e.setdefault("DOMAIN_DATA_DIR", str(Path(hosted_settings.data_dir).parent / "domains"))
        settings = mod.Settings.from_env(e, prefix="DOMAIN_")
        if settings.x402:
            taken = {
                a.lower()
                for a in (hosted_settings.x402_pay_to, e.get("READ_PAY_TO"),
                          e.get("SEARCH_PAY_TO"), e.get("WEB_SEARCH_PAY_TO"),
                          e.get("FINDER_X402_PAY_TO"), e.get("PKG_X402_PAY_TO"))
                if a
            }  # fmt: skip
            if settings.x402_recipient.lower() in taken:
                raise RuntimeError("DOMAIN_X402=1 needs its own DOMAIN_X402_PAY_TO")
        task = domains.domain_task(mod, _domain_retry_secret(e))
        return mod.create_app(settings, task=task, credits=credits, market=market), settings
    except Exception:
        log.exception("Domain Check not mounted: configuration error")
        return None


def company_jobs_from_env(
    hosted_settings: Any, env: dict[str, str] | None = None, credits: Any = None,
    market: Any = None,
) -> Any:
    """(app, settings) for Inferrail Company Jobs when JOBS_PAY_TO is set, else None (off).

    Data is each company's job board's own public API (no key, no supplier cost). Priced per
    delivered company lookup (JOBS_PRICE_USD). MPP only unless JOBS_X402=1, which pays
    JOBS_X402_PAY_TO, an address no other x402 service uses. Fail-isolated.
    """
    e = dict(os.environ if env is None else env)
    if not e.get("JOBS_PAY_TO"):
        return None
    try:
        mod = sys.modules.get("web_read_service") or _load(
            "web_read_service", HOSTED_DIR.parent / "web_read" / "service.py"
        )
        jobs = _load("web_read_jobs", HOSTED_DIR.parent / "web_read" / "jobs.py")
        origin = hosted_settings.public_base_url.removesuffix(PREFIX)
        e.setdefault("JOBS_RESOURCE_URL", f"{origin}{JOBS_PREFIX}/v1/company")
        e["JOBS_MOUNT_PREFIX"] = JOBS_PREFIX
        e.setdefault("JOBS_NETWORK", hosted_settings.x402_network)
        e.setdefault("JOBS_X402", "0")
        e.setdefault("JOBS_DATA_DIR", str(Path(hosted_settings.data_dir).parent / "jobs"))
        settings = mod.Settings.from_env(e, prefix="JOBS_")
        if settings.x402:
            taken = {
                a.lower()
                for a in (hosted_settings.x402_pay_to, e.get("READ_PAY_TO"),
                          e.get("SEARCH_PAY_TO"), e.get("WEB_SEARCH_PAY_TO"),
                          e.get("FINDER_X402_PAY_TO"), e.get("PKG_X402_PAY_TO"),
                          e.get("DOMAIN_X402_PAY_TO"))
                if a
            }  # fmt: skip
            if settings.x402_recipient.lower() in taken:
                raise RuntimeError("JOBS_X402=1 needs its own JOBS_X402_PAY_TO")
        task = jobs.jobs_task(mod, _jobs_retry_secret(e))
        return mod.create_app(settings, task=task, credits=credits, market=market), settings
    except Exception:
        log.exception("Company Jobs not mounted: configuration error")
        return None


def tech_stack_from_env(
    hosted_settings: Any, env: dict[str, str] | None = None, credits: Any = None,
    market: Any = None,
) -> Any:
    """(app, settings) for Inferrail Tech Stack when TECH_PAY_TO is set, else None (off).

    Reads the site with Web Read's reader (no supplier cost). Priced per site where
    technologies are detected (TECH_PRICE_USD, default 0.003). MPP only unless TECH_X402=1,
    which pays TECH_X402_PAY_TO, an address no other x402 service uses. Fail-isolated.
    """
    e = dict(os.environ if env is None else env)
    if not e.get("TECH_PAY_TO"):
        return None
    try:
        mod = sys.modules.get("web_read_service") or _load(
            "web_read_service", HOSTED_DIR.parent / "web_read" / "service.py"
        )
        tech = _load("web_read_techstack", HOSTED_DIR.parent / "web_read" / "techstack.py")
        origin = hosted_settings.public_base_url.removesuffix(PREFIX)
        e.setdefault("TECH_RESOURCE_URL", f"{origin}{TECH_PREFIX}/v1/detect")
        e["TECH_MOUNT_PREFIX"] = TECH_PREFIX
        e.setdefault("TECH_NETWORK", hosted_settings.x402_network)
        e.setdefault("TECH_X402", "0")
        e.setdefault("TECH_PRICE_USD", "0.003")
        e.setdefault("TECH_DATA_DIR", str(Path(hosted_settings.data_dir).parent / "tech"))
        settings = mod.Settings.from_env(e, prefix="TECH_")
        if settings.x402:
            taken = {
                a.lower()
                for a in (hosted_settings.x402_pay_to, e.get("READ_PAY_TO"),
                          e.get("SEARCH_PAY_TO"), e.get("WEB_SEARCH_PAY_TO"),
                          e.get("FINDER_X402_PAY_TO"), e.get("PKG_X402_PAY_TO"),
                          e.get("DOMAIN_X402_PAY_TO"), e.get("JOBS_X402_PAY_TO"))
                if a
            }  # fmt: skip
            if settings.x402_recipient.lower() in taken:
                raise RuntimeError("TECH_X402=1 needs its own TECH_X402_PAY_TO")
        task = tech.tech_task(mod, _retry_secret(e, "TECH", "tech-stack"))
        return mod.create_app(settings, task=task, credits=credits, market=market), settings
    except Exception:
        log.exception("Tech Stack not mounted: configuration error")
        return None


# Web Read refusals Robust Read may succeed on (its RENDERABLE set, minus too_large, which the
# reader's size limit decides the same way for both).
ROBUST_HINT_CODES = frozenset({"upstream_status", "no_readable_content", "bot_check"})


class _RobustHint:
    """ASGI wrapper for Web Read: a refused single-page read (never charged) whose error Robust
    Read may get past gets an `alternative` naming that route and its price. Only JSON bodies of
    4xx/5xx answers to `/v1/page` are read; every other request and response (the MCP stream, 402
    offers, deliveries) passes through untouched."""

    def __init__(self, app: Any, settings: Any, origin: str) -> None:
        self.app = app
        self.hint = {
            "url": f"{origin}{ROBUST_PREFIX}/v1/read",
            "price_usd": str(settings.price_usd),
            "paid_over": _search_rails(settings),
            "why": "Robust Read tries an official API (npm, Stack Overflow), the page's embedded "
            "article data and other legitimate methods a plain read doesn't; it is charged only "
            "when it delivers.",
            "guide": f"{origin}{ROBUST_PREFIX}/llms.txt",
        }

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        path, root = scope.get("path", ""), scope.get("root_path", "")
        rel = path[len(root):] if root and path.startswith(root) else path
        if scope.get("type") != "http" or rel.rstrip("/") not in (
            "/v1/page", f"{READ_PREFIX}/v1/page"
        ):
            await self.app(scope, receive, send)
            return
        start: dict[str, Any] = {}
        chunks: list[bytes] = []

        async def capture(message: Any) -> None:
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = dict(message.get("headers") or [])
                is_json = headers.get(b"content-type", b"").startswith(b"application/json")
                if status in (422, 502) and is_json:
                    start.update(message)
                    return
                await send(message)
                return
            if start and message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))
                if message.get("more_body"):
                    return
                body = b"".join(chunks)
                try:
                    row = json.loads(body)
                    if isinstance(row, dict) and row.get("error") in ROBUST_HINT_CODES \
                            and row.get("charged") is False:
                        row["alternative"] = self.hint
                        body = json.dumps(row).encode()
                except ValueError:
                    pass
                headers = [(k, v) for k, v in start.get("headers") or [] if k != b"content-length"]
                headers.append((b"content-length", str(len(body)).encode()))
                await send({**start, "headers": headers})
                await send({"type": "http.response.body", "body": body})
                return
            await send(message)

        await self.app(scope, receive, capture)


def robust_read_from_env(
    hosted_settings: Any, env: dict[str, str] | None = None, credits: Any = None
) -> Any:
    """(app, settings) for Inferrail Robust Read when ROBUST_PAY_TO is set, else None (off).

    One paid read that escalates from official interfaces (npm, Stack Exchange) to Web Read's
    reader and the page's embedded article data, and reports the method used. No supplier cost
    except the optional renderer, below (ROBUST_PRICE_USD, default 0.009, per delivered result).
    MPP only unless ROBUST_X402=1, which
    pays ROBUST_X402_PAY_TO, an address no other x402 service uses. ROBUST_STACKEXCHANGE_KEY is
    optional (a free Stack Exchange app key raises its daily quota). With the browser renderer
    module present and READ_RENDERER_APIFY_TOKEN set, pages the reader can't read are rendered,
    at most ROBUST_RENDER_DAILY_MAX (default 200; 0 turns rendering off) calls a day, paused for
    the day once fewer than 2 x ROBUST_RENDER_COST_USD (default 0.0011) / price of them sold.
    Fail-isolated: Web Read and every other service keep serving if this can't start.
    """
    e = dict(os.environ if env is None else env)
    if not e.get("ROBUST_PAY_TO"):
        return None
    try:
        mod = sys.modules.get("web_read_service") or _load(
            "web_read_service", HOSTED_DIR.parent / "web_read" / "service.py"
        )
        robust = _load("web_read_robust", HOSTED_DIR.parent / "web_read" / "robust.py")
        origin = hosted_settings.public_base_url.removesuffix(PREFIX)
        e.setdefault("ROBUST_RESOURCE_URL", f"{origin}{ROBUST_PREFIX}/v1/read")
        e["ROBUST_MOUNT_PREFIX"] = ROBUST_PREFIX
        e.setdefault("ROBUST_NETWORK", hosted_settings.x402_network)
        e.setdefault("ROBUST_X402", "0")
        e.setdefault("ROBUST_PRICE_USD", "0.009")
        e.setdefault("ROBUST_DATA_DIR", str(Path(hosted_settings.data_dir).parent / "robust"))
        settings = mod.Settings.from_env(e, prefix="ROBUST_")
        if settings.x402:
            taken = {
                a.lower()
                for a in (hosted_settings.x402_pay_to, e.get("READ_PAY_TO"),
                          e.get("SEARCH_PAY_TO"), e.get("WEB_SEARCH_PAY_TO"),
                          e.get("FINDER_X402_PAY_TO"), e.get("PKG_X402_PAY_TO"),
                          e.get("DOMAIN_X402_PAY_TO"), e.get("JOBS_X402_PAY_TO"),
                          e.get("JOBSEARCH_X402_PAY_TO"), e.get("TECH_X402_PAY_TO"),
                          e.get("CONTACTS_X402_PAY_TO"))
                if a
            }  # fmt: skip
            if settings.x402_recipient.lower() in taken:
                raise RuntimeError("ROBUST_X402=1 needs its own ROBUST_X402_PAY_TO")
        renderer = None
        renderer_file = HOSTED_DIR.parent / "web_read" / "apify_renderer.py"
        if renderer_file.exists() and e.get("READ_RENDERER_APIFY_TOKEN"):
            # Optional browser rendering for pages the reader can't read; every call is
            # counted against ROBUST_RENDER_DAILY_MAX (default 200 a day) whatever its outcome.
            raw = _load("web_read_apify_renderer", renderer_file).from_env(mod, e)
            if raw is not None:
                daily = int(e.get("ROBUST_RENDER_DAILY_MAX", "200"))
                # Margin guard: pause for the day when fewer than 2 x cost / price of the
                # day's renders (after 20) were sold. ROBUST_RENDER_COST_USD is the measured
                # all-in renderer cost per call (Apify compute incl. cold start).
                cost = Decimal(e.get("ROBUST_RENDER_COST_USD", "0.0011"))
                # Paid in bundle credits a result may earn less than the price (bonus credits):
                # the floor is set by the lowest a sold result earns.
                if credits is not None and not _bonus_covers_cost(
                    hosted_settings, settings.price_usd, cost, "Robust Read"
                ):
                    credits = None  # decided first, so the floor matches what is on sale
                lowest = (_credit_price(hosted_settings, settings.price_usd)
                          if credits is not None else Decimal(settings.price_usd))  # fmt: skip
                floor = float(min(Decimal(1), 2 * cost / lowest))
                state = Path(settings.data_dir) / "render_budget.json"  # survives restarts
                renderer = (robust.RenderBudget(raw, daily, min_sample=20, min_yield=floor,
                                                state_path=state)
                            if daily > 0 else None)  # fmt: skip
        task = robust.robust_task(mod, _retry_secret(e, "ROBUST", "robust-read"),
                                  renderer=renderer,
                                  stackexchange_key=e.get("ROBUST_STACKEXCHANGE_KEY") or None)
        if credits is not None:
            per = Decimal(settings.price_usd) * 1000
            if per != per.to_integral_value():
                raise RuntimeError("ROBUST_PRICE_USD must be whole $0.001 credits")
            task = dataclasses.replace(task, credits_per_result=int(per), trial_ok=False)
        return mod.create_app(settings, task=task, credits=credits), settings
    except Exception:
        log.exception("Robust Read not mounted: configuration error")
        return None


def contact_finder_from_env(
    hosted_settings: Any, env: dict[str, str] | None = None, credits: Any = None,
    market: Any = None,
) -> Any:
    """(app, settings) for Inferrail Contact Finder when CONTACTS_PAY_TO is set, else None (off).

    Reads the site with Web Read's reader and checks emails' MX over DNS-over-HTTPS (no supplier
    cost, no SMTP). Priced per site where contacts are found (CONTACTS_PRICE_USD, default 0.005).
    MPP only unless CONTACTS_X402=1, which pays CONTACTS_X402_PAY_TO, an address no other x402
    service uses. Fail-isolated.
    """
    e = dict(os.environ if env is None else env)
    if not e.get("CONTACTS_PAY_TO"):
        return None
    try:
        mod = sys.modules.get("web_read_service") or _load(
            "web_read_service", HOSTED_DIR.parent / "web_read" / "service.py"
        )
        contacts = _load("web_read_contacts", HOSTED_DIR.parent / "web_read" / "contacts.py")
        origin = hosted_settings.public_base_url.removesuffix(PREFIX)
        e.setdefault("CONTACTS_RESOURCE_URL", f"{origin}{CONTACTS_PREFIX}/v1/find")
        e["CONTACTS_MOUNT_PREFIX"] = CONTACTS_PREFIX
        e.setdefault("CONTACTS_NETWORK", hosted_settings.x402_network)
        e.setdefault("CONTACTS_X402", "0")
        e.setdefault("CONTACTS_PRICE_USD", "0.005")
        e.setdefault("CONTACTS_DATA_DIR", str(Path(hosted_settings.data_dir).parent / "contacts"))
        settings = mod.Settings.from_env(e, prefix="CONTACTS_")
        if settings.x402:
            taken = {
                a.lower()
                for a in (hosted_settings.x402_pay_to, e.get("READ_PAY_TO"),
                          e.get("SEARCH_PAY_TO"), e.get("WEB_SEARCH_PAY_TO"),
                          e.get("FINDER_X402_PAY_TO"), e.get("PKG_X402_PAY_TO"),
                          e.get("DOMAIN_X402_PAY_TO"), e.get("JOBS_X402_PAY_TO"),
                          e.get("TECH_X402_PAY_TO"))
                if a
            }  # fmt: skip
            if settings.x402_recipient.lower() in taken:
                raise RuntimeError("CONTACTS_X402=1 needs its own CONTACTS_X402_PAY_TO")
        task = contacts.contacts_task(mod, _retry_secret(e, "CONTACTS", "contact-finder"))
        if credits is not None:
            per = Decimal(settings.price_usd) * 1000
            if per != per.to_integral_value():
                raise RuntimeError("CONTACTS_PRICE_USD must be whole $0.001 credits")
            task = dataclasses.replace(task, credits_per_result=int(per))
        return mod.create_app(settings, task=task, credits=credits, market=market), settings
    except Exception:
        log.exception("Contact Finder not mounted: configuration error")
        return None


def _retry_secret(e: dict[str, str], prefix: str, name: str) -> bytes:
    """Keys a product's retry identity (an HMAC of the request). Stable across restarts."""
    if e.get(f"{prefix}_RETRY_SECRET"):
        return e[f"{prefix}_RETRY_SECRET"].encode()
    seed = e.get("CDP_API_KEY_SECRET") or e.get("BG_OPERATOR_TOKEN")
    if not seed:
        raise RuntimeError(f"{name} needs {prefix}_RETRY_SECRET or BG_OPERATOR_TOKEN")
    return hashlib.sha256(f"inferrail-{name}-retry|{seed}".encode()).digest()


def jobs_search_from_env(
    hosted_settings: Any, env: dict[str, str] | None = None, credits: Any = None,
    market: Any = None,
) -> Any:
    """(app, settings) for Inferrail Jobs Search when JOBSEARCH_PAY_TO is set, else None (off).

    Searches a daily snapshot of every directory job board (built in the background into
    JOBSEARCH_DATA_DIR, streamed from disk). Priced per search that returns jobs
    (JOBSEARCH_PRICE_USD, default 0.005). MPP only unless JOBSEARCH_X402=1, which pays
    JOBSEARCH_X402_PAY_TO, an address no other x402 service uses. Fail-isolated.
    """
    e = dict(os.environ if env is None else env)
    if not e.get("JOBSEARCH_PAY_TO"):
        return None
    try:
        mod = sys.modules.get("web_read_service") or _load(
            "web_read_service", HOSTED_DIR.parent / "web_read" / "service.py"
        )
        js = _load("web_read_jobs_search", HOSTED_DIR.parent / "web_read" / "jobs_search.py")
        origin = hosted_settings.public_base_url.removesuffix(PREFIX)
        e.setdefault("JOBSEARCH_RESOURCE_URL", f"{origin}{JOBSEARCH_PREFIX}/v1/search")
        e["JOBSEARCH_MOUNT_PREFIX"] = JOBSEARCH_PREFIX
        e.setdefault("JOBSEARCH_NETWORK", hosted_settings.x402_network)
        e.setdefault("JOBSEARCH_X402", "0")
        e.setdefault("JOBSEARCH_PRICE_USD", "0.005")
        e.setdefault("JOBSEARCH_DATA_DIR",
                     str(Path(hosted_settings.data_dir).parent / "job-search"))  # fmt: skip
        settings = mod.Settings.from_env(e, prefix="JOBSEARCH_")
        if settings.x402:
            taken = {
                a.lower()
                for a in (hosted_settings.x402_pay_to, e.get("READ_PAY_TO"),
                          e.get("SEARCH_PAY_TO"), e.get("WEB_SEARCH_PAY_TO"),
                          e.get("FINDER_X402_PAY_TO"), e.get("PKG_X402_PAY_TO"),
                          e.get("DOMAIN_X402_PAY_TO"), e.get("JOBS_X402_PAY_TO"),
                          e.get("TECH_X402_PAY_TO"), e.get("CONTACTS_X402_PAY_TO"))
                if a
            }  # fmt: skip
            if settings.x402_recipient.lower() in taken:
                raise RuntimeError("JOBSEARCH_X402=1 needs its own JOBSEARCH_X402_PAY_TO")
        seed = (e.get("JOBSEARCH_RETRY_SECRET") or e.get("CDP_API_KEY_SECRET")
                or e.get("BG_OPERATOR_TOKEN"))  # fmt: skip
        if not seed:
            raise RuntimeError("Jobs Search needs JOBSEARCH_RETRY_SECRET or BG_OPERATOR_TOKEN")
        secret = hashlib.sha256(f"inferrail-jobs-search-retry|{seed}".encode()).digest()
        task = js.search_task(mod, secret, Path(settings.data_dir))
        return mod.create_app(settings, task=task, credits=credits, market=market), settings
    except Exception:
        log.exception("Jobs Search not mounted: configuration error")
        return None


def _jobs_retry_secret(e: dict[str, str]) -> bytes:
    if e.get("JOBS_RETRY_SECRET"):
        return e["JOBS_RETRY_SECRET"].encode()
    seed = e.get("CDP_API_KEY_SECRET") or e.get("BG_OPERATOR_TOKEN")
    if not seed:
        raise RuntimeError("Company Jobs needs JOBS_RETRY_SECRET or BG_OPERATOR_TOKEN")
    return hashlib.sha256(f"inferrail-company-jobs-retry|{seed}".encode()).digest()


def _domain_retry_secret(e: dict[str, str]) -> bytes:
    """Keys the retry identity (an HMAC of the request). Stable across restarts."""
    if e.get("DOMAIN_RETRY_SECRET"):
        return e["DOMAIN_RETRY_SECRET"].encode()
    seed = e.get("CDP_API_KEY_SECRET") or e.get("BG_OPERATOR_TOKEN")
    if not seed:
        raise RuntimeError("Domain Check needs DOMAIN_RETRY_SECRET or BG_OPERATOR_TOKEN")
    return hashlib.sha256(f"inferrail-domain-check-retry|{seed}".encode()).digest()


def _finder_retry_secret(e: dict[str, str]) -> bytes:
    """Keys the retry identity (an HMAC of the request). Stable across restarts."""
    if e.get("FINDER_RETRY_SECRET"):
        return e["FINDER_RETRY_SECRET"].encode()
    seed = e.get("CDP_API_KEY_SECRET") or e.get("BG_OPERATOR_TOKEN")
    if not seed:
        raise RuntimeError("x402 Finder needs FINDER_RETRY_SECRET or BG_OPERATOR_TOKEN")
    return hashlib.sha256(f"inferrail-x402-finder-retry|{seed}".encode()).digest()


def _search_retry_secret(e: dict[str, str]) -> bytes:
    """Keys the retry identity (an HMAC of the query). Stable across restarts, so a paid result
    can still be recovered after a deploy."""
    if e.get("WEB_SEARCH_RETRY_SECRET"):
        return e["WEB_SEARCH_RETRY_SECRET"].encode()
    seed = e.get("CDP_API_KEY_SECRET") or e.get("BG_OPERATOR_TOKEN")
    if not seed:
        raise RuntimeError("Web Search needs WEB_SEARCH_RETRY_SECRET or BG_OPERATOR_TOKEN")
    return hashlib.sha256(f"inferrail-web-search-retry|{seed}".encode()).digest()


def _mpp_protocols(settings: Any) -> list[dict[str, Any]]:
    """The MPP (Tempo) offer, when Web Read also accepts it."""
    if not getattr(settings, "mpp", None):
        return []
    from mpp.methods.tempo import PATH_USD, USDC

    currency = USDC if settings.mpp.chain_id == 4217 else PATH_USD
    return [{"mpp": {"method": "tempo", "intent": "charge", "currency": currency}}]


def _add_mpp_offers(doc: dict[str, Any]) -> None:
    """Say each MPP price in MPP's own words too: `x-payment-info.offers[]`, one per currency the
    402 offers, in atomic units (draft-payment-discovery-01). `price` and `protocols` are what
    AgentCash reads, and MPP clients find no amount in them. An x402-only operation gets none:
    x402 isn't an MPP method."""
    for ops in doc["paths"].values():
        for op in ops.values():
            info = op.get("x-payment-info") if isinstance(op, dict) else None
            mpp = next((p["mpp"] for p in (info or {}).get("protocols", []) if "mpp" in p), None)
            price = (info or {}).get("price") or {}
            fixed = price.get("mode") == "fixed"
            if not info or not mpp or not price.get("amount" if fixed else "min"):
                continue
            from mpp.methods.tempo import OUSD  # the SDK offers it first, on both networks

            said = (
                f"${price['amount']} for one result"
                if fixed
                else f"${price['min']} for each result"
                + (f", up to ${price['max']} a request" if price.get("max") else "")
            )
            info["offers"] = [
                {
                    "method": mpp["method"],
                    "intent": mpp["intent"],
                    "amount": str(int(Decimal(price["amount"]) * 10**6)) if fixed else None,
                    "currency": currency,
                    "description": said,
                }
                for currency in (OUSD, mpp["currency"])
            ]


# Catalogs that route agents' tasks match a task against each operation's summary,
# description and tags; a long summary + description can end up as one long "alias" that no
# short task phrase matches. Keep the summary a task phrase, lead the description with what it
# does, and tag the tasks.
# Agents with budgets ask catalogs to "scrape a website"; the paid listings they find are phrased
# that way, so the summary leads with it (Web Read does fetch and extract the page).
WEB_READ_SUMMARY = "Scrape a web page to clean markdown: any public URL, with its metadata"
WEB_READ_TAGS = ["web scraping", "scrape", "web page to markdown", "url to markdown", "markdown"]


def _web_read_description(price_usd: str) -> str:
    return (
        "Scrape and read any public web page as clean, LLM-ready markdown (headings, lists, links, "
        "tables) with its metadata (description, canonical URL, authors, published date, "
        f"language). URL to markdown for articles, docs and product pages. ${price_usd} per "
        "delivered page; a missing, blocked or refused page, a bot check or a JavaScript-only "
        "page costs nothing, and a retry never pays twice."
    )


def _web_read_batch_paths(settings: Any) -> dict[str, Any]:
    batch = sys.modules["web_read_batch"]
    top = sys.modules["web_read_service"].price_for(settings.price_usd, batch.MAX_URLS)
    return {
        f"{READ_PREFIX}/v1/pages": {
            "post": {
                "operationId": "readPages",
                "summary": batch.SUMMARY,
                "description": batch.DESCRIPTION,
                "tags": WEB_READ_TAGS,
                "security": [],
                "x-payment-info": {
                    # N URLs cost N x the page price: the 402 for a request quotes its total.
                    "price": {"mode": "dynamic", "currency": "USD", "min": settings.price_usd,
                              "max": top},
                    "protocols": [{"x402": {}}] + _mpp_protocols(settings),
                },
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": batch.PagesRequest.model_json_schema(),
                            "example": {"urls": ["https://example.com/",
                                                 "https://example.org/"]},
                        }
                    },
                },
                "responses": {
                    "200": {
                        "description": "Every page, delivered and paid",
                        "content": {"application/json": {"schema": batch.output_schema(
                            sys.modules["web_read_service"].OUTPUT_SCHEMA)}},
                    },
                    "402": {"description": "Payment Required (quotes N x the page price)"},
                    "422": {"description": "Invalid request, or a page can't be read "
                            "(results lists which); nothing charged"},
                    "502": {"description": "A page's site failed; may succeed later; nothing "
                            "charged"},
                    "504": {"description": "The batch timed out; nothing charged"},
                },
            }
        }
    }  # fmt: skip


def _web_read_paths(settings: Any) -> dict[str, Any]:
    mod = sys.modules["web_read_service"]
    shared = {
        "summary": WEB_READ_SUMMARY,
        "description": _web_read_description(settings.price_usd),
        "tags": WEB_READ_TAGS,
        "security": [],
        "x-payment-info": {
            "price": {"mode": "fixed", "currency": "USD", "amount": settings.price_usd},
            "protocols": [{"x402": {}}] + _mpp_protocols(settings),
        },
    }
    responses = {
        "200": {
            "description": "The page, delivered and paid",
            "content": {"application/json": {"schema": mod.OUTPUT_SCHEMA}},
        },
        "402": {"description": "Payment Required"},
        "422": {
            "description": "Not readable (see error), including a target-site 4xx "
            "(missing, gone, forbidden); retrying the same URL won't help; nothing "
            "charged"
        },
        "502": {
            "description": "Target site failed (5xx, 408, 429, connection); may "
            "succeed later; nothing charged"
        },
        "504": {"description": "Target site timed out; nothing charged"},
    }
    operations: dict[str, Any] = {
        "post": {
            "operationId": "readPage",
            **shared,
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": mod.PageRequest.model_json_schema(),
                        # Catalogs build their first call from this (Mercator's
                        # inputExample); a real, stable page.
                        "example": {"url": "https://example.com/"},
                    }
                },
            },
            "responses": responses,
        }
    }
    if getattr(settings, "allow_get", False):
        # The same sale over GET (the URL in the query string), already served when enabled;
        # many agent clients and routers call page readers this way.
        fields = mod.PageRequest.model_json_schema()["properties"]
        operations["get"] = {
            "operationId": "readPageGet",
            **shared,
            "parameters": [
                {
                    "name": "url",
                    "in": "query",
                    "required": True,
                    "schema": fields["url"],
                    "example": "https://example.com/",
                },
                {
                    "name": "request_id",
                    "in": "query",
                    "required": False,
                    "schema": fields["request_id"],
                },
            ],
            "responses": responses,
        }
    return {f"{READ_PREFIX}/v1/page": operations}


def _web_search_paths(settings: Any) -> dict[str, Any]:
    search = sys.modules["web_read_search"]
    protocols = ([{"x402": {}}] if settings.x402 else []) + _mpp_protocols(settings)
    return {
        f"{SEARCH_PREFIX}/v1/web": {
            "post": {
                "operationId": "searchWeb",
                "summary": search.SUMMARY,
                "description": (
                    "Search the web for agents: ranked title, URL and snippet results for a "
                    f"query, with a content hash and a receipt. ${settings.price_usd} per "
                    "delivered search; a failed or empty search costs nothing, and a retry with "
                    "the same request_id never pays twice. The query is not stored."
                ),
                "tags": search.TAGS,
                "security": [],
                "x-payment-info": {
                    "price": {"mode": "fixed", "currency": "USD", "amount": settings.price_usd},
                    "protocols": protocols,
                },
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": search.SearchRequest.model_json_schema(),
                            "example": {"query": "tempo machine payments protocol"},
                        }
                    },
                },
                "responses": {
                    "200": {
                        "description": "The results, delivered and paid",
                        "content": {"application/json": {"schema": search.OUTPUT_SCHEMA}},
                    },
                    "402": {"description": "Payment Required"},
                    "422": {"description": "Invalid request; nothing charged"},
                    "502": {"description": "The search failed; may succeed later; nothing charged"},
                },
            }
        }
    }


def _finder_paths(settings: Any) -> dict[str, Any]:
    finder = sys.modules["web_read_finder"]
    protocols = ([{"x402": {}}] if settings.x402 else []) + _mpp_protocols(settings)
    return {
        f"{FIND_PREFIX}/v1/find": {
            "post": {
                "operationId": "findApi",
                "summary": finder.SUMMARY,
                "description": finder.DESCRIPTION.replace("Pay only", f"${settings.price_usd} "
                                                          "per delivered answer. Pay only"),
                "tags": finder.TAGS,
                "security": [],
                "x-payment-info": {
                    "price": {"mode": "fixed", "currency": "USD", "amount": settings.price_usd},
                    "protocols": protocols,
                },
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": finder.FindRequest.model_json_schema(),
                            "example": {"need": "read a web page as markdown"},
                        }
                    },
                },
                "responses": {
                    "200": {
                        "description": "The picks, delivered and paid",
                        "content": {"application/json": {"schema": finder.OUTPUT_SCHEMA}},
                    },
                    "402": {"description": "Payment Required"},
                    "422": {"description": "No match or invalid request; nothing charged"},
                    "503": {"description": "Catalog loading; retry shortly; nothing charged"},
                },
            }
        }
    }  # fmt: skip


def _package_paths(settings: Any) -> dict[str, Any]:
    packages = sys.modules["web_read_packages"]
    protocols = ([{"x402": {}}] if settings.x402 else []) + _mpp_protocols(settings)
    return {
        f"{PKG_PREFIX}/v1/check": {
            "post": {
                "operationId": "checkPackages",
                "summary": packages.SUMMARY,
                "description": packages.DESCRIPTION.replace("Pay only", f"${settings.price_usd} "
                                                            "per delivered check. Pay only"),
                "tags": packages.TAGS,
                "security": [],
                "x-payment-info": {
                    "price": {"mode": "fixed", "currency": "USD", "amount": settings.price_usd},
                    "protocols": protocols,
                },
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": packages.CheckRequest.model_json_schema(),
                            "example": {"packages": [{"ecosystem": "npm", "name": "lodash",
                                                      "version": "4.17.15"}]},
                        }
                    },
                },
                "responses": {
                    "200": {
                        "description": "The check, delivered and paid",
                        "content": {"application/json": {"schema": packages.OUTPUT_SCHEMA}},
                    },
                    "402": {"description": "Payment Required"},
                    "422": {"description": "Invalid request; nothing charged"},
                    "502": {
                        "description": "OSV.dev unreachable; may succeed later; nothing charged"
                    },
                },
            }
        }
    }  # fmt: skip


def _domain_paths(settings: Any) -> dict[str, Any]:
    domains = sys.modules["web_read_domains"]
    protocols = ([{"x402": {}}] if settings.x402 else []) + _mpp_protocols(settings)
    return {
        f"{DOMAIN_PREFIX}/v1/lookup": {
            "post": {
                "operationId": "lookupDomain",
                "summary": domains.SUMMARY,
                "description": domains.DESCRIPTION.replace("Pay only", f"${settings.price_usd} "
                                                           "per delivered lookup. Pay only"),
                "tags": domains.TAGS,
                "security": [],
                "x-payment-info": {
                    "price": {"mode": "fixed", "currency": "USD", "amount": settings.price_usd},
                    "protocols": protocols,
                },
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": domains.LookupRequest.model_json_schema(),
                            "example": {"domain": "example.com"},
                        }
                    },
                },
                "responses": {
                    "200": {
                        "description": "The lookup, delivered and paid",
                        "content": {"application/json": {"schema": domains.OUTPUT_SCHEMA}},
                    },
                    "402": {"description": "Payment Required"},
                    "422": {"description": "Invalid or reserved name; nothing charged"},
                    "502": {
                        "description": "DNS resolver unreachable; may succeed later; nothing "
                        "charged"
                    },
                },
            }
        }
    }  # fmt: skip


def _jobs_paths(settings: Any) -> dict[str, Any]:
    jobs = sys.modules["web_read_jobs"]
    protocols = ([{"x402": {}}] if settings.x402 else []) + _mpp_protocols(settings)
    return {
        f"{JOBS_PREFIX}/v1/company": {
            "post": {
                "operationId": "companyJobs",
                "summary": "Get a company's open jobs, live from its own job board",
                "description": jobs.DESCRIPTION.replace("Pay only", f"${settings.price_usd} "
                                                        "per delivered company lookup. Pay only"),
                "tags": ["jobs", "job postings", "hiring signals"],
                "security": [],
                "x-payment-info": {
                    "price": {"mode": "fixed", "currency": "USD", "amount": settings.price_usd},
                    "protocols": protocols,
                },
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": jobs.JobsRequest.model_json_schema(),
                            "example": {"company": "stripe.com", "keywords": ["engineer"]},
                        }
                    },
                },
                "responses": {
                    "200": {
                        "description": "The company's jobs, delivered and paid",
                        "content": {"application/json": {"schema": jobs.OUTPUT_SCHEMA}},
                    },
                    "402": {"description": "Payment Required"},
                    "404": {"description": "No public job board found; nothing charged"},
                    "422": {"description": "Invalid request; nothing charged"},
                    "502": {"description": "Job board API failed; nothing charged"},
                },
            }
        }
    }  # fmt: skip


def _contacts_paths(settings: Any) -> dict[str, Any]:
    contacts = sys.modules["web_read_contacts"]
    protocols = ([{"x402": {}}] if settings.x402 else []) + _mpp_protocols(settings)
    return {
        f"{CONTACTS_PREFIX}/v1/find": {
            "post": {
                "operationId": "findContacts",
                "summary": "Find the emails, phones and social profiles a website publishes",
                "description": contacts.DESCRIPTION.replace(
                    "Pay only", f"${settings.price_usd} per site with contacts. Pay only"),
                "tags": ["contact finder", "lead generation", "email finder"],
                "security": [],
                "x-payment-info": {
                    "price": {"mode": "fixed", "currency": "USD", "amount": settings.price_usd},
                    "protocols": protocols,
                },
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": contacts.ContactsRequest.model_json_schema(),
                            "example": {"url": "example.com"},
                        }
                    },
                },
                "responses": {
                    "200": {
                        "description": "Contacts found, delivered and paid",
                        "content": {"application/json": {"schema": contacts.OUTPUT_SCHEMA}},
                    },
                    "402": {"description": "Payment Required"},
                    "404": {"description": "No contacts published; nothing charged"},
                    "422": {"description": "Invalid request or unreadable site; nothing charged"},
                    "502": {"description": "Site unreachable; nothing charged"},
                },
            }
        }
    }  # fmt: skip


def _tech_paths(settings: Any) -> dict[str, Any]:
    tech = sys.modules["web_read_techstack"]
    protocols = ([{"x402": {}}] if settings.x402 else []) + _mpp_protocols(settings)
    return {
        f"{TECH_PREFIX}/v1/detect": {
            "post": {
                "operationId": "detectTechStack",
                "summary": "Detect the technologies a website runs, with evidence",
                "description": tech.DESCRIPTION.replace("Pay only", f"${settings.price_usd} "
                                                        "per site analyzed. Pay only"),
                "tags": ["tech stack", "technology lookup", "website analysis"],
                "security": [],
                "x-payment-info": {
                    "price": {"mode": "fixed", "currency": "USD", "amount": settings.price_usd},
                    "protocols": protocols,
                },
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": tech.TechRequest.model_json_schema(),
                            "example": {"url": "example.com"},
                        }
                    },
                },
                "responses": {
                    "200": {
                        "description": "Technologies detected, delivered and paid",
                        "content": {"application/json": {"schema": tech.OUTPUT_SCHEMA}},
                    },
                    "402": {"description": "Payment Required"},
                    "404": {"description": "Nothing recognised; nothing charged"},
                    "422": {"description": "Invalid request or unreadable site; nothing charged"},
                    "502": {"description": "Site unreachable; nothing charged"},
                },
            }
        }
    }  # fmt: skip


def _intel_paths(settings: Any) -> dict[str, Any]:
    """The free index operations always; the paid profile operations when INTEL_PAY_TO is on."""
    intel = sys.modules["machine_intel_service"]
    free = {
        "get": {
            "operationId": "machineEconomyIndex",
            "summary": "Open Machine Economy Index: observable x402/MPP activity (free)",
            "description": (
                "The latest snapshot of the Inferrail Open Machine Economy Index: gross, "
                "moderately and conservatively filtered USD of call-sized machine payments (x402 "
                "on Base, MPP on Tempo), by rail, with scenarios, participants, concentration, "
                "a daily series and limitations. Historical: 7 to 14 days behind. Free, CC BY 4.0. "
                f"Methodology: {intel.METHODOLOGY_URL}"
            ),
            "tags": ["machine economy", "x402 analytics", "open data"],
            "security": [],
            "responses": {
                "200": {"description": "The index snapshot", "content": {
                    "application/json": {"schema": {"$ref": intel.INDEX_SCHEMA_URL}}}},
                "503": {"description": "No snapshot uploaded yet"},
            },
        }
    }  # fmt: skip
    paths: dict[str, Any] = {f"{INTEL_PREFIX}/v1/index": free}
    if settings is None:
        return paths
    protocols = ([{"x402": {}}] if settings.x402 else []) + _mpp_protocols(settings)
    payment = {"price": {"mode": "fixed", "currency": "USD", "amount": settings.price_usd},
               "protocols": protocols}  # fmt: skip
    responses = {
        "200": {"description": "The profile, delivered and paid",
                "content": {"application/json": {"schema": intel.OUTPUT_SCHEMA}}},
        "402": {"description": "Payment Required"},
        "404": {"description": "No machine-payment activity observed for this address: free, "
                               "answered before any offer"},
        "422": {"description": "Invalid address; nothing charged"},
        "503": {"description": "No snapshot loaded; nothing charged"},
    }  # fmt: skip
    description = intel.DESCRIPTION + f" ${settings.price_usd} per delivered profile."
    paths[f"{INTEL_PREFIX}/v1/address/{{address}}"] = {
        "get": {
            "operationId": "addressIntelligence",
            "summary": intel.SUMMARY,
            "description": description,
            "tags": intel.TAGS,
            "security": [],
            "x-payment-info": payment,
            "parameters": [
                {"name": "address", "in": "path", "required": True,
                 "schema": {"type": "string", "pattern": "^0x[0-9a-fA-F]{40}$"}},
                {"name": "chain", "in": "query", "required": False,
                 "schema": {"type": "string", "enum": list(intel.CHAINS)}},
                {"name": "request_id", "in": "query", "required": False,
                 "schema": {"type": "string", "maxLength": 128}},
            ],
            "responses": responses,
        }
    }  # fmt: skip
    paths[f"{INTEL_PREFIX}/v1/address"] = {
        "post": {
            "operationId": "addressIntelligencePost",
            "summary": intel.SUMMARY,
            "description": description,
            "tags": intel.TAGS,
            "security": [],
            "x-payment-info": payment,
            "requestBody": {
                "required": True,
                "content": {"application/json": {
                    "schema": intel.AddressRequest.model_json_schema(),
                    "example": {"address": "0x1234567890abcdef1234567890abcdef12345678",
                                "chain": "base"}}},
            },
            "responses": responses,
        }
    }  # fmt: skip
    return paths


def _robust_paths(settings: Any) -> dict[str, Any]:
    robust = sys.modules["web_read_robust"]
    protocols = ([{"x402": {}}] if settings.x402 else []) + _mpp_protocols(settings)
    return {
        f"{ROBUST_PREFIX}/v1/read": {
            "post": {
                "operationId": "robustRead",
                "summary": "Read a page with the cheapest method that works, method reported",
                "description": robust.DESCRIPTION + f" ${settings.price_usd} per delivered result.",
                "tags": ["web scraping", "web page to markdown", "npm", "stack overflow"],
                "security": [],
                "x-payment-info": {
                    "price": {"mode": "fixed", "currency": "USD", "amount": settings.price_usd},
                    "protocols": protocols,
                },
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": robust.RobustRequest.model_json_schema(),
                            "example": {"url": "https://stackoverflow.com/questions/231767"},
                        }
                    },
                },
                "responses": {
                    "200": {
                        "description": "Content delivered and paid; see method and complete",
                        "content": {"application/json": {"schema": robust.OUTPUT_SCHEMA}},
                    },
                    "402": {"description": "Payment Required"},
                    "422": {"description": "Refused by policy or unreadable; nothing charged"},
                    "502": {"description": "Source unreachable; nothing charged"},
                },
            }
        }
    }  # fmt: skip


def _job_search_paths(settings: Any) -> dict[str, Any]:
    js = sys.modules["web_read_jobs_search"]
    protocols = ([{"x402": {}}] if settings.x402 else []) + _mpp_protocols(settings)
    return {
        f"{JOBSEARCH_PREFIX}/v1/search": {
            "post": {
                "operationId": "searchJobs",
                "summary": "Search open jobs across 2,000+ companies' own job boards",
                "description": js.DESCRIPTION.replace("Pay only", f"${settings.price_usd} "
                                                      "per search that returns jobs. Pay only"),
                "tags": ["jobs search", "job postings", "hiring signals"],
                "security": [],
                "x-payment-info": {
                    "price": {"mode": "fixed", "currency": "USD", "amount": settings.price_usd},
                    "protocols": protocols,
                },
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": js.SearchRequest.model_json_schema(),
                            "example": {"keywords": ["data engineer"], "remote_only": True},
                        }
                    },
                },
                "responses": {
                    "200": {
                        "description": "Matching jobs, delivered and paid",
                        "content": {"application/json": {"schema": js.OUTPUT_SCHEMA}},
                    },
                    "402": {"description": "Payment Required"},
                    "404": {"description": "No match; nothing charged"},
                    "422": {"description": "No filter or invalid request; nothing charged"},
                    "503": {"description": "Index being built; nothing charged"},
                },
            }
        }
    }  # fmt: skip


def _search_rails(settings: Any) -> str:
    return " or ".join(
        r for r, on in (("x402 on Base", settings.x402), ("MPP on Tempo", settings.mpp)) if on
    )


def _origin_summary(app: Starlette) -> tuple[str, str]:
    """(title, one-paragraph description) of what this origin sells, for catalogs."""
    settings = app.state.hosted_settings
    hosted = (
        "Inferrail Hosted: one dollar budget shared by every agent and process using a "
        f"workspace key ({settings.free_runs_per_month} governed runs a month free, then "
        "$0.001/run from prepaid credits; see /hosted/pricing for active funding methods)."
    )
    read = getattr(app.state, "web_read_settings", None)
    found = getattr(app.state, "web_search_settings", None)
    finder = getattr(app.state, "finder_settings", None)
    pkg = getattr(app.state, "package_settings", None)
    dom = getattr(app.state, "domain_settings", None)
    robust = getattr(app.state, "robust_settings", None)
    intel = getattr(app.state, "intel_settings", None)
    if not app.state.discovery_paths or (read is None and found is None and finder is None
                                         and pkg is None and dom is None
                                         and robust is None and intel is None):  # fmt: skip
        return "Inferrail Hosted", hosted
    # Agent clients copy this paragraph verbatim as the tool description a model reads to decide
    # whether to use the origin (AgentCash's MCP instructions and its installed SKILL.md), so it
    # leads with the tasks and prices; Hosted, which needs your own provider key, comes last.
    parts = ["Pay-per-call tools for agents, charged only on delivery."]
    if read is not None:
        parts.append(
            "Inferrail Web Read: public web pages as clean markdown (URL to markdown), "
            f"${read.price_usd} per delivered page, paid over {_rails(read)}; failed pages are "
            f"free; matching requests from the same payer can recover a paid result within "
            f"{read.recovery_s // 60} minutes."
        )
    if found is not None:
        parts.append(
            "Inferrail Web Search: ranked web search results for a query for "
            f"${found.price_usd} per delivered search, paid over {_search_rails(found)}; failed "
            "searches are never charged."
        )
    if finder is not None:
        parts.append(
            "Inferrail x402 Finder: which paid x402 API fits a task, ranked by real 30-day paid "
            f"usage, ${finder.price_usd} per answer, paid over {_search_rails(finder)}; no match "
            "is free."
        )
    if pkg is not None:
        parts.append(
            "Inferrail Package Check: known vulnerabilities (CVE, severity, fixed versions) for up "
            f"to 20 package versions, ${pkg.price_usd} per check, paid over {_search_rails(pkg)}."
        )
    if dom is not None:
        parts.append(
            "Inferrail Domain Check: a domain's DNS records, SPF/DMARC and registration "
            f"(registrar, created and expiry dates, status) from RDAP, ${dom.price_usd} per "
            f"lookup, paid over {_search_rails(dom)}."
        )
    if robust is not None:
        parts.append(
            "Inferrail Robust Read: the content of a page a plain read can't get (blocked, empty "
            "without JavaScript, npm or Stack Overflow URLs) as markdown, by the cheapest "
            f"legitimate method that works, ${robust.price_usd} per delivered result, paid over "
            f"{_search_rails(robust)}; failures are free."
        )
    if intel is not None:
        parts.append(
            "Inferrail Address Intelligence: the historical x402 payment profile of a Base address "
            "(role, filtered activity, counterparties, persistence, measured patterns; 7 to 14 "
            f"days behind), ${intel.price_usd} per delivered "
            f"profile, paid over {_search_rails(intel)}; unobserved addresses are free. The "
            "aggregate Open Machine Economy Index is free at /intel/v1/index."
        )
    # Catalog search often matches only an origin's title and URL (x402scan / AgentCash index a v2
    # endpoint's description nowhere searchable), so the title names the main task, not just us.
    title = "Inferrail"
    if read is not None:
        title = "Inferrail: web page to markdown and checks for agents"
    return title, " ".join(parts) + " " + hosted


def _rails(read: Any) -> str:
    """The payment rails Web Read accepts, as an agent would look for them."""
    return "x402 on Base and MPP on Tempo" if read.mpp else "x402 on Base"


def origin_api_catalog(app: Starlette) -> dict[str, Any]:
    """`/.well-known/api-catalog` (RFC 9727): a linkset pointing API catalogs (Mercator reads
    it) at this origin's OpenAPI description."""
    origin = app.state.hosted_settings.public_base_url.removesuffix(PREFIX)
    return {
        "linkset": [
            {
                "anchor": origin,
                "service-desc": [
                    {"href": f"{origin}/openapi.json", "type": "application/vnd.oai.openapi+json"}
                ],
            }
        ]
    }


def origin_x402_manifest(app: Starlette) -> dict[str, Any]:
    """`/.well-known/x402`: the paid routes as absolute URLs, in the shape x402scan's discovery
    reads when it falls back from the OpenAPI description. Derived from that description, so the
    two can't disagree; a templated path (`{address}`) is left out because it is not a URL."""
    origin = app.state.hosted_settings.public_base_url.removesuffix(PREFIX)
    resources = []
    for path, ops in origin_openapi(app)["paths"].items():
        paid = any(
            isinstance(op, dict)
            and any("x402" in proto for proto in op.get("x-payment-info", {}).get("protocols", []))
            for op in ops.values()
        )
        if paid and "{" not in path:
            resources.append(f"{origin}{path}")
    return {"version": 1, "resources": resources}


def origin_robots(app: Starlette) -> str:
    """`/robots.txt`: everything may be fetched; where the machine-readable descriptions are."""
    origin = app.state.hosted_settings.public_base_url.removesuffix(PREFIX)
    return (
        "User-agent: *\n"
        "Allow: /\n"
        "\n"
        f"# API description: {origin}/openapi.json\n"
        f"# Paid x402 routes: {origin}/.well-known/x402\n"
        f"# Guide for agents: {origin}/llms.txt\n"
    )


def _bundle_line(settings: Any, base: str, origin: str) -> str:
    """The prepaid bundle, where an agent that only knows this origin starts reading: its terms
    from the settings it is sold with, and where the conditions for buying it are written."""
    price = getattr(settings, "x402_bundle_price_usd", None)
    if not (price and getattr(settings, "x402_pay_to", None)):
        return ""
    n = int(settings.x402_bundle_credits) + int(
        getattr(settings, "x402_bundle_bonus_credits", 0) or 0
    )
    return (
        f" Or prepay: `POST {base}/v1/credits/x402/bundle` sells {n:,} credits for ${price} in one "
        f"USDC payment on Base ({n // 2:,} pages at 2 credits each); when to buy it is in "
        f"{origin}{READ_PREFIX}/llms.txt (Prepaid bundle)."
    )


def origin_llms(app: Starlette) -> str:
    """`/llms.txt` at the origin root: where an agent that only knows this origin (from a
    registry listing or a 402) starts. An index of each service's own guide and the contract;
    the facts come from the same settings the services run with."""
    settings = app.state.hosted_settings
    base = settings.public_base_url
    origin = base.removesuffix(PREFIX)
    title, summary = _origin_summary(app)
    lines = [f"# {title}", "", f"> {summary}", "", "## Services", ""]
    read = getattr(app.state, "web_read_settings", None)
    if app.state.discovery_paths and read is not None:
        lines += [
            f"- [Inferrail Web Read]({origin}{READ_PREFIX}/llms.txt): "
            f'`POST {origin}{READ_PREFIX}/v1/page` with `{{"url": "https://...", '
            f'"request_id": "..."}}` returns HTTP 402; pay ${read.price_usd} over '
            f"{_rails(read).replace(' and ', ' or ')} and repeat the request."
            + (
                f" Also an MCP tool: `read_page` at `{origin}{READ_PREFIX}/mcp/` "
                "(streamable HTTP, paid with x402 in the tool call's `_meta`)."
                if getattr(read, "mcp", False)
                else ""
            )
            + _bundle_line(settings, base, origin),
        ]
    read_batch = getattr(app.state, "web_read_batch_settings", None)
    if app.state.discovery_paths and read_batch is not None:
        lines += [
            f'- Several pages at once: `POST {origin}{READ_PREFIX}/v1/pages` with `{{"urls": '
            '["https://...", ...], "request_id": "..."}` (1-10 URLs) returns HTTP 402 for N x '
            f"${read_batch.price_usd}; it is charged only if every page is delivered, and a "
            "failure lists which URLs to drop.",
        ]
    if getattr(app.state, "read_credits", False):
        lines.append(
            f"- Firecrawl clients: point a Firecrawl SDK's api_url at {origin} (v1 clients: "
            f"{origin}{READ_PREFIX}) with an Inferrail workspace key as its API key. POST "
            "/v1/scrape and /v2/scrape read one page as markdown in Firecrawl's response shape "
            "from the key's credits, at Web Read's price; only the markdown format is served."
        )
    found = getattr(app.state, "web_search_settings", None)
    if app.state.discovery_paths and found is not None:
        lines += [
            f"- [Inferrail Web Search]({origin}{SEARCH_PREFIX}/llms.txt): "
            f'`POST {origin}{SEARCH_PREFIX}/v1/web` with `{{"query": "...", '
            f'"request_id": "..."}}` returns HTTP 402; pay ${found.price_usd} over '
            f"{_search_rails(found)} and repeat the request.",
        ]
    finder = getattr(app.state, "finder_settings", None)
    if app.state.discovery_paths and finder is not None:
        lines += [
            f"- [Inferrail x402 Finder]({origin}{FIND_PREFIX}/llms.txt): "
            f'`POST {origin}{FIND_PREFIX}/v1/find` with `{{"need": "...", '
            f'"request_id": "..."}}` returns HTTP 402; pay ${finder.price_usd} over '
            f"{_search_rails(finder)} and repeat the request. Up to five paid x402 APIs for "
            "the task, ranked by real 30-day paid usage.",
        ]
    pkg = getattr(app.state, "package_settings", None)
    if app.state.discovery_paths and pkg is not None:
        lines += [
            f"- [Inferrail Package Check]({origin}{PKG_PREFIX}/llms.txt): "
            f'`POST {origin}{PKG_PREFIX}/v1/check` with `{{"packages": [{{"ecosystem": "npm", '
            '"name": "...", "version": "..."}]}` returns HTTP 402; pay '
            f"${pkg.price_usd} over {_search_rails(pkg)} and repeat the request. Known "
            "vulnerabilities for up to 20 package versions, from OSV.dev.",
        ]
    dom = getattr(app.state, "domain_settings", None)
    if app.state.discovery_paths and dom is not None:
        lines += [
            f"- [Inferrail Domain Check]({origin}{DOMAIN_PREFIX}/llms.txt): "
            f'`POST {origin}{DOMAIN_PREFIX}/v1/lookup` with `{{"domain": "example.com"}}` returns '
            f"HTTP 402; pay ${dom.price_usd} over {_search_rails(dom)} and repeat the request. "
            "DNS records, SPF/DMARC and RDAP registration for one domain.",
        ]
    if getattr(app.state, "intel_index", False):
        lines += [
            f"- [Inferrail Open Machine Economy Index]({origin}{INTEL_PREFIX}/v1/index): free "
            "JSON (CC BY 4.0) of observable machine-payment activity on x402 (Base) and MPP "
            "(Tempo): gross and conservatively filtered USD, scenarios, rails, concentration; "
            "7 to 14 days behind. Snapshots at "
            f"{origin}{INTEL_PREFIX}/v1/index/snapshots; methodology at "
            "https://tryinferrail.com/machine-economy/methodology/.",
        ]
    intel_paid = getattr(app.state, "intel_settings", None)
    if app.state.discovery_paths and intel_paid is not None:
        lines += [
            f"- [Inferrail Address Intelligence]({origin}{INTEL_PREFIX}/llms.txt): "
            f"`GET {origin}{INTEL_PREFIX}/v1/address/0x...` returns HTTP 402; pay "
            f"${intel_paid.price_usd} over {_search_rails(intel_paid)} and repeat the request. "
            "The historical x402 payment profile of one Base address, 7 to 14 days behind; an "
            "address with no observed activity is answered free (404 not_observed).",
        ]
    jobs = getattr(app.state, "jobs_settings", None)
    if app.state.discovery_paths and jobs is not None:
        lines += [
            f"- [Inferrail Company Jobs]({origin}{JOBS_PREFIX}/llms.txt): "
            f'`POST {origin}{JOBS_PREFIX}/v1/company` with `{{"company": "stripe.com"}}` returns '
            f"HTTP 402; pay ${jobs.price_usd} over {_search_rails(jobs)} and repeat the request. "
            "A company's open jobs, live from its own job board, filtered.",
        ]
    jsearch = getattr(app.state, "job_search_settings", None)
    if app.state.discovery_paths and jsearch is not None:
        lines += [
            f"- [Inferrail Jobs Search]({origin}{JOBSEARCH_PREFIX}/llms.txt): "
            f'`POST {origin}{JOBSEARCH_PREFIX}/v1/search` with `{{"keywords": ["data engineer"]}}` '
            f"returns HTTP 402; pay ${jsearch.price_usd} over {_search_rails(jsearch)} and repeat "
            "the request. Open jobs across 2,000+ companies' own job boards, newest first.",
        ]
    tech = getattr(app.state, "tech_settings", None)
    if app.state.discovery_paths and tech is not None:
        lines += [
            f"- [Inferrail Tech Stack]({origin}{TECH_PREFIX}/llms.txt): "
            f'`POST {origin}{TECH_PREFIX}/v1/detect` with `{{"url": "example.com"}}` returns '
            f"HTTP 402; pay ${tech.price_usd} over {_search_rails(tech)} and repeat the request. "
            "The technologies a website runs, with the evidence for each.",
        ]
    robust = getattr(app.state, "robust_settings", None)
    if app.state.discovery_paths and robust is not None:
        lines += [
            f"- [Inferrail Robust Read]({origin}{ROBUST_PREFIX}/llms.txt): "
            f'`POST {origin}{ROBUST_PREFIX}/v1/read` with `{{"url": "https://..."}}` returns HTTP '
            f"402; pay ${robust.price_usd} over {_search_rails(robust)} and repeat the request. "
            "Use it when Web Read refuses a page (upstream_status, no_readable_content, bot_check) "
            "or for npm and Stack Overflow URLs: the cheapest method that works, reported in "
            "`method`, with `complete` and the licence to keep.",
        ]
    contacts = getattr(app.state, "contacts_settings", None)
    if app.state.discovery_paths and contacts is not None:
        lines += [
            f"- [Inferrail Contact Finder]({origin}{CONTACTS_PREFIX}/llms.txt): "
            f'`POST {origin}{CONTACTS_PREFIX}/v1/find` with `{{"url": "example.com"}}` returns '
            f"HTTP 402; pay ${contacts.price_usd} over {_search_rails(contacts)} and repeat the "
            "request. The emails, phones and social profiles a website publishes.",
        ]
    lines += [
        f"- [Inferrail Hosted]({base}/llms.txt): per-run dollar budgets shared across agents; "
        f"{settings.free_runs_per_month} governed runs a month free.",
        "",
    ]
    if app.state.discovery_paths and any(x is not None for x in (read, finder, pkg, dom)):
        lines += [
            "## Use from an agent wallet you already have",
            "",
            f"- AgentCash: `npx agentcash add {origin}` lists these services in your agent's paid "
            "tools (its MCP server and an installed skill); it pays from the AgentCash wallet.",
            "- Coinbase agentic wallet: `npx awal x402 pay "
            f'{origin}{READ_PREFIX}/v1/page -X POST -d \'{{"url": "https://..."}}\'`.',
            "- Vercel AI SDK: `npm i @inferrail/ai-sdk-tools ai zod`, then "
            "`tools: inferrailTools({ fetch })` with your x402-paying fetch (for example "
            "`wrapFetchWithPayment` from @x402/fetch). The package holds no wallet or funds; "
            "it pays only through the fetch you pass.",
            "- MCP client (Claude Code, Claude Desktop, Cursor): run "
            "`npx -y @inferrail/ai-sdk-tools` as a local MCP server with `INFERRAIL_WALLET_KEY` "
            "(a wallet you fund with a little USDC on Base) and `INFERRAIL_MAX_USD_PER_DAY` "
            "(default 0.10). It refuses to sign past the daily budget or above a call's price.",
        ]
        if getattr(app.state, "read_credits", False):
            funding = f"Fund using the active methods listed in GET {base}/pricing. "
            if settings.stripe:
                funding += (
                    f"A person may use {origin}{PREFIX}/v1/start to create a key and complete "
                    "card checkout. No automatic replenishment. "
                )
            lines += [
                "- API key, no wallet (prepaid credits): get a free key with `POST "
                f"{origin}{PREFIX}/v1/workspaces`. {funding}Then "
                f"`POST {origin}{READ_PREFIX}/credits/v1/page` with "
                "`Authorization: Bearer irw_...` reads a page for 2 credits ($0.002), charged "
                "only when delivered. The MCP server takes the key as `INFERRAIL_API_KEY`; the "
                "AI SDK as `inferrailCreditTools({ apiKey })`. The same key pays Package Check "
                f"(`POST {origin}{PKG_PREFIX}/credits/v1/check`) and Domain Check "
                f"(`POST {origin}{DOMAIN_PREFIX}/credits/v1/lookup`), 2 credits each.",
            ]
            search_settings = getattr(app.state, "web_search_settings", None)
            if getattr(app.state, "web_search_credits", False) and search_settings:
                n = int(Decimal(search_settings.price_usd) * 1000)
                lines += [
                    f"  It also pays Web Search (`POST {origin}{SEARCH_PREFIX}/credits/v1/web`), "
                    f"{n} credits (${search_settings.price_usd}) per delivered search.",
                ]
        lines += [""]
    lines += [
        "## Contract",
        "",
        f"- [OpenAPI]({origin}/openapi.json): every operation here, with price and schemas.",
        f"- [Source and docs]({REPO})",
        "",
    ]
    return "\n".join(lines)


def origin_home(app: Starlette) -> str:
    """The origin root: a minimal page with the title, description and icon that catalogs read
    for the origin's listing (the APIs themselves are described in /openapi.json)."""
    import html

    title, description = (html.escape(t) for t in _origin_summary(app))
    return (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        f"<title>{title}</title>"
        f'<meta name="description" content="{description}">'
        f'<meta property="og:title" content="{title}">'
        f'<meta property="og:description" content="{description}">'
        f'<meta property="og:image" content="{SITE}/favicon-192x192.png">'
        f'<link rel="icon" href="{SITE}/favicon.ico">'
        f"</head><body><h1>{title}</h1><p>{description}</p>"
        '<p>Machine-readable: <a href="/llms.txt">/llms.txt</a>, '
        '<a href="/openapi.json">/openapi.json</a>. Docs: '
        f'<a href="{REPO}">{REPO}</a>.</p></body></html>'
    )


def _funding_text(settings: Any, base: str) -> str:
    """How a workspace's credits are funded, as the credits routes' OpenAPI says it: the x402
    prepaid bundle when one is sold (a wallet pays, with no key when keyless sales are on), and
    card checkout when Stripe is configured. Never names a rail this deployment doesn't serve."""
    ways = []
    price = getattr(settings, "x402_bundle_price_usd", None)
    if price and getattr(settings, "x402_pay_to", None):
        n = int(settings.x402_bundle_credits) + int(
            getattr(settings, "x402_bundle_bonus_credits", 0) or 0
        )
        keyless = bool(getattr(settings, "x402_bundle_keyless", False))
        ways.append(
            f"one USDC payment from a wallet (POST {base}/v1/credits/x402/bundle: {n:,} credits "
            f"for ${price}"
            + ("; no key needed, the answer carries one)" if keyless else ", with the key)")
        )
    if getattr(settings, "stripe", None) is not None:
        ways.append(f"a card (POST {base}/v1/credits/checkout)")
    if not ways:
        return "Fund the workspace before calling."
    return "Fund the workspace with " + " or ".join(ways) + "."


def origin_openapi(app: Starlette) -> dict[str, Any]:
    """The origin's `GET /openapi.json`: what agent catalogs index for this origin.

    x402scan registers an endpoint only if it's listed here and reads its price from
    `x-payment-info`; AgentCash indexes every operation listed here for search. So the
    document lists only what an outside agent should call: Hosted's operations, with the
    workspace key and governance headers each one needs. The trial's operations (`/v1/...`
    at the root, a separate free product used from the /try/ page) used to be listed too;
    catalogs described them with Hosted's text, which sent agents to the trial's
    `/v1/chat/completions` with the wrong key. The trial still serves its own routes.
    """
    settings = app.state.hosted_settings
    base = settings.public_base_url
    title, summary = _origin_summary(app)
    read_intro = summary.split(" Inferrail Hosted:")[0] + " " if title != "Inferrail Hosted" else ""
    origin = base.removesuffix(PREFIX)
    guidance = (
        f"Hosted: create a workspace (POST {base}/v1/workspaces), then call "
        f"{base}/v1/chat/completions or {base}/v1/messages with the workspace key, your own "
        "provider key, a work id and a ceiling; full guide at " + base + "/llms.txt."
    )
    read = getattr(app.state, "web_read_settings", None)
    if app.state.discovery_paths and read is not None:
        guidance = (
            f'Web Read: POST {origin}{READ_PREFIX}/v1/page with {{"url": ...}}; pay the '
            f"{'x402 or MPP' if read.mpp else 'x402'} challenge; HTTP 200 "
            "is the page. Send a request_id and retry with it if the "
            f"response is lost (no second charge). Guide: {origin}{READ_PREFIX}/llms.txt. "
            + (
                f"Or as the MCP tool read_page at {origin}{READ_PREFIX}/mcp/ (x402 in _meta). "
                if getattr(read, "mcp", False)
                else ""
            )
        ) + guidance
    finder = getattr(app.state, "finder_settings", None)
    if app.state.discovery_paths and finder is not None:
        guidance = (
            f'Finder: POST {origin}{FIND_PREFIX}/v1/find with {{"need": "..."}} for up to five '
            "paid x402 APIs that fit a task, ranked by 30-day paid usage; pay the "
            f"{_search_rails(finder)} challenge; "
            f"no match is not charged. Guide: {origin}{FIND_PREFIX}/llms.txt. "
        ) + guidance
    pkg = getattr(app.state, "package_settings", None)
    if app.state.discovery_paths and pkg is not None:
        guidance = (
            f'Package Check: POST {origin}{PKG_PREFIX}/v1/check with {{"packages": [{{"ecosystem": '
            '"npm", "name": "...", "version": "..."}]} (1-20) before installing or shipping '
            f"dependencies; pay the {_search_rails(pkg)} challenge; an OSV.dev outage is not "
            f"charged. Guide: {origin}{PKG_PREFIX}/llms.txt. "
        ) + guidance
    robust = getattr(app.state, "robust_settings", None)
    if app.state.discovery_paths and robust is not None:
        guidance = (
            f'Robust Read: POST {origin}{ROBUST_PREFIX}/v1/read with {{"url": ...}} when Web Read '
            "returns upstream_status, no_readable_content or bot_check, or for npm and Stack "
            f"Overflow URLs; pay the {_search_rails(robust)} challenge; a source no method can "
            f"read is not charged. Guide: {origin}{ROBUST_PREFIX}/llms.txt. "
        ) + guidance
    intel_paid = getattr(app.state, "intel_settings", None)
    if app.state.discovery_paths and intel_paid is not None:
        guidance = (
            f"Address Intelligence: GET {origin}{INTEL_PREFIX}/v1/address/0x... for a Base "
            "address's historical x402 payment profile; pay the "
            f"{_search_rails(intel_paid)} challenge; an unobserved address is free (404). The "
            f"aggregate index is free at {origin}{INTEL_PREFIX}/v1/index. Guide: "
            f"{origin}{INTEL_PREFIX}/llms.txt. "
        ) + guidance
    dom = getattr(app.state, "domain_settings", None)
    if app.state.discovery_paths and dom is not None:
        guidance = (
            f'Domain Check: POST {origin}{DOMAIN_PREFIX}/v1/lookup with {{"domain": "..."}} for '
            "DNS records, SPF/DMARC and RDAP registration; pay the "
            f"{_search_rails(dom)} challenge; a resolver outage is not charged. Guide: "
            f"{origin}{DOMAIN_PREFIX}/llms.txt. "
        ) + guidance
    doc: dict[str, Any] = {
        "openapi": "3.1.0",
        "info": {
            "title": title,
            "version": "1",
            "description": read_intro
            + (
                "Also Inferrail Hosted: a dollar budget shared across agents' OpenAI and "
                "Anthropic calls (your own provider key). How to call each: x-guidance."
                if read_intro
                else "Inferrail Hosted: one dollar budget shared by every agent and process that "
                "uses a workspace key, reserved before each OpenAI or Anthropic call, so "
                "parallel agents can't "
                f"overspend a run. Create a workspace free with POST {base}/v1/workspaces; "
                f"{settings.free_runs_per_month} governed runs a month are free. Send calls "
                f"to {base}/v1/chat/completions (OpenAI shape) or {base}/v1/messages "
                "(Anthropic shape) with your own provider key, a work id and a ceiling. "
                f"More runs: USDC over x402 at POST {base}/v1/credits/x402."
            ),
            "x-guidance": guidance,
            "contact": {"name": "Inferrail", "url": REPO},
        },
        "servers": [{"url": origin}],
        "x-agentcash-guidance": {"llmsTxtUrl": base + "/llms.txt"},
        "components": {
            "securitySchemes": {
                "WorkspaceKey": {
                    "type": "apiKey",
                    "in": "header",
                    "name": "x-api-key",
                    "description": f"Workspace key from POST {base}/v1/workspaces. "
                    "'Authorization: Bearer <key>' also works.",
                }
            }
        },
        "paths": _hosted_paths(settings),
    }
    if getattr(app.state, "wallet_key_recovery", False):
        # Listed whenever it's served, not only while keyless sales are on: a buyer who paid
        # with no key must still find how to recover its key after new keyless sales stop.
        doc["paths"][f"{PREFIX}/v1/wallet/key"] = _wallet_key_path()
        doc["components"]["securitySchemes"]["siwx"] = {
            "type": "apiKey",
            "in": "header",
            "name": "SIGN-IN-WITH-X",
            "description": "Sign-In-With-X (CAIP-122) answering the sign-in-with-x challenge "
            "in the 402's PAYMENT-REQUIRED header, signed by the paying wallet. No payment.",
        }
    for provider in app.state.discovery_paths:
        doc["paths"].update(provider())
    read_op = (doc["paths"].get(f"{READ_PREFIX}/v1/page") or {}).get("post")
    if getattr(app.state, "read_credits", False) and read_op:
        # The same read, paid from prepaid workspace credits with an API key instead of x402.
        op = {k: v for k, v in read_op.items() if not k.startswith("x-payment")}
        op.update(
            operationId="webReadWithCredits",
            summary="Scrape a web page to clean markdown, paid from prepaid credits (API key)",
            description=(
                "The same read as POST /read/v1/page, paid from a workspace's prepaid credits: 2 "
                "credits ($0.002) per delivered page, nothing for a page that can't be read. "
                f"{_funding_text(settings, base)} Then calls with 'Authorization: Bearer irw_...' "
                "are paid from the balance. 402 insufficient_credits when the balance is too low."
            ),
            security=[{"WorkspaceKey": []}],
        )
        doc["paths"][f"{READ_PREFIX}/credits/v1/page"] = {"post": op}
    if getattr(app.state, "read_credits", False):
        credit_ops = (
            (PKG_PREFIX, "/v1/check", "packageCheckWithCredits", "package check"),
            (DOMAIN_PREFIX, "/v1/lookup", "domainCheckWithCredits", "domain lookup"),
            (JOBS_PREFIX, "/v1/company", "companyJobsWithCredits", "company lookup"),
            (JOBSEARCH_PREFIX, "/v1/search", "jobsSearchWithCredits", "job search"),
            (TECH_PREFIX, "/v1/detect", "techStackWithCredits", "site analysis"),
            (CONTACTS_PREFIX, "/v1/find", "contactFinderWithCredits", "site with contacts"),
            (ROBUST_PREFIX, "/v1/read", "robustReadWithCredits", "robust read"),
            (INTEL_PREFIX, "/v1/address", "addressIntelligenceWithCredits", "address profile"),
            (SEARCH_PREFIX, "/v1/web", "searchWebWithCredits", "web search"),
        )
        for prefix, path, op_id, what in credit_ops:
            paid_op = (doc["paths"].get(f"{prefix}{path}") or {}).get("post")
            if not paid_op:
                continue
            if prefix == SEARCH_PREFIX and not getattr(app.state, "web_search_credits", False):
                continue
            price = (paid_op.get("x-payment-info") or {}).get("price") or {}
            usd = Decimal(str(price.get("amount", "0.002")))
            n = int(usd * 1000)  # one credit is $0.001, and a credits price is whole credits
            op = {k: v for k, v in paid_op.items() if not k.startswith("x-payment")}
            op.update(
                operationId=op_id,
                summary=f"{paid_op.get('summary', what)} (prepaid credits, API key)",
                description=(
                    f"The same {what} as POST {prefix}{path}, paid from a workspace's prepaid "
                    f"credits: {n} credits (${usd}) per delivered {what}, nothing when it can't be "
                    f"served. {_funding_text(settings, base)} Then call with 'Authorization: "
                    "Bearer irw_...'. 402 insufficient_credits when the balance is too low."
                ),
                security=[{"WorkspaceKey": []}],
            )
            doc["paths"][f"{prefix}/credits{path}"] = {"post": op}
    _add_mpp_offers(doc)
    return doc


MARKET_OPS = (
    (READ_PREFIX, "/v1/page", "readPage", "Read a web page as clean markdown with its metadata",
     "Fetch one public web page and return it as clean, LLM-ready markdown (headings, lists, "
     "links, tables) with its metadata: title, description, canonical URL, authors, published "
     "and modified dates, language. Works for articles, docs, changelogs, product pages and "
     "PDFs (text layer). A blocked, missing or JavaScript-only page returns an error and is not "
     "billed."),
    (PKG_PREFIX, "/v1/check", "checkPackages", "Check package versions for known vulnerabilities",
     "Check up to 20 package versions (npm, PyPI, Go, crates.io, Maven, NuGet, RubyGems, "
     "Packagist) against OSV.dev: advisory ids, CVE aliases, severity, fixed versions and links. "
     "An upstream outage returns an error and is not billed."),
    (DOMAIN_PREFIX, "/v1/lookup", "lookupDomain",
     "Look up a domain's DNS, email policy and registration",
     "DNS records (A, AAAA, CNAME, MX, NS, TXT, SOA, CAA), SPF and DMARC policies, and "
     "registration data from RDAP (registrar, status, created and expiry dates, age, "
     "nameservers, DNSSEC) for one domain. A resolver outage returns an error and is not "
     "billed."),
    (JOBS_PREFIX, "/v1/company", "companyJobs", "Get a company's open jobs from its job board",
     "One company's open jobs, read live from its own job board's public API (Greenhouse, Lever, "
     "Ashby, Workable, SmartRecruiters, Recruitee): title, department, locations, remote, "
     "employment type, salary when posted, posted date and apply URL, filtered by keyword, "
     "location, remote and date. Give a board URL, ats:slug, a domain or a company name. A "
     "company with no public board found returns 404 and is not billed."),
    (JOBSEARCH_PREFIX, "/v1/search", "searchJobs", "Search open jobs across 2,000+ companies",
     "Search open jobs across 2,000+ companies' own job boards (Greenhouse, Lever, Ashby, "
     "Workable, SmartRecruiters, Recruitee) by title keywords, location, remote, posting date, "
     "board type and company, newest first (up to 100 per search). A search with no match "
     "returns 404 and is not billed."),
    (TECH_PREFIX, "/v1/detect", "detectTechStack", "Detect the technologies a website runs",
     "The technologies one website runs (CMS and site builders, frameworks, hosting and CDN, "
     "analytics, ad pixels, marketing, chat, payments, consent, security, auth; 130+), each "
     "with the HTML, header or cookie evidence that matched. A site that can't be read, or "
     "where nothing is recognised, returns an error and is not billed."),
    (CONTACTS_PREFIX, "/v1/find", "findContacts", "Find the contacts a website publishes",
     "Emails, phone numbers and social profiles one website publishes, from its contact, "
     "about, team and imprint pages first, each with the page it was found on, and each email "
     "checked for syntax, mail server (MX), disposable and role addresses. No mailbox is probed. "
     "A site with no contacts, or one that can't be read, returns an error and is not billed."),
)


def market_openapi(app: Starlette) -> dict[str, Any]:
    """`GET /market/openapi.json`: the API-marketplace listing's spec, for import into the
    marketplace (RapidAPI imports OpenAPI 3). The same operations and schemas as the paid
    routes, at their `/market` paths, with no payment or key fields: the marketplace's gateway
    adds its own subscriber keys, and each delivered result adds one to the plan's `results`
    quota (a request that can't be served adds nothing)."""
    source = origin_openapi(app)
    origin = app.state.hosted_settings.public_base_url.removesuffix(PREFIX)
    paths: dict[str, Any] = {}
    for prefix, path, op_id, summary, description in MARKET_OPS:
        paid = (source["paths"].get(f"{prefix}{path}") or {}).get("post")
        if not paid:
            continue
        op = {k: v for k, v in paid.items() if not k.startswith("x-") and k != "security"}
        op.update(
            operationId=op_id,
            summary=summary,
            description=description,
        )
        op.get("responses", {}).pop("402", None)
        paths[f"{prefix}/market{path}"] = {"post": op}
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Inferrail Web Data",
            "version": "1.0.0",
            "description": (
                "Web pages as clean markdown, package vulnerability checks and domain lookups "
                "(DNS, SPF/DMARC, registration). One result per call, billed only when delivered."
            ),
        },
        "servers": [{"url": origin}],
        "paths": paths,
        **({"components": source["components"]} if "components" in source else {}),
    }


_GOVERNANCE_HEADERS = [
    {
        "name": "X-Provider-Api-Key",
        "in": "header",
        "required": True,
        "schema": {"type": "string"},
        "description": "Your own OpenAI or Anthropic key. Sent per call, never stored.",
    },
    {
        "name": "X-Inferrail-Attribute-Work-Id",
        "in": "header",
        "required": False,
        "schema": {"type": "string"},
        "description": "Run id. Every agent and process using the same id shares one budget.",
    },
    {
        "name": "X-Inferrail-Budget-Usd",
        "in": "header",
        "required": False,
        "schema": {"type": "string", "example": "0.50"},
        "description": "Ceiling for the run in USD (max 100). The first value given for a "
        "work id is kept.",
    },
]


def _governed_call(summary: str, required: list[str]) -> dict[str, Any]:
    return {
        "post": {
            "summary": summary,
            "description": "Reserves the call's worst-case cost against the run's shared "
            "ceiling before it is sent to the provider; a call that would exceed it is refused "
            "and never reaches the provider. Provider spend is billed to your own key.",
            "security": [{"WorkspaceKey": []}],
            "parameters": _GOVERNANCE_HEADERS,
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": required,
                            "properties": {name: {} for name in required},
                        }
                    }
                },
            },
            "responses": {
                "200": {"description": "The provider's response, unchanged"},
                "401": {"description": "Missing or invalid workspace key"},
                "402": {
                    "description": "Refused before the provider: the run's ceiling, or the "
                    "workspace's free runs and credits, would be exceeded. Not an x402 "
                    "payment request."
                },
            },
        }
    }


def _hosted_paths(settings: Any) -> dict[str, Any]:
    paths: dict[str, Any] = {
        f"{PREFIX}/v1/workspaces": {
            "post": {
                "summary": "Create an Inferrail Hosted workspace (free)",
                "description": "Returns a workspace key, shown once. Every client using the key "
                "shares one dollar budget, reserved before each provider call. "
                f"{settings.free_runs_per_month} governed runs a month are free.",
                "security": [],
                "responses": {
                    "201": {
                        "description": "Workspace created",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "workspace_id": {"type": "string"},
                                        "api_key": {"type": "string"},
                                        "base_url": {"type": "string"},
                                    },
                                    "required": ["workspace_id", "api_key", "base_url"],
                                }
                            }
                        },
                    },
                    "429": {"description": "Too many workspaces from this address"},
                    "503": {"description": "Workspace creation paused or at capacity"},
                },
            }
        }
    }
    paths[f"{PREFIX}/v1/chat/completions"] = _governed_call(
        "Governed OpenAI-shaped chat completion (shared run budget)", ["model", "messages"]
    )
    paths[f"{PREFIX}/v1/messages"] = _governed_call(
        "Governed Anthropic-shaped message (shared run budget)",
        ["model", "max_tokens", "messages"],
    )
    paths[f"{PREFIX}/v1/workspace"] = {
        "get": {
            "summary": "Workspace usage: governed runs this month, free runs and credits left",
            "security": [{"WorkspaceKey": []}],
            "responses": {"200": {"description": "Usage"}, "401": {"description": "Bad key"}},
        }
    }
    paths[f"{PREFIX}/v1/work/{{work_id}}"] = {
        "get": {
            "summary": "One run's calls, cost and receipts",
            "security": [{"WorkspaceKey": []}],
            "parameters": [
                {"name": "work_id", "in": "path", "required": True, "schema": {"type": "string"}}
            ],
            "responses": {"200": {"description": "The run"}, "401": {"description": "Bad key"}},
        }
    }
    if not settings.x402_pay_to:
        return paths
    paths[f"{PREFIX}/v1/credits/x402"] = {
        "post": {
            "summary": f"Buy {settings.x402_pack_runs:,} governed runs of Inferrail Hosted",
            "description": "Pay with USDC over x402. The 402 challenge needs no key; the paid "
            "request must carry the workspace key the runs are credited to. Each workspace "
            f"gets {settings.free_runs_per_month} governed runs a month free, so buy only once "
            "they are used up (GET /hosted/v1/workspace shows what is left). Using the runs "
            "requires your own OpenAI or Anthropic key, sent per call and never stored.",
            "security": [{"WorkspaceKey": []}],
            "x-payment-info": {
                "price": {
                    "mode": "fixed",
                    "currency": "USD",
                    "amount": settings.x402_pack_price_usd,
                },
                "protocols": [{"x402": {}}],
            },
            "requestBody": {
                "required": False,
                "content": {"application/json": {"schema": {"type": "object", "properties": {}}}},
            },
            "responses": {
                "200": {
                    "description": "Payment settled; runs credited",
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "workspace_id": {"type": "string"},
                                    "governed_runs": {"type": "integer"},
                                    "payment_ref": {"type": "string"},
                                    "status": {"type": "string", "enum": ["settled"]},
                                    "next": {"type": "string"},
                                },
                                "required": ["workspace_id", "governed_runs", "status"],
                            }
                        }
                    },
                },
                "401": {"description": "Missing or invalid workspace key"},
                "402": {"description": "Payment Required"},
            },
        }
    }
    if getattr(settings, "x402_bundle_price_usd", None):
        bonus = int(getattr(settings, "x402_bundle_bonus_credits", 0) or 0)
        n = int(settings.x402_bundle_credits) + bonus
        keyless = bool(getattr(settings, "x402_bundle_keyless", False))
        worth = sys.modules["budget_gateway_service"].bundle_value(
            settings.x402_bundle_price_usd, n
        )
        about = (
            "Optional. One USDC payment over x402 for the "
            "credits the per-request routes charge: a Web Read page is 2 credits, other "
            "tools use their own published credit price, and a failed result costs "
            f"nothing. {worth} "
            "Buy it when your operator's spending policy allows prepaid purchases, or (unless that "
            "policy forbids them) when the "
            "pages you still have to read in your task would cost more than the bundle at $0.002 "
            "each and the bundle fits your budget. Credits don't expire; unused credits aren't "
            "refunded. "
        )
        if bonus:
            about += (
                f"Each bundle also grants {bonus:,} bonus credits at no charge "
                f"({n:,} in all). "
            )
        bundle_ok: dict[str, Any] = {
            "workspace_id": {"type": "string"},
            "credits": {"type": "integer"},
            "paid_credits": {"type": "integer", "description": "With a bonus only."},
            "bonus_credits": {"type": "integer", "description": "Promotional credits granted "
                              "with the purchase at no charge (with a bonus only)."},
            "price_usd": {"type": "string"},
            "payment_ref": {"type": "string"},
            "status": {"type": "string", "enum": ["settled"]},
            "uses": {"type": "string"},
            "next": {"type": "string"},
        }
        refusals: dict[str, Any] = {}
        if keyless:
            # No key needed, so no key is declared: catalogs (AgentCash) read a declared key
            # as required. A key sent anyway must be valid and gets the credits (401 if not).
            about += (
                "No key needed from a wallet that signs for itself: pay with no "
                "Authorization header and the answer carries `api_key`, a key for these "
                "credits, shown once (lost it? sign in with the same wallet at POST "
                f"{PREFIX}/v1/wallet/key). Paying again from the same wallet adds to the same "
                "credits. A smart-contract wallet sends a workspace key (POST "
                f"{PREFIX}/v1/workspaces creates one, no account) as 'Authorization: Bearer "
                "<key>'; a key sent always gets the credits."
            )
            bundle_ok.update(
                api_key={"type": "string", "description": "Only on a purchase with no key "
                         "sent, from a wallet with no keyless credits yet. Shown once."},
                api_key_notice={"type": "string"},
                wallet={"type": "string", "description": "The paying wallet (no key sent)."},
            )  # fmt: skip
            refusals["409"] = {
                "description": "A smart-contract wallet paid with no key: refused before "
                "settlement, nothing charged. Buy with a key."
            }
        else:
            about += (
                "The 402 challenge needs no key; the paid request must carry the workspace "
                "key the credits go to (POST /hosted/v1/workspaces creates one, no account)."
            )
        paths[f"{PREFIX}/v1/credits/x402/bundle"] = {
            "post": {
                "summary": f"Buy a prepaid bundle of {n:,} credits ({n // 2:,} Web Read pages)",
                "description": about,
                "security": [] if keyless else [{"WorkspaceKey": []}],
                "x-payment-info": {
                    "price": {
                        "mode": "fixed",
                        "currency": "USD",
                        "amount": settings.x402_bundle_price_usd,
                    },
                    "protocols": [{"x402": {}}],
                    # schema.org's Offer.includesObject: what that price buys
                    "includesObject": {"amountOfThisGood": n // 2, "unitText": "page"},
                },
                "requestBody": {
                    "required": False,
                    "content": {
                        "application/json": {"schema": {"type": "object", "properties": {}}}
                    },
                },
                "responses": {
                    "200": {
                        "description": "Payment settled; credits added",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": bundle_ok,
                                    "required": ["workspace_id", "credits", "status"],
                                }
                            }
                        },
                    },
                    "401": {
                        "description": "Invalid workspace key"
                        if keyless
                        else "Missing or invalid workspace key"
                    },
                    "402": {"description": "Payment Required"},
                    **refusals,
                    "503": {"description": "A sales limit is reached; nothing is charged"},
                },
            }
        }
    return paths


def _wallet_key_path() -> dict[str, Any]:
    """Key recovery for credits bought with no key: Sign-In-With-X, never a payment. Declared
    with the `siwx` security scheme, which AgentCash reads as sign-in (it signs automatically)."""
    return {
        "post": {
            "summary": "Get a new API key for the credits your wallet bought with no key",
            "description": "No payment, ever. Without a SIGN-IN-WITH-X header the answer is "
            "a 402 whose PAYMENT-REQUIRED offers no payment (`accepts: []`), only a "
            "sign-in-with-x challenge valid for 5 minutes; sign it with the wallet that paid "
            "and send it back. The answer is a new key for that wallet's credits (any earlier "
            "key stops working). Each sign-in works once.",
            "security": [{"siwx": []}],
            "responses": {
                "200": {
                    "description": "A new key for the wallet's credits",
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "workspace_id": {"type": "string"},
                                    "wallet": {"type": "string"},
                                    "api_key": {"type": "string"},
                                    "api_key_notice": {"type": "string"},
                                    "credits_remaining": {"type": "integer"},
                                },
                                "required": ["workspace_id", "api_key", "credits_remaining"],
                            }
                        }
                    },
                },
                "400": {"description": "Unreadable sign-in"},
                "401": {"description": "Invalid, expired or already used sign-in"},
                "402": {"description": "Sign-in required (no payment is offered)"},
                "404": {"description": "This wallet bought no credits without a key"},
            },
        }
    }


def settings_from_env(hosted_mod: ModuleType) -> Any:
    env = dict(os.environ)
    env.setdefault("BG_MOUNT_PREFIX", PREFIX)
    if env["BG_MOUNT_PREFIX"] != PREFIX:
        raise RuntimeError(f"BG_MOUNT_PREFIX must be {PREFIX} when cohosted")
    return hosted_mod.Settings.from_env(env)


if __name__ == "__main__":
    import uvicorn

    mods = load_modules()
    mods[0].configure_logging()
    application = create_combined_app(
        Path(os.environ.get("COST_GATEWAY_DATA_DIR", "/tmp/inferrail_cost_gateway")),
        settings_from_env(mods[1]),
        modules=mods,
    )
    uvicorn.run(
        application,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8423")),
        log_level="warning",
        proxy_headers=True,
        forwarded_allow_ips="*",
        workers=1,
    )
