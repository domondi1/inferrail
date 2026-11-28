"""A product sold through an API marketplace that bills its own subscribers (RapidAPI and the
marketplaces built the same way).

The marketplace's gateway forwards each subscriber's request with a per-API proxy secret in a
header (RapidAPI: `X-RapidAPI-Proxy-Secret`). A request carrying the right secret was paid for by
the marketplace's subscriber, so it is served with no x402, MPP or credits step; anything else is
refused before any work is done. Mounted at `<mount_prefix>/market` only when a secret is set.

Charged only on delivery here too: the marketplace's plans meter a custom quota (`results`),
which this rail increments with the response header `X-RapidAPI-Billing: results=<units>` only
when the result is delivered. A page that can't be read, a resolver outage or an invalid request
adds nothing to the subscriber's usage.
"""

from __future__ import annotations

import hmac
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

QUOTA = "results"  # the custom quota object the marketplace plans meter


@dataclass(frozen=True)
class Market:
    """One marketplace listing: its gateway's proxy secret and the header it is sent in."""

    secret: str
    name: str = "rapidapi"
    header: str = "x-rapidapi-proxy-secret"
    billing_header: str = "X-RapidAPI-Billing"


def authorized(market: Market, request: Request) -> bool:
    sent = request.headers.get(market.header, "")
    return bool(sent) and hmac.compare_digest(sent.encode(), market.secret.encode())


def build(
    *,
    task: Any,
    market: Market,
    event: Callable[[str, str], None] = lambda *_: None,
) -> FastAPI:
    """The marketplace sub-app (mount it at "/market")."""
    if len(market.secret) < 16:
        raise ValueError("marketplace proxy secret is too short")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    noun = getattr(task, "result_noun", "page")

    async def deliver(body: Any, request: Request) -> JSONResponse:
        if not authorized(market, request):
            event("market", "refused_unauthorized")
            return JSONResponse(
                {"error": "marketplace_only", "charged": False,
                 "detail": "this route is served only through the API marketplace's gateway"},
                status_code=401,
            )  # fmt: skip
        units = task.units(body) if task.units else 1
        event("market", "attempt")
        status, row = await task.deliver(body, event)
        if status != 200:
            event("market", "refused_free")
            return JSONResponse({**row, "charged": False}, status_code=status)
        row = {**row, "receipt": {"rail": market.name, "product": noun, "results_billed": units,
                                  "request_id": getattr(body, "request_id", None)}}  # fmt: skip
        row.pop("bytes", None)
        event("market", "delivered")
        return JSONResponse(row, headers={market.billing_header: f"{QUOTA}={units}"})

    async def post(body: Any, request: Request) -> JSONResponse:
        return await deliver(body, request)

    post.__annotations__["body"] = task.request_model
    app.post(task.path)(post)
    return app
