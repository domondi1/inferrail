"""Web Read paid from prepaid Inferrail credits with an API key (no wallet, no per-request signing).

Mounted at `<mount_prefix>/credits` when the host passes a `credits` adapter (Inferrail Hosted's
workspace ledger, see `budget_gateway/cohost.py`). A caller sends its workspace key as
`Authorization: Bearer irw_...` or `x-api-key: irw_...`. Each delivered page costs
`units_per_result` credits ($0.001 each, so 2 credits = $0.002). Credits are bought with
`POST /hosted/v1/credits/x402` (USDC) or, where the deployment enables card payments,
`POST /hosted/v1/credits/checkout`.

Charged only on delivery: the credits are held while the page is read, billed when it is
delivered and released when it is not. The same key, URL(s) and `request_id` within the
recovery window return the stored result again without a second charge.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

log = logging.getLogger("inferrail.web_read.credits")


class Credits(Protocol):
    """What the host provides: Hosted's workspace ledger, behind a narrow interface."""

    units_per_result: int
    top_up: dict[str, str]  # how to buy credits: {"x402": url, "card": url?, "create_key": url}

    def authenticate(self, api_key: str) -> str | None: ...
    def hold(
        self, workspace_id: str, ref: str, units: int, fresh_after_s: float | None = None
    ) -> tuple[str, int]: ...
    def finish(self, ref: str, delivered: bool) -> None: ...


class ResultStore:
    """Delivered results by spend ref, so a retry is answered without a second charge."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS results (ref TEXT PRIMARY KEY, body TEXT, at REAL)"
        )
        self._lock = threading.Lock()

    def put(self, ref: str, row: dict[str, Any], max_age_s: float | None = None) -> None:
        with self._lock:
            if max_age_s is not None:  # expire on every write too, not only when a retry reads
                self._db.execute("DELETE FROM results WHERE at < ?", (time.time() - max_age_s,))
            self._db.execute(
                "INSERT OR REPLACE INTO results VALUES (?,?,?)", (ref, json.dumps(row), time.time())
            )

    def get(self, ref: str, max_age_s: float) -> dict[str, Any] | None:
        with self._lock:
            self._db.execute("DELETE FROM results WHERE at < ?", (time.time() - max_age_s,))
            hit = self._db.execute("SELECT body FROM results WHERE ref=?", (ref,)).fetchone()
        return json.loads(hit[0]) if hit else None


# Integrations that label their requests (`x-inferrail-source`), counted per channel in the
# funnel. A fixed set, so no caller-chosen text ever reaches the stats.
SOURCES = frozenset(
    {"dify", "mcp-local", "mcp-hosted", "ai-sdk", "n8n", "langchain", "llama-index", "skill",
     "plugin"}
)


def _source(request: Request) -> str | None:
    value = request.headers.get("x-inferrail-source", "").strip().lower()
    return value if value in SOURCES else None


def _api_key(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get("x-api-key", "").strip()


def spend_ref(task: Any, workspace: str, idem: str) -> str:
    """The ledger's name for one result bought by one workspace: a retry maps to the same one."""
    prefix = getattr(task, "credits_ref", "web-read")
    return f"{prefix}:" + hashlib.sha256(f"{workspace}\n{idem}".encode()).hexdigest()[:40]


def build(
    *,
    task: Any,
    credits: Credits,
    price_usd: str,
    data_dir: Path,
    recovery_s: float,
    allow_get: bool,
    event: Callable[[str, str], None],
    per_result_elsewhere: str | None = None,
) -> FastAPI:
    """The credits sub-app (mount it at "/credits"). `event` is Web Read's funnel counter.
    `per_result_elsewhere` is how to buy one result with no key (the per-result paid route), said
    next to the ways to add credits once a key can't pay for another result."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    noun = getattr(task, "result_noun", "page")
    per_result = getattr(task, "credits_per_result", None) or credits.units_per_result
    again = "read the page again" if noun == "page" else f"get a new {noun}"
    # When a key can't pay for another result: both ways on, so a buyer is never left without
    # one. Some x402 clients don't show the body of a 402 that has no payment offer, so the last
    # result a key can pay for says it too.
    used_up = {
        "add_credits": credits.top_up,
        **({"or_pay_per_result": per_result_elsewhere} if per_result_elsewhere else {}),
    }
    results = ResultStore(data_dir / "credit_results.sqlite3")
    app.state.results = results
    recovery = max(recovery_s, 600.0)

    def need_key(detail: str) -> JSONResponse:
        return JSONResponse(
            {"error": "workspace_key_required", "charged": False, "detail": detail,
             "price_usd": price_usd, "credits_per_result": per_result,
             "get_started": credits.top_up},
            status_code=401,
        )  # fmt: skip

    async def deliver(body: Any, request: Request) -> JSONResponse:
        key = _api_key(request)
        if not key:
            event("credits", "challenge")
            return need_key("Send your Inferrail workspace key as 'Authorization: Bearer irw_...'.")
        workspace = credits.authenticate(key)
        if workspace is None:
            event("credits", "bad_key")
            return need_key("This workspace key is not valid.")
        units = (task.units(body) if task.units else 1) * per_result
        ever_paid = getattr(credits, "paid", None)
        trial_ok = getattr(task, "trial_ok", True)
        if not trial_ok and ever_paid is not None and not ever_paid(workspace):
            # Free trial credits don't cover a result with a supplier cost; nothing is held.
            event("credits", "trial_excluded")
            return JSONResponse(
                {"error": "insufficient_credits", "charged": False, "credits_needed": units,
                 "paid_credits_remaining": 0,
                 "detail": f"free trial credits don't cover a {noun}; add credits by card, "
                           "then retry",
                 "top_up": credits.top_up},
                status_code=402,
            )  # fmt: skip
        idem = task.idem(body)
        ref = spend_ref(task, workspace, idem)
        stored = results.get(ref, recovery)
        if stored is not None:  # a retry within the recovery window: the same result, free
            event("credits", "recovered")
            stored["receipt"] = {**stored.get("receipt", {}), "recovered": True}
            return JSONResponse(stored, headers={"x-inferrail-recovered": "1"})
        # Past the window the same request is a new read (as on the per-page route), so
        # re-reading a page never strands credits.
        state, balance = credits.hold(workspace, ref, units, fresh_after_s=recovery)
        if state == "billed":  # delivered within the window, but its stored result is gone
            return JSONResponse(
                {"error": "already_paid", "charged": False,
                 "detail": "this request was already delivered and paid in the last "
                           f"{int(recovery)}s; send a new request_id to {again} now"},
                status_code=409,
            )  # fmt: skip
        if state == "busy":
            return JSONResponse(
                {"error": "in_progress", "charged": False,
                 "detail": f"this {noun} is still in progress; retry shortly"},
                status_code=409,
            )  # fmt: skip
        source = _source(request)
        # Per-workspace channel marks for the operator report (payload-free: a workspace id, a
        # day and a kind), so a channel's keys can be followed to funding and repeat use.
        mark = getattr(credits, "mark", None) if source else None
        if state == "insufficient":
            event("credits", "insufficient")
            if mark is not None:
                mark(workspace, f"source:{source}:no_credits")
            return JSONResponse(
                {"error": "insufficient_credits", "charged": False, "credits_needed": units,
                 "credits_remaining": balance, "top_up": credits.top_up,
                 **({"or_pay_per_result": per_result_elsewhere} if per_result_elsewhere else {})},
                status_code=402,
            )  # fmt: skip
        # Order matters: the answer is stored before the credits are billed, so a customer never
        # pays for a result a retry can't return. Anything that fails before then releases them.
        billed = False
        try:
            event("credits", "attempt")
            status, row = await task.deliver(body, event)
            if status == 200:
                row = answer(row, units, balance, body, request)
                results.put(ref, row, recovery)
                credits.finish(ref, True)
                billed = True
        finally:
            if not billed:
                credits.finish(ref, False)
        if not billed:
            event("credits", "refused_free")
            return JSONResponse({**row, "charged": False}, status_code=status)
        try:  # counting never changes an answer that is already paid for
            count(workspace, row, source, mark, request)
        except Exception:
            log.exception("credits bookkeeping failed after a delivery")
        return JSONResponse(row)

    def answer(
        row: dict[str, Any], units: int, balance: int, body: Any, request: Request
    ) -> dict[str, Any]:
        """The delivered result with its receipt, as sent and as stored for a retry."""
        row = {**row, "receipt": {"rail": "credits", "product": noun, "credits_charged": units,
                                  "credits_remaining": balance, "price_usd": price_usd,
                                  "request_id": getattr(body, "request_id", None)}}  # fmt: skip
        if request.scope.get("inferrail.siwx_credits"):  # served for a wallet sign-in
            row["receipt"]["paid_with"] = (
                "prepaid credits held by the signing wallet (no payment was taken)"
            )
            if request.scope.get("inferrail.signed_payment"):  # it signed a payment, not a sign-in
                row["receipt"]["signed_payment"] = "not submitted: nothing was charged to it"
        row.pop("bytes", None)
        if balance < per_result:  # this key can't pay for another result
            row["credits_used_up"] = used_up
        return row

    def count(
        workspace: str, row: dict[str, Any], source: str | None, mark: Any, request: Request
    ) -> None:
        if "credits_used_up" in row:
            event("credits", "used_up_shown")
        # A workspace that has only ever had free trial credits is not a paying customer yet:
        # its deliveries are counted apart, so trial use never reads as paid conversion.
        paid = getattr(credits, "paid", None)
        bought = paid(workspace) if paid is not None else True
        event("credits", "delivered" if bought else "trial_delivered")
        if source:
            event("channel", f"{source}:{'credits' if bought else 'trial'}_delivered")
        if mark is not None:
            mark(workspace, f"source:{source}:delivered")
        if bought:
            # One payload-free mark per paying workspace and UTC day: its first day is its first
            # prepaid read, a second day is repeat prepaid use (God Mode, operator report).
            day_mark = getattr(credits, "mark", None)
            if day_mark is not None:
                day_mark(workspace, "prepaid_read")
            if request.headers.get("x-inferrail-prepaid", "").strip().lower() == "credits":
                event("prepaid_client", "credits")

    async def page_post(body: Any, request: Request) -> JSONResponse:
        return await deliver(body, request)

    page_post.__annotations__["body"] = task.request_model
    app.post(task.path)(page_post)
    if allow_get:

        @app.get(task.path, include_in_schema=False)
        async def page_get(request: Request) -> JSONResponse:
            try:
                body = task.request_model.model_validate(dict(request.query_params))
            except Exception:
                return JSONResponse({"error": "invalid_request", "charged": False}, status_code=422)
            return await deliver(body, request)

    return app
