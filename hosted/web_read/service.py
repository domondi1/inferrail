"""Inferrail Web Read: a paid, per-page web reader for agents over x402.

`POST /v1/page {"url": ...}` returns the page's readable content as markdown, its title, word
count, a SHA-256 of the returned content and a receipt. It costs `READ_PRICE_USD` (default
$0.002) in USDC on Base, paid with x402. **The buyer pays only for a delivered page:** the
payment settles only after the page has been fetched and converted. A refusal (robots.txt, a
non-public address, a non-text page, too large, an upstream error or timeout) returns an error
and nothing is charged.

No third-party data supplier: pages are fetched directly from the public web, honoring
robots.txt with an identifying user agent (see fetch.py). The ledger keeps the URL, sizes, a
content hash and the payment reference.

**Recover matching paid requests within the recovery window.** Standard x402 clients sign a
fresh payment when they retry after a
lost response. A delivered result supports recovery for `READ_RECOVERY_S` (default 10 minutes,
with lazy expiration cleanup), keyed by payer, URL and `request_id`. The same wallet sending
the same request in that window, with any valid signature, gets the stored page back and that
payment is never settled.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import hashlib
import importlib.util
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, WithJsonSchema, field_validator
from pydantic.json_schema import SkipJsonSchema

HERE = Path(__file__).resolve().parent
MAINNET, TESTNET = "eip155:8453", "eip155:84532"
# Extra x402 networks Web Read can also accept, each with its own receiving address. Off unless
# READ_X402_EXTRA_NETWORKS lists them; mainnet ones also need READ_X402_EXTRA_MAINNET_APPROVED=1.
# (The SDK has no default USDC for Polygon's testnet, so Polygon is mainnet only.)
POLYGON_MAINNET = "eip155:137"
SOLANA_MAINNET = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
SOLANA_DEVNET = "solana:EtWTRABZaYq6iMfeYKouRu166VU2xqa1"
EXTRA_NETWORKS = {POLYGON_MAINNET: "evm", SOLANA_MAINNET: "svm", SOLANA_DEVNET: "svm"}
EXTRA_MAINNETS = frozenset({POLYGON_MAINNET, SOLANA_MAINNET})
log = logging.getLogger("inferrail.web_read")


def _sibling(name: str) -> Any:
    key = f"web_read_{name}"
    if key not in sys.modules:
        spec = importlib.util.spec_from_file_location(key, HERE / f"{name}.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[key] = module
        spec.loader.exec_module(module)
    return sys.modules[key]


extract = _sibling("extract")
meta = _sibling("meta")
fetch = _sibling("fetch")
mpp_rail = _sibling("mpp_rail")
commerce_events = _sibling("commerce_events")
bundle_offers = _sibling("bundle_offers")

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
        # What the page declares about itself; null (authors: []) when it doesn't say.
        "metadata": {
            "type": "object",
            "properties": {
                "description": {"type": ["string", "null"]},
                "canonical_url": {"type": ["string", "null"]},
                "authors": {"type": "array", "items": {"type": "string"}},
                "published_at": {"type": ["string", "null"]},
                "modified_at": {"type": ["string", "null"]},
                "language": {"type": ["string", "null"]},
                "site_name": {"type": ["string", "null"]},
                "image": {"type": ["string", "null"]},
                "type": {"type": ["string", "null"]},
            },
        },
        "receipt": {
            "type": "object",
            "properties": {
                "payment_ref": {"type": "string"},
                "price_usd": {"type": "string"},
                "request_id": {"type": "string"},
            },
        },
    },
    "required": ["url", "final_url", "content_markdown", "word_count", "content_sha256"],
}
# Echoed by the buyer in its payment and forwarded to the facilitator: it must stay within the
# facilitator's schema (500 characters, x402_contract.py; a 501-character one refused every
# verify on 2026-11-23) and within OFFER_DESCRIPTION_MAX, the longest one that settled sales.
# It is also what the CDP Bazaar's task search ranks, so it opens with the task phrase agents
# search for ("read a web page", "URL"). Richer wording lives in OpenAPI and the guides.
DESCRIPTION = (
    "Read a web page or text-layer PDF by URL: URL to Markdown for AI agents. Returns clean "
    "Markdown with title, authors, dates, language and a content hash, to extract website "
    "content for research, quotes and citations. $0.002 per delivered page; robots refusals, "
    "bot checks and upstream failures (403, 404, 5xx) are free."
)
# The longest offer description the CDP facilitator has accepted for a settled sale. Its schema
# allows 500 (x402_contract.description_limit()); a test keeps every task under both.
OFFER_DESCRIPTION_MAX = 373

# Short form for the MPP challenge (an HTTP header): what the page is and how it's charged.
MPP_DESCRIPTION = (
    "Read one public web page as clean markdown with a content hash and receipt. Charged "
    "only when the page is delivered: a 403, 404 or 5xx from the site costs nothing, and "
    "matching paid requests can be recovered within the recovery window."
)


class PageRequest(BaseModel):
    url: str = Field(..., max_length=2048, description="Public http(s) URL to read")
    # Published as a plain optional string: a catalog that reads the request contract from the
    # schema (required fields, types) read `anyOf: [string, null]` as a partial contract.
    request_id: Annotated[str | None, WithJsonSchema({"type": "string", "maxLength": 128})] = Field(
        None,
        max_length=128,
        description="Your id, echoed back. Retrying with the same url and request_id within the "
        "recovery window returns the paid page without a second charge.",
    )
    # Firecrawl's scrape field. With ["markdown"] the page comes back in Firecrawl's response
    # shape ({"success": true, "data": {"markdown", "metadata"}}), so code that reads Firecrawl's
    # response reads ours. Left out, the response is unchanged. Any other format fails validation
    # when the paid request arrives, before delivery, so it is never settled (the unpaid probe still
    # gets the offer, as every probe does). A GET may send formats=markdown. Documented in the
    # guide (llms.txt), not the schema (below).
    # Kept out of the published schema: the offer's Bazaar schema is echoed to the facilitator and
    # pinned to the one that settled sales (test_x402_verify_request), so it must not change.
    formats: SkipJsonSchema[list[Literal["markdown"]] | None] = Field(None, max_length=1)

    @field_validator("formats", mode="before")
    @classmethod
    def _one_format_from_a_query(cls, value: Any) -> Any:
        """A GET's query string carries formats=markdown as a plain string."""
        return [value] if isinstance(value, str) else value


def firecrawl_shape(row: dict[str, Any]) -> dict[str, Any]:
    """The delivered page in Firecrawl's scrape shape. Every other field stays at the top level
    (receipt, hash, word count, the ledger's fields); only content_markdown moves to
    data.markdown, so the page isn't sent twice. Metadata keeps ours and adds Firecrawl's names."""
    out = {k: v for k, v in row.items() if k != "content_markdown"}
    ours = row.get("metadata") or {}
    authors = ours.get("authors") or []
    meta = {**ours, "title": row.get("title", ""), "description": ours.get("description"),
            "language": ours.get("language"), "sourceURL": row["url"], "url": row["final_url"],
            "statusCode": 200, "ogImage": ours.get("image"), "ogSiteName": ours.get("site_name"),
            "publishedTime": ours.get("published_at"), "modifiedTime": ours.get("modified_at"),
            "author": ", ".join(authors) if authors else None}  # fmt: skip
    return {"success": True, "data": {"markdown": row["content_markdown"], "metadata": meta}, **out}


@dataclass(frozen=True)
class Task:
    """What one paid request buys. The payment flow around it is the same for every task: x402
    and MPP offers, validate then deliver then settle, recovery of a paid result without a second
    charge, and the funnel. Only these parts differ (Web Read's page is the default task)."""

    path: str  # route under the mount prefix, e.g. "/v1/page"
    request_model: type[BaseModel]
    service_name: str  # the product name in our own events, OpenAPI and guides
    description: str  # x402 offer and discovery text
    mpp_description: str  # short form for the MPP challenge header
    tags: list[str]
    input_example: dict[str, Any]
    output_example: Callable[[str], dict[str, Any]]  # price_usd -> example response
    output_schema: dict[str, Any]
    idem: Callable[[Any], str]  # retry identity of a request (never stores its content)
    deliver: Callable[[Any, Callable[[str, str], None]], Awaitable[tuple[int, dict[str, Any]]]]
    # (url, final_url, bytes, words, sha256) recorded per sale; never a request's private content
    ledger_fields: Callable[[dict[str, Any]], tuple[Any, ...]]
    guide: Callable[[Settings], str]  # /llms.txt
    # What one delivery costs us before the buyer's transfer is broadcast (a paid supplier call).
    # Above zero, a sale is held to the unpaid-cost controls in `mpp_purchase`.
    unit_cost_usd: Decimal = Decimal(0)
    # How many units of the price one valid request buys (Web Read's batch: one per page). None
    # means one: the price is fixed. A task with units has its request validated before any
    # offer is made, and every offer, check, receipt and settlement is for units x price.
    units: Callable[[Any], int] | None = None
    # The output schema published in the 402's discovery extension (echoed by the buyer to the
    # facilitator). None means output_schema; either way it is made facilitator-safe first.
    discovery_schema: dict[str, Any] | None = None
    # The name discovery indexes (CDP Bazaar `serviceName`, at most 32 characters) show and rank,
    # phrased as the task agents search for. None means service_name.
    listing_name: str | None = None
    # What one paid result is called in buyer-facing text ("page", "package check", ...), and the
    # namespace of its credit holds in the workspace ledger (Web Read's existing refs stay valid).
    result_noun: str = "page"
    credits_ref: str = "web-read"
    # Credits one delivered result costs on the API-key rail. None means the host's default
    # (Web Read's page price); a task priced differently (Web Search) sets its own.
    credits_per_result: int | None = None
    # Whether free trial credits may pay for it. False for a task with a per-result supplier cost
    # (Web Search's search supplier, Robust Read's renderer), so a trial never costs us money.
    trial_ok: bool = True
    # A free check before any offer: (status, error row) when a paid request would certainly be
    # refused without doing the work (Web Read: an unsupported or non-public URL, or robots.txt
    # disallows it), else None. The buyer gets the refusal instead of a 402, so no payment is
    # authorized for a page that can't be read. Must never do the paid work itself.
    preflight: Callable[[Any], Awaitable[tuple[int, dict[str, Any]] | None]] | None = None
    # The paid MCP tool (<prefix>/mcp, on with <PREFIX>MCP=1 and x402): its name, server title and
    # description. Defaults are Web Read's, so its tool and MCP Registry entry are unchanged.
    mcp_tool: str = "read_page"
    mcp_title: str = "Inferrail Web Read"
    mcp_server_name: str = "inferrail-web-read"
    mcp_description: str | None = None
    # Mention the prepaid credit bundle (when the host sells one) where a paying agent reads:
    # the unpaid 402's JSON body and each paid result. Only for a task whose "up to N" claim the
    # bundle supports: Web Read's standard page.
    prepaid_offer: bool = False


def _trial_note(task: Any, credits: Any) -> str:
    """", which includes N free trial credits" when the host grants a trial on new keys and the
    trial can pay for this task; else ""."""
    trial = int(getattr(credits, "trial_credits", 0) or 0)
    if not trial or not getattr(task, "trial_ok", True):
        return ""
    return f", which includes {trial} free trial credits"


def credits_for(task: Any, credits: Any) -> int:
    """Credits one delivered result of `task` costs (one credit is $0.001). `credits` is the
    host's Credits, or just a flag where only the wording is needed (Web Read's default: 2)."""
    return getattr(task, "credits_per_result", None) or getattr(credits, "units_per_result", 2)


def listed_description(
    settings: Any, task: Any, credits: Any, tiers: tuple[Any, ...] = ()
) -> str:
    """The offer and Bazaar description, naming the prepaid bundle while it is on sale.

    The Bazaar indexes the per-page route (agents' task search and Wallet MCP read this text before
    any payment), while the bundle's own route is listed only after its first sale. So the
    per-page text ends with the bundle's live terms, after the task phrases search ranks. Added only
    when the whole stays within OFFER_DESCRIPTION_MAX (the longest text that has settled sales);
    otherwise the description is unchanged. The offer itself (amount, address, network) never is."""
    base = task.description
    bundle = getattr(credits, "bundle", None)
    on_sale = getattr(task, "prepaid_offer", False) and bundle
    if not (on_sale and prepaid_note(settings, task, credits)):
        return base
    price, n = bundle
    dollars = f"{Decimal(str(price)):f}".rstrip("0").rstrip(".")
    pages = n // credits_for(task, credits)
    text = f"{base} Or prepay ${dollars} for {pages:,} {task.result_noun}s"
    for t in tiers[1:]:  # smaller bundles, only when this route's own 402 offers them
        more = f", ${t.price_usd} for {t.total // credits_for(task, credits):,}"
        if len(text) + len(more) < OFFER_DESCRIPTION_MAX:
            text += more
    text += "."
    return text if len(text) <= OFFER_DESCRIPTION_MAX else base


def mcp_price_note(settings: Any, task: Any, credits: Any) -> str:
    """The price, and the prepaid bundle while it is on sale, for the hosted MCP tool's
    description: its x402 offer is the single result's only, and nothing else there says more."""
    noun = task.result_noun
    text = f" ${settings.price_usd} per delivered {noun}."
    if not prepaid_note(settings, task, credits):
        return text
    price, n = credits.bundle
    count = n // credits_for(task, credits)
    worth = _sibling("bundle_offers").volume(price, count, settings.price_usd)
    if worth["cheaper_above"] is None:
        return text
    dollars = f"{Decimal(str(price)):f}".rstrip("0").rstrip(".")
    return (
        f"{text} For more than {worth['cheaper_above']:,} {noun}s, prepaying is cheaper: "
        f"${dollars} for {count:,} (${worth['usd_each_if_all_used']} each if you use them "
        f"all), bought with {credits.top_up['x402_bundle']}, only if your operator allows "
        "prepaying."
    )


def prepaid_note(settings: Any, task: Any, credits: Any) -> dict[str, str] | None:
    """The prepaid credit bundle, said where an agent paying per page already reads: the unpaid
    402's JSON body and each paid result. Additive: the x402 offer (PAYMENT-REQUIRED header), the
    MPP challenge and the price are untouched, and per-page buying stays exactly as it is. A
    suggestion with its condition, never a default: a wallet balance is not authorization;
    prepaying is for an operator who allows it, or when it can't cost more than paying per page."""
    bundle = getattr(credits, "bundle", None)
    top_up = getattr(credits, "top_up", None) or {}
    if not (getattr(task, "prepaid_offer", False) and bundle and "x402_bundle" in top_up):
        return None
    from urllib.parse import urlsplit

    price, n = bundle
    dollars = f"{Decimal(str(price)):f}".rstrip("0").rstrip(".")
    per = credits_for(task, credits)
    # Break-even: how many paid reads cost what one bundle costs.
    even = int(Decimal(str(price)) / Decimal(str(settings.price_usd)))
    url = urlsplit(settings.resource_url)
    reads = f"{url.scheme}://{url.netloc}{settings.mount_prefix}/credits{task.path}"
    new_key = f"(a new key: {top_up.get('create_key', 'see the pricing page')})"
    recover = getattr(credits, "keyless_recover", None)
    if recover:  # keyless sales on: the paying wallet needs no key first
        buy = (
            f"{top_up['x402_bundle']} from your wallet with no key: the answer includes an "
            f"API key for the credits, shown once (lost it? sign in with the same wallet at "
            f"{recover}). A smart-contract wallet sends a workspace key as 'Authorization: "
            f"Bearer irw_...' {new_key}"
        )
    else:
        buy = (
            f"{top_up['x402_bundle']}, with a workspace key as 'Authorization: Bearer "
            f"irw_...' {new_key}"
        )
    noun = task.result_noun
    if recover:
        keep = (
            "the credits never expire and the paying wallet can always get a new key by "
            "signing in"
        )
        unsure = (
            f"don't pay again: sign in with the same wallet at {recover} for a key to its "
            "credits"
        )
    else:
        keep = "you can keep the key (the credits never expire)"
        unsure = "don't pay again: the workspace ledger shows whether it settled"
    then = (
        f"POST {reads} with that key: {per} credits per delivered {noun}, nothing for a {noun} "
        "that isn't delivered"
    )
    if recover and getattr(settings, "siwx_credits", "off") == "on" and settings.x402:
        # Credits bought with no key belong to the wallet, and this route serves them to it.
        here = f"{url.scheme}://{url.netloc}{settings.mount_prefix}{task.path}"
        then = (
            f"keep calling POST {here} as now: a client that signs in with the paying wallet "
            f"(the sign-in-with-x offer in this route's 402; AgentCash does it automatically) "
            f"is served from the credits, {per} per delivered {noun}, with no key and no "
            f"payment. Or {then}"
        )
    return {
        "summary": f"Retrieve up to {n // per:,} supported public webpages or documents for "
        f"${dollars} in retrieval costs. Individual reads remain available at "
        f"${settings.price_usd}.",
        "buy": buy,
        "then": then,
        "only_if": f"your operator's spending policy allows prepaid purchases, or (unless that "
        f"policy forbids them) the {noun}s "
        f"you still have to read in this task would cost more than ${dollars} at "
        f"${settings.price_usd} each (over {even:,}) and ${dollars} fits your budget: then "
        f"prepaying never spends more than paying per {noun}; {keep}; "
        f"unused credits aren't refunded. Otherwise keep paying per {noun} here: nothing "
        "changes.",
        "if_it_fails": f"A purchase refused or failed before it settled charged nothing: keep "
        f"paying per {noun} here. If you can't tell whether it settled, {unsure}.",
    }


def entitlement_note(
    settings: Any, task: Any, credits: Any, payer: str | None
) -> dict[str, Any] | None:
    """What the wallet that just paid for this page already holds here, told only to that wallet
    in its own paid answer: the credits of the workspace it bought without a key (keyless
    bundle), so it can read on those instead of buying more. `payer` is the EIP-3009 `from` of a
    payment the facilitator verified and that settled (an unsettled payment gets the 402 instead),
    so only the wallet's owner can see it. Never in an unpaid 402, never for an address a caller
    merely names, and never for a keyed workspace a wallet once topped up. Best effort: any
    failure of the lookup leaves the paid answer exactly as it would have been."""
    lookup = getattr(credits, "wallet_credits", None)
    if not (getattr(task, "prepaid_offer", False) and callable(lookup) and payer):
        return None
    if not payer.startswith("0x"):
        return None
    try:
        held = int(lookup(payer) or 0)
    except Exception:  # noqa: BLE001 -- optional: the page was delivered and paid for
        log.warning("entitlement lookup failed; paid answer unchanged", exc_info=True)
        return None
    per = credits_for(task, credits)
    if held < per:
        return None
    from urllib.parse import urlsplit

    url = urlsplit(settings.resource_url)
    reads = f"{url.scheme}://{url.netloc}{settings.mount_prefix}/credits{task.path}"
    recover = getattr(credits, "wallet_key_url", None)
    return {
        "credits_remaining": held,
        "summary": f"This wallet already holds {held:,} prepaid credits here (enough for "
        f"{held // per:,} {task.result_noun}s); you do not need to buy more while they last.",
        "use_them": f"POST {reads} with 'Authorization: Bearer irw_...' (the key from your "
        f"credit purchase): {per} credits per delivered {task.result_noun}, nothing for one "
        "that isn't delivered, no further on-chain payment.",
        **({"lost_key": f"Sign in with this same wallet at {recover} for a new key (shown "
            "once; any earlier key stops working). Signing in costs nothing."}
           if recover else {}),
        "this_page": f"Paid per {task.result_noun} as you sent it; your credits were not used.",
    }  # fmt: skip


def bazaar_safe(value: Any) -> Any:
    """A schema or example as it may go in the 402's discovery extension: every JSON Schema
    `type` list becomes its first non-null type and every null value is dropped. Buyers echo the
    extension to the facilitator; the shapes accepted for every settled sale had neither."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if k == "type" and isinstance(v, list):
                v = next((t for t in v if t != "null"), "string")
            if v is None:
                continue
            out[k] = bazaar_safe(v)
        return out
    if isinstance(value, list):
        return [bazaar_safe(v) for v in value if v is not None]
    return value


def unpaid_guide(
    settings: Any,
    task: Any,
    units: int = 1,
    credits: bool = False,
    prepaid: dict[str, str] | None = None,
) -> dict[str, Any]:
    """The body of an unpaid 402, for callers that aren't x402 clients yet (an LLM with a plain
    HTTP tool, a developer with curl). x402 v2 puts the offer in the PAYMENT-REQUIRED header, so
    the default body is `{}`: a dead end for anyone who can't read it. This says what it costs,
    that nothing was charged, and how to start paying from a wallet the caller controls.

    It has no `x402Version` key on purpose: x402 clients read the header first and look at the
    body only for a v1 offer, so paying clients never see it, and it is never echoed to the
    facilitator."""
    from urllib.parse import urlsplit

    url = urlsplit(settings.resource_url)
    origin = f"{url.scheme}://{url.netloc}"
    pay: dict[str, str] = {
        "x402": "USDC on Base: pay the offer in this response's PAYMENT-REQUIRED header with any "
        "x402 client, then repeat this request with the PAYMENT-SIGNATURE header.",
    }
    if getattr(settings, "mpp", None) is not None:
        pay["mpp"] = "Tempo: answer the WWW-Authenticate: Payment challenge with an MPP client."
    return {
        "error": "payment_required",
        "charged": False,
        "price_usd": price_for(settings.price_usd, units),
        "service": task.listing_name or task.service_name,
        "summary": task.mpp_description,
        "charged_only_on_delivery": True,
        "pay": pay,
        "start_paying": {
            "agentcash": f"npx agentcash add {origin}",
            "vercel_ai_sdk": "npm i @inferrail/ai-sdk-tools",
            "mcp_client": "npx -y @inferrail/ai-sdk-tools (a local MCP server for Claude Code, "
            "Claude Desktop or Cursor; set INFERRAIL_WALLET_KEY and INFERRAIL_MAX_USD_PER_DAY)",
            "wallet": "Each pays from a wallet you control and fund; none creates or funds one.",
            **({"api_key": f"No wallet: POST {origin}/hosted/v1/workspaces for a key"
                f"{_trial_note(task, credits)}; fund it via "
                f"the methods listed in GET {origin}/hosted/pricing, then POST "
                f"{origin}{settings.mount_prefix}/credits{task.path} with 'Authorization: Bearer "
                f"irw_...' ({credits_for(task, credits)} credits = "
                f"${credits_for(task, credits) / 1000:.3f} per delivered {task.result_noun})."}
               if credits else {}),
        },
        "docs": {"guide": f"{origin}{settings.mount_prefix}/llms.txt",
                 "openapi": f"{origin}/openapi.json"},
        "recovery": {"window_seconds": settings.recovery_s,
                     "requires": "Same request content, request_id and payer identity; "
                                 "use a new request_id for fresh evidence."},
        **({"prepaid": prepaid} if prepaid else {}),
    }  # fmt: skip


def discovery_output(task: Any, example: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """(schema, example) for the 402's discovery extension: the task's discovery schema, and the
    example reduced to that schema's top-level fields, both facilitator-safe."""
    schema = task.discovery_schema or task.output_schema
    keys = set((schema.get("properties") or {}).keys())
    trimmed = {k: v for k, v in example.items() if not keys or k in keys}
    return bazaar_safe(schema), bazaar_safe(trimmed)


def price_for(price_usd: str, units: int) -> str:
    """The price of `units` units, as a plain decimal string ("0.002" x 3 -> "0.006")."""
    return format((Decimal(price_usd) * units).normalize(), "f")


DEFAULT_ICON_URL = "https://tryinferrail.com/favicon-192x192.png"


def _extra_networks(e: dict[str, str], prefix: str, primary: str) -> tuple[tuple[str, str], ...]:
    """`<prefix>X402_EXTRA_NETWORKS` = "network=payTo,network=payTo", validated; () when unset."""
    raw = e.get(f"{prefix}X402_EXTRA_NETWORKS", "").strip()
    if not raw:
        return ()
    out: list[tuple[str, str]] = []
    for item in raw.split(","):
        network, _, pay_to = item.strip().partition("=")
        network, pay_to = network.strip(), pay_to.strip()
        if network not in EXTRA_NETWORKS:
            raise RuntimeError(
                f"{prefix}X402_EXTRA_NETWORKS: {network!r} is not supported "
                f"(one of {', '.join(sorted(EXTRA_NETWORKS))})"
            )
        if network == primary or network in dict(out):
            raise RuntimeError(f"{prefix}X402_EXTRA_NETWORKS lists {network} twice")
        if not _valid_pay_to(network, pay_to):
            raise RuntimeError(f"{prefix}X402_EXTRA_NETWORKS: invalid payTo for {network}")
        if network in EXTRA_MAINNETS and e.get(f"{prefix}X402_EXTRA_MAINNET_APPROVED") != "1":
            raise RuntimeError(
                f"{network} sales require {prefix}X402_EXTRA_MAINNET_APPROVED=1 (separate approval)"
            )
        out.append((network, pay_to))
    return tuple(out)


def _valid_pay_to(network: str, pay_to: str) -> bool:
    if EXTRA_NETWORKS.get(network) == "svm":
        from x402.mechanisms.svm.utils import validate_svm_address

        return validate_svm_address(pay_to)
    return len(pay_to) == 42 and pay_to.startswith("0x") and _is_hex(pay_to[2:])


def _is_hex(value: str) -> bool:
    try:
        int(value, 16)
    except ValueError:
        return False
    return True


_HOSTNAME = re.compile(
    r"(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]"
)


def _extra_hosts(value: str) -> tuple[str, ...]:
    """PUBLIC_EXTRA_HOSTS: other hostnames that reach this service (`api.example.com,...`). A
    malformed one is logged and left out: a typo must never take the main address down."""
    hosts = [h.strip().lower() for h in value.split(",") if h.strip()]
    for host in hosts:
        if not _HOSTNAME.fullmatch(host):
            log.error("PUBLIC_EXTRA_HOSTS: %r ignored, not a plain hostname", host[:80])
    return tuple(h for h in hosts if _HOSTNAME.fullmatch(h))


def _icon_url(value: str, prefix: str) -> str | None:
    """An absolute https icon URL, or None when set empty (no icon in the offer)."""
    value = value.strip()
    if not value:
        return None
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.netloc or len(value) > 2048:
        raise RuntimeError(f"{prefix}ICON_URL must be an absolute https URL (or empty)")
    if parts.path.lower().endswith(".svg"):
        raise RuntimeError(f"{prefix}ICON_URL can't be an SVG (discovery indexes reject it)")
    return value


@dataclass(frozen=True)
class Settings:
    pay_to: str
    network: str = TESTNET
    price_usd: str = "0.002"
    resource_url: str = "http://localhost:8425/v1/page"
    data_dir: Path = Path("/tmp/inferrail_web_read")
    user_agent: str = "InferrailReader/1.0 (+https://github.com/domondi1/inferrail)"
    operator_token: str | None = None
    # A separate, read-only reporting credential: it opens only /v1/operator/stats, without the
    # per-wallet breakdown. It is never a key seed and never opens anything else.
    stats_token: str | None = None
    mount_prefix: str = ""  # e.g. "/read" when mounted on a shared origin
    recovery_s: int = 600  # how long a delivered page can be recovered without paying again
    mpp: Any = None  # mpp_rail.MppSettings when MPP (Tempo) payments are also accepted
    allow_get: bool = False  # also sell GET /v1/page?url=... (for clients and indexes that GET)
    # Prepaid credits on the paid route by Sign-In-With-X (siwx_credits.py): off, accept or on.
    siwx_credits: str = "off"
    siwx_credits_env: str = ""  # READ_SIWX_CREDITS as received (first 32 characters), for stats
    # Prepaid bundles in this route's own 402 (bundle_offers.py): off, redeem, listed or first.
    bundle_offers: str = "off"
    bundle_probe_page_only: bool = False  # a catalog's price check: the page price alone
    bundle_order: tuple[str, ...] = ()  # their prices in the order to offer; empty: largest first
    # Also sell over x402. Off means MPP only: an EIP-3009 transfer binds a merchant and amount,
    # not an endpoint, so a second x402 service needs its own receiving address.
    x402: bool = True
    # Ceiling on supplier cost spent for transfers that then didn't settle, per 24 hours. Past it,
    # sales paid by a not-yet-broadcast transfer are refused (uncharged) until the window clears.
    unpaid_cap_usd: Decimal = Decimal("0.05")
    # Record each paid request's lifecycle in commerce_events.sqlite3 (off unless enabled).
    commerce_events: bool = False
    # Service icon in the x402 offer (`resource.iconUrl`). Discovery indexes such as the CDP
    # Bazaar show it and count it toward listing quality; they accept PNG/JPEG/WebP/GIF, not SVG.
    icon_url: str | None = DEFAULT_ICON_URL
    # Also sell the page as a paid MCP tool (`read_page`) at <mount_prefix>/mcp. Off by default.
    mcp: bool = False
    # Other hostnames the paid MCP tool answers on, next to resource_url's own (which stays the
    # address in every offer). Empty: only resource_url's host, as before.
    extra_hosts: tuple[str, ...] = ()
    # Other networks accepted next to `network`, as (network, pay_to) pairs. Empty by default.
    extra_networks: tuple[tuple[str, str], ...] = ()
    # Receiving address for x402 on `network`, when it must differ from `pay_to` (which then
    # stays the MPP recipient). An EIP-3009 transfer binds a merchant, not a route, so a second
    # x402 service needs its own address, while MPP challenges are route-bound and can share one.
    x402_pay_to: str = ""
    # Read PDFs (text layer, first 50 pages) as well as HTML and text. On unless READ_PDF=0.
    pdf: bool = True
    # AWS Marketplace Agentic Commerce (aws_rail.AwsSettings), sold at <mount_prefix>/aws<path>.
    aws: Any = None

    @property
    def x402_recipient(self) -> str:
        return self.x402_pay_to or self.pay_to

    def accepted(self) -> tuple[tuple[str, str], ...]:
        """Every (network, pay_to) this service sells on over x402, the primary one first."""
        return ((self.network, self.x402_recipient), *self.extra_networks)

    def pay_to_for(self, network: str) -> str | None:
        return dict(self.accepted()).get(network)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None, prefix: str = "READ_") -> Settings:
        """Settings from `<prefix>*` variables (Web Read: READ_*). x402 is on unless
        `<prefix>X402=0`."""
        e = dict(os.environ if env is None else env)
        pay_to = e.get(f"{prefix}PAY_TO", "").strip()
        if not pay_to:
            raise RuntimeError(f"{prefix}PAY_TO is required")
        network = e.get(f"{prefix}NETWORK", TESTNET)
        if network not in (MAINNET, TESTNET):
            raise RuntimeError(f"{prefix}NETWORK must be {MAINNET} or {TESTNET}")
        if network == MAINNET and e.get(f"{prefix}MAINNET_APPROVED") != "1":
            raise RuntimeError(f"mainnet sales require {prefix}MAINNET_APPROVED=1")
        price = e.get(f"{prefix}PRICE_USD", "0.002")
        recovery_s = int(e.get(f"{prefix}RECOVERY_S", "600"))
        if not 0 <= recovery_s <= 3600:
            raise RuntimeError(f"{prefix}RECOVERY_S must be between 0 and 3600")
        if not Decimal("0.001") <= Decimal(price) <= Decimal("1"):
            raise RuntimeError(f"{prefix}PRICE_USD must be between 0.001 and 1")
        resource_url = e[f"{prefix}RESOURCE_URL"]
        mpp = mpp_rail.MppSettings.from_env(e, realm=urlsplit(resource_url).netloc, prefix=prefix)
        x402 = e.get(f"{prefix}X402", "1") != "0"
        if not x402 and mpp is None:
            raise RuntimeError(f"{prefix}X402=0 needs {prefix}MPP_CHAIN_ID: nothing to sell")
        x402_pay_to = e.get(f"{prefix}X402_PAY_TO", "").strip()
        if x402_pay_to and not x402:
            raise RuntimeError(f"{prefix}X402_PAY_TO is set but {prefix}X402=0")
        if x402_pay_to and not re.fullmatch(r"0x[0-9a-fA-F]{40}", x402_pay_to):
            raise RuntimeError(f"{prefix}X402_PAY_TO must be a 0x EVM address")
        return cls(
            pay_to=pay_to,
            network=network,
            price_usd=price,
            resource_url=resource_url,
            data_dir=Path(e.get(f"{prefix}DATA_DIR", "/tmp/inferrail_web_read")),
            operator_token=e.get("BG_OPERATOR_TOKEN") or None,
            stats_token=_stats_token(e),
            mount_prefix=e.get(f"{prefix}MOUNT_PREFIX", "").rstrip("/"),
            recovery_s=recovery_s,
            mpp=mpp,
            allow_get=e.get(f"{prefix}ALLOW_GET") == "1",
            siwx_credits=_sibling("siwx_credits").mode_from_env(e.get(f"{prefix}SIWX_CREDITS")),
            siwx_credits_env=(e.get(f"{prefix}SIWX_CREDITS") or "")[:32],
            bundle_offers=_sibling("bundle_offers").mode_from_env(
                e.get(f"{prefix}BUNDLE_OFFERS")
            ),
            bundle_order=_sibling("bundle_offers").order_from_env(e.get(f"{prefix}BUNDLE_ORDER")),
            bundle_probe_page_only=_sibling("bundle_offers").probe_page_only(
                e.get(f"{prefix}BUNDLE_PROBE")
            ),
            x402=x402,
            unpaid_cap_usd=Decimal(e.get(f"{prefix}UNPAID_CAP_USD", "0.05")),
            commerce_events=e.get(f"{prefix}COMMERCE_EVENTS") == "1",
            icon_url=_icon_url(e.get(f"{prefix}ICON_URL", DEFAULT_ICON_URL), prefix),
            extra_networks=_extra_networks(e, prefix, network) if x402 else (),
            mcp=e.get(f"{prefix}MCP") == "1" and x402,
            extra_hosts=_extra_hosts(e.get("PUBLIC_EXTRA_HOSTS", "")),
            x402_pay_to=x402_pay_to,
            pdf=e.get(f"{prefix}PDF", "1") != "0",
            aws=_aws_settings(e, prefix, resource_url),
        )


def _aws_settings(e: dict[str, str], prefix: str, resource_url: str) -> Any:
    """AWS Agentic Commerce settings, or None. Fail-isolated: a bad AWS configuration is logged and
    leaves only the AWS rail off, never Web Read itself (its USDC and MPP rails are unaffected)."""
    if not e.get(f"{prefix}AWS_PRODUCT_ID", "").strip():
        return None
    try:
        return _sibling("aws_rail").AwsSettings.from_env(
            e, prefix, resource_url, e.get(f"{prefix}MOUNT_PREFIX", "").rstrip("/")
        )
    except Exception:
        log.exception("AWS Agentic Commerce rail not enabled: configuration error")
        return None


class Ledger:
    """Delivered reads and their settlement. A delivered page is kept only for the recovery
    window, so the paying wallet can get it back after a lost response."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._lock = threading.Lock()
        self._db.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS reads (
              payment_ref TEXT PRIMARY KEY, payer TEXT, url TEXT, final_url TEXT,
              bytes INTEGER, words INTEGER, sha256 TEXT, price_usd TEXT,
              created_at REAL, settled INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS events (kind TEXT, code TEXT, at REAL);
            -- One row per MPP credential that reached delivery: at most one delivery (and one
            -- supplier call) per credential, and the result kept for a retry of that credential.
            CREATE TABLE IF NOT EXISTS claims (
              key TEXT PRIMARY KEY, state TEXT NOT NULL, result TEXT, at REAL NOT NULL,
              idem TEXT);
            -- Delivery cost spent on a transfer that failed (or may have failed) to settle.
            CREATE TABLE IF NOT EXISTS unpaid (
              key TEXT PRIMARY KEY, payer TEXT, cost_usd TEXT NOT NULL, state TEXT, at REAL);
            """
        )
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(reads)")}
        for column in ("idem", "result"):  # added for retry recovery; older ledgers lack them
            if column not in columns:
                self._db.execute(f"ALTER TABLE reads ADD COLUMN {column} TEXT")
        self._db.execute("CREATE INDEX IF NOT EXISTS reads_idem ON reads (payer, idem)")

    def claim(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT state, result, idem FROM claims WHERE key=?", (key,)
            ).fetchone()
        return {"state": row[0], "result": row[1], "idem": row[2]} if row else None

    def set_claim(
        self, key: str, state: str, result: str | None = None, idem: str | None = None
    ) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO claims (key, state, result, at, idem) VALUES (?,?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET state=excluded.state, "
                "result=COALESCE(excluded.result, claims.result), "
                "idem=COALESCE(excluded.idem, claims.idem)",
                (key, state, result, time.time(), idem),
            )

    def release_claim(self, key: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM claims WHERE key=?", (key,))

    def record_unpaid(self, key: str, payer: str, cost: Decimal, state: str) -> None:
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO unpaid VALUES (?,?,?,?,?)",
                (key, payer, str(cost), state, time.time()),
            )

    def clear_unpaid(self, key: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM unpaid WHERE key=?", (key,))

    def unpaid_since(self, since: float, payer: str | None = None) -> tuple[Decimal, int]:
        """(total cost, count) of unpaid deliveries since `since`, optionally for one payer."""
        q = "SELECT cost_usd FROM unpaid WHERE at >= ?" + (" AND payer=?" if payer else "")
        with self._lock:
            rows = self._db.execute(q, (since, payer) if payer else (since,)).fetchall()
        return sum((Decimal(c) for (c,) in rows), Decimal(0)), len(rows)

    def event(self, kind: str, code: str = "") -> None:
        with self._lock:
            self._db.execute("INSERT INTO events VALUES (?,?,?)", (kind, code, time.time()))

    def delivered(
        self, ref: str, payer: str, fields: tuple[Any, ...], price: str, idem: str,
        result: str | None,
    ) -> None:  # fmt: skip
        with self._lock:
            self._db.execute(
                "INSERT OR IGNORE INTO reads (payment_ref, payer, url, final_url, bytes, words, "
                "sha256, price_usd, created_at, settled, idem, result) "
                "VALUES (?,?,?,?,?,?,?,?,?,0,?,?)",
                (ref, payer, *fields, price, time.time(), idem, result),
            )  # fmt: skip

    def expire(self, window_s: int) -> None:
        """Delete delivered pages older than the recovery window (the ledger row stays)."""
        with self._lock:
            self._db.execute(
                "UPDATE reads SET result=NULL WHERE result IS NOT NULL AND created_at < ?",
                (time.time() - window_s,),
            )

    def result_for(self, ref: str) -> tuple[bool, str | None]:
        """(this payment already reached delivery, its stored result if still kept)."""
        with self._lock:
            row = self._db.execute(
                "SELECT result FROM reads WHERE payment_ref=?", (ref,)
            ).fetchone()
        return (row is not None, row[0] if row else None)

    def recoverable(self, payer: str, idem: str, window_s: int) -> str | None:
        """The stored result of a settled read of this request by this payer, if still kept."""
        self.expire(window_s)
        with self._lock:
            hit = self._db.execute(
                "SELECT result FROM reads WHERE payer=? AND idem=? AND settled=1 "
                "AND result IS NOT NULL ORDER BY created_at DESC LIMIT 1",
                (payer, idem),
            ).fetchone()
        return hit[0] if hit else None

    def settled(self, ref: str) -> None:
        with self._lock:
            self._db.execute("UPDATE reads SET settled=1 WHERE payment_ref=?", (ref,))

    def funnel(self) -> dict[str, Any]:
        """Each stage of the purchase path, in total and by client family. An unsigned 402 is
        a price check, not a purchase attempt; only a request carrying a payment is."""
        stages = (
            "challenge", "payment_attempt", "payment_rejected", "recovered", "refused",
            "refund_owed",
        )  # fmt: skip
        with self._lock:
            rows = self._db.execute(
                "SELECT kind, code, COUNT(*) FROM events WHERE kind IN (?,?,?,?,?,?) "
                "GROUP BY kind, code",
                stages,
            ).fetchall()
            settled = self._db.execute("SELECT COUNT(*) FROM reads WHERE settled=1").fetchone()
            failed = dict(self._db.execute(
                "SELECT code, COUNT(*) FROM events WHERE kind='attempt_failed' GROUP BY code"
            ).fetchall())  # fmt: skip
        totals = dict.fromkeys(stages, 0)
        by_client: dict[str, dict[str, int]] = {}
        for kind, code, n in rows:
            totals[kind] += n
            if kind != "refused":  # refusals are keyed by reason, not client
                by_client.setdefault(code or "unknown", {})[kind] = n
        with self._lock:
            channels = dict(self._db.execute(
                "SELECT code, COUNT(*) FROM events WHERE kind='channel' GROUP BY code"
            ).fetchall())  # fmt: skip
        return {
            **totals, "settled_reads": settled[0], "by_client": by_client,
            "attempt_failed": failed, "by_channel": channels,
        }  # fmt: skip

    def stats(self) -> dict[str, Any]:
        with self._lock:
            q = self._db.execute
            paid = q("SELECT COUNT(*), COUNT(DISTINCT payer) FROM reads WHERE settled=1").fetchone()
            repeat = q(
                "SELECT COUNT(*) FROM (SELECT payer FROM reads WHERE settled=1 "
                "GROUP BY payer HAVING COUNT(*) >= 2)"
            ).fetchone()[0]
            revenue = sum(Decimal(p) for (p,) in q("SELECT price_usd FROM reads WHERE settled=1"))
            by_payer = dict(
                q("SELECT payer, COUNT(*) FROM reads WHERE settled=1 GROUP BY payer").fetchall()
            )
            events = dict(q("SELECT kind || ':' || code, COUNT(*) FROM events GROUP BY 1"))
        return {
            "settled_reads": paid[0],
            "distinct_payers": paid[1],
            "repeat_payers": repeat,
            "revenue_usd": str(revenue),
            "reads_by_payer": by_payer,
            "events": events,
            "funnel": self.funnel(),
        }


# Coarse client families, from the User-Agent only (no IPs, URLs or bodies are recorded), so the
# operator can tell catalog crawlers and our own probes from agent clients that try to pay.
_CLIENTS = (
    ("x402scan", "x402scan"), ("agentcash", "agentcash"), ("coinbase", "cdp"), ("cdp", "cdp"),
    ("inferrail", "inferrail"), ("curl", "curl"), ("python", "python"), ("httpx", "python"),
    ("aiohttp", "python"), ("node", "node"), ("undici", "node"), ("axios", "node"),
    ("go-http", "go"), ("bot", "crawler"), ("spider", "crawler"), ("crawl", "crawler"),
    ("mozilla", "browser"),
)  # fmt: skip


# Where a request came from, when the caller says so with `X-Inferrail-Source`: the integration
# surface (one of these fixed labels), never a buyer's identity. Anything else is ignored. It lets
# the funnel tell which distribution channel leads to price checks, payments and deliveries.
SOURCES = frozenset({"skill", "plugin", "example", "llms", "ci", "ai-sdk", "mcp-local"})


def _source(request: Any) -> str | None:
    value = (request.headers.get("x-inferrail-source") or "").strip().lower()
    return value if value in SOURCES else None


# The payment path a prepaid-aware client (packages/ai-sdk-tools createPrepaidPayer) says it took,
# from `x-inferrail-prepaid`: "credits", or "per_page:<why prepaid wasn't used>". One of these
# fixed codes, never a buyer's identity; anything else is counted as "other". Counted only on a
# request that pays, so a price check is never read as a purchasing decision.
PREPAID_REASONS = frozenset({
    "not_offered", "not_authorized", "over_allowance", "insufficient_balance", "needs_key",
    "wallet_cannot_sign_in", "smart_contract_wallet", "client_limit", "refused_before_signing",
    "purchase_pending", "credits_unavailable", "purchase_refused", "spend_cap", "no_decision",
    "bundle_preferred",
})  # fmt: skip


def prepaid_path(request: Any) -> str | None:
    value = (request.headers.get("x-inferrail-prepaid") or "").strip().lower()[:64]
    if not value:
        return None
    if value == "credits":
        return value
    kind, _, why = value.partition(":")
    if kind != "per_page":
        return "other"
    status = why.startswith("http_") and why[5:].isdigit() and len(why) == 8
    return f"per_page:{why}" if why in PREPAID_REASONS or status else "per_page:other"


def _stats_token(e: dict[str, str]) -> str | None:
    """INFERRAIL_STATS_TOKEN, when it is long enough and isn't the operator token (sharing the
    operator token would defeat the point of a narrow credential)."""
    token = (e.get("INFERRAIL_STATS_TOKEN") or "").strip()
    if len(token) < 32 or token == (e.get("BG_OPERATOR_TOKEN") or "").strip():
        return None
    return token


# Why a verified payment got no delivery: the refusal labels the reader and the paid tasks sharing
# this service return. Only these exact values are recorded; anything else is recorded as "other",
# so no URL, credential, request field or upstream message can reach the event history.
REFUSALS = frozenset({
    # fetch.Refused (Web Read)
    "disallowed_by_robots_txt", "dns_failed", "fetch_failed", "non_public_address", "timeout",
    "too_large", "too_many_redirects", "unsupported_content_type", "unsupported_url",
    "upstream_status",
    # page reading
    "bot_check", "no_readable_content", "unreadable_pdf", "invalid_request",
    # batch and the other paid tasks
    "pages_failed", "upstream_failed", "catalog_loading", "no_match", "search_failed",
    "no_job_board_found", "nothing_detected", "nothing_found", "unreadable",
})  # fmt: skip


def _refusal_detail(row: Any) -> dict[str, Any]:
    """`detail={"refusal": label}` for a delivery_failed event. The label is one of REFUSALS,
    else "other". It never raises: a telemetry field must not change a payment or a delivery."""
    try:
        raw = row.get("error") if isinstance(row, dict) else None
        label = raw if isinstance(raw, str) and raw in REFUSALS else "other"
    except Exception:  # noqa: BLE001 - an odd row is recorded as "other", never raised
        label = "other"
    return {"detail": {"refusal": label}}


def _reason(rail: str, text: Any) -> str:
    """`rail:reason` for a failed payment attempt. The reason is a protocol error code or an
    exception class name, folded to [a-z0-9_] and capped, so no payload can end up in it."""
    folded = "".join(ch if ch.isascii() and ch.isalnum() else "_" for ch in str(text or "").lower())
    return f"{rail}:{'_'.join(filter(None, folded.split('_')))[:48] or 'unknown'}"


# The facilitator's own explanation of the last refused payment in this request (its message and
# correlation id), kept for the operator's private event record. Never sent to the buyer.
_facilitator_note: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "inferrail_facilitator_note", default=None
)
_FACILITATOR_ERROR = re.compile(r"Facilitator verify failed \((\d{3})\): (.*)", re.S)
_CORRELATION = re.compile(r"^[A-Za-z0-9-]{1,64}$")


class ExplainedFacilitator:
    """The configured facilitator, with an error answer to `verify` turned into a refused
    verification that carries the facilitator's own reason.

    The CDP facilitator answers an invalid payment (an unfunded wallet, an expired
    authorization) with HTTP 400 and a JSON body `{invalidReason, invalidMessage, payer,
    correlationId}`. The SDK raises that as an exception, which reached the buyer as a raw string
    and was recorded truncated. Here a 4xx becomes `is_valid=False` with `invalidReason`, so the
    buyer's client gets the standard x402 reason; a 5xx or transport error becomes
    `facilitator_unavailable`. It only ever reports a refusal: nothing is accepted, and `settle`
    passes through untouched."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def get_supported(self) -> Any:
        return self._inner.get_supported()

    async def verify(self, payload: Any, requirements: Any) -> Any:
        from x402.schemas import VerifyResponse

        try:
            return await self._inner.verify(payload, requirements)
        except Exception as error:  # noqa: BLE001 - every error answer is a refusal
            m = _FACILITATOR_ERROR.match(str(error))
            status, body = (int(m.group(1)), m.group(2)) if m else (0, "")
            try:
                data = json.loads(body) if body else {}
            except ValueError:
                data = {}
            data = data if isinstance(data, dict) else {}
            # An invalid payment: {invalidReason, invalidMessage}; a request the API refused:
            # {errorType, errorMessage} (both with a correlationId).
            reason = (data.get("invalidReason") or data.get("errorType")
                      if 400 <= status < 500 else None)  # fmt: skip
            reason = re.sub(r"[^a-z0-9_]", "_", str(reason or "facilitator_unavailable").lower())
            note = {"reason": reason[:64], "status": str(status or "none")}
            message = re.sub(r"\s+", " ", str(data.get("invalidMessage") or data.get("errorMessage")
                                               or ""))[:200]  # fmt: skip
            if message:
                note["message"] = message
            cid = str(data.get("correlationId") or "")
            if _CORRELATION.match(cid):
                note["correlation_id"] = cid
            _facilitator_note.set(note)
            payer = data.get("payer")
            return VerifyResponse(is_valid=False, invalid_reason=reason[:64],
                                  invalid_message=message or None,
                                  payer=payer if isinstance(payer, str) else None)  # fmt: skip


def _undecodable_signature(request: Any) -> str | None:
    """The exception class if the request's PAYMENT-SIGNATURE header can't be decoded, else None.
    The x402 server treats such a header as no payment at all and answers a generic "Payment
    required", so without this the buyer can't tell its payment was malformed. Only the class
    name leaves this function: never the header, the payload or the exception's message."""
    from x402.http.utils import decode_payment_signature_header

    header = request.headers.get("payment-signature")
    if not header:
        return None
    try:
        decode_payment_signature_header(header)
    except Exception as e:  # noqa: BLE001 - any failure here is what the x402 server swallows
        return type(e).__name__
    return None


_BODY_HEADERS = ("content-length", "content-type")
UNDECODABLE_HINT = (
    "The PAYMENT-SIGNATURE header could not be decoded, so no payment was read and nothing was "
    "charged. It must be the base64 of an x402 version 2 PaymentPayload JSON (x402Version 2) "
    "built from this 402's PAYMENT-REQUIRED header; an x402 v1 X-PAYMENT payload is not accepted. "
    "Use an x402 v2 client, then repeat the request with the new header."
)


def _v1_payload(request: Any) -> bool:
    """Does the PAYMENT-SIGNATURE header hold an x402 version 1 payload? x402 2.22.0 decodes one
    without error but then fails with a 500 while matching it, so it is answered before the gate."""
    from x402.http.utils import decode_payment_signature_header

    header = request.headers.get("payment-signature")
    if not header:
        return False
    try:
        return getattr(decode_payment_signature_header(header), "x402_version", None) == 1
    except Exception:  # noqa: BLE001 - undecodable is handled after the gate
        return False


def _drop_payment_signature(request: Any) -> None:
    """Remove PAYMENT-SIGNATURE from this request, so the gate answers it as an unpaid request."""
    request.scope["headers"] = [(k, v) for k, v in request.scope["headers"]
                                if k.lower() != b"payment-signature"]  # fmt: skip
    request.__dict__.pop("_headers", None)


V1_HINT = (
    "This PAYMENT-SIGNATURE holds an x402 version 1 payload, which this service does not accept, "
    "so no payment was read and nothing was charged. Build an x402 version 2 PaymentPayload "
    "(x402Version 2) from this 402's PAYMENT-REQUIRED header with an x402 v2 client, then repeat "
    "the request with the new header."
)


def _x402_rejection(response: Any, request: Any = None) -> str:
    """Why the x402 gate refused a signed payment, from its PAYMENT-REQUIRED `error` field, or
    `signature_undecodable_<exception>` when the signature header itself couldn't be decoded."""
    from x402.http.utils import decode_payment_required_header

    if request is not None and (bad := _undecodable_signature(request)):
        return _reason("x402", f"signature_undecodable_{bad}")
    try:
        required = decode_payment_required_header(response.headers["payment-required"])
        return _reason("x402", getattr(required, "error", None))
    except Exception:
        return _reason("x402", None)


def _client_class(user_agent: str | None) -> str:
    ua = (user_agent or "").lower()
    if not ua:
        return "none"
    return next((cls for needle, cls in _CLIENTS if needle in ua), "other")


# A site's 4xx is its answer about the page the caller chose (missing, gone, forbidden): the
# read worked and a retry won't change it, like a DNS failure or a robots.txt refusal (422).
# Request Timeout and Too Many Requests are the site failing to answer for now, so they stay
# with 5xx as upstream failures (502); our own timeout is a gateway timeout (504).
_TRANSIENT_4XX = {"408", "429"}


# Refusals the free preflight may return before any offer: they don't depend on the page itself,
# so the paid read would refuse the same way. Transient failures (timeouts) are left to the read.
PREFLIGHT_CODES = frozenset({"unsupported_url", "non_public_address", "disallowed_by_robots_txt"})


def refusal_status(exc: Any) -> int:
    """HTTP status for a refused read; every refusal is uncharged."""
    if exc.code == "timeout":
        return 504
    if exc.code == "fetch_failed":
        return 502
    if exc.code == "upstream_status":
        return 422 if exc.detail.startswith("4") and exc.detail not in _TRANSIENT_4XX else 502
    return 422


def _idem(url: str, request_id: str | None) -> str:
    return hashlib.sha256(f"{url.strip()}\n{request_id or ''}".encode()).hexdigest()


def _signed_by_payer(
    payload: Any, settings: Settings, units: int = 1, bundle: tuple[str, int] | None = None
) -> str | None:
    """The payer, if this is a valid EOA-signed EIP-3009 payment to us at our price (or, with
    `bundle`, of exactly that amount to that address: a prepaid bundle's).

    Checked locally (no facilitator call, nothing submitted), so a retry can prove it comes from
    the wallet that already paid without creating a second charge. Anything else (another
    merchant, a different amount, a smart-wallet signature) returns None and takes the normal
    paid path."""
    from x402.mechanisms.evm.eip712 import hash_eip3009_authorization
    from x402.mechanisms.evm.types import ExactEIP3009Payload
    from x402.mechanisms.evm.utils import get_evm_chain_id
    from x402.mechanisms.evm.verify import verify_eoa_signature

    try:
        req = payload.accepted
        if (payload.payload or {}).get("transaction"):
            return _svm_signed_by_payer(payload, settings, units)
        evm = ExactEIP3009Payload.from_dict(payload.payload)
        auth = evm.authorization
        price_units = int(Decimal(settings.price_usd) * 10**6) * units
        ours = settings.pay_to_for(req.network)
        if bundle is not None:
            ours, price_units = bundle
        if (
            ours is None
            or EXTRA_NETWORKS.get(req.network, "evm") != "evm"
            or req.pay_to.lower() != ours.lower()
            or auth.to.lower() != ours.lower()
            or int(auth.value) != price_units
            or not evm.signature
        ):
            return None
        digest = hash_eip3009_authorization(
            auth, get_evm_chain_id(req.network), req.asset,
            (req.extra or {})["name"], (req.extra or {})["version"],
        )  # fmt: skip
        signature = bytes.fromhex(evm.signature.removeprefix("0x"))
        if verify_eoa_signature(digest, signature, auth.from_address):
            return auth.from_address.lower()
    except Exception:  # malformed or unsupported: fall through to the paid path
        return None
    return None


def _svm_signed_by_payer(payload: Any, settings: Settings, units: int = 1) -> str | None:
    """The payer, if this is a Solana USDC transfer to our address on that network at our price,
    signed by its token authority. Checked locally (signature over the message; nothing is
    broadcast), so a retry can be answered without a second charge, as on EVM."""
    from solders.message import to_bytes_versioned
    from solders.pubkey import Pubkey
    from x402.mechanisms.svm.types import ExactSvmPayload
    from x402.mechanisms.svm.utils import (
        decode_transaction_from_payload,
        derive_ata,
        extract_transaction_info,
        get_token_payer_from_transaction,
        get_usdc_address,
    )

    try:
        req = payload.accepted
        ours = settings.pay_to_for(req.network)
        if ours is None or EXTRA_NETWORKS.get(req.network) != "svm" or req.pay_to != ours:
            return None
        tx = decode_transaction_from_payload(ExactSvmPayload.from_dict(payload.payload))
        info = extract_transaction_info(tx)
        price_units = int(Decimal(settings.price_usd) * 10**6) * units
        if (
            info is None
            or info.mint != get_usdc_address(req.network)
            or int(info.amount) != price_units
            or info.destination_ata != derive_ata(ours, info.mint, info.token_program)
        ):
            return None
        payer = get_token_payer_from_transaction(tx)
        keys = list(tx.message.account_keys)
        index = keys.index(Pubkey.from_string(payer))
        # The signed bytes are the versioned serialization (a v0 message carries a 0x80 prefix).
        if tx.signatures[index].verify(keys[index], to_bytes_versioned(tx.message)):
            return payer
    except Exception:  # malformed or unsupported: fall through to the paid path
        return None
    return None


_BAZAAR_STATUSES = frozenset({"success", "processing", "rejected"})


def _http_resource(settings: Settings, task: Any) -> Any:
    from x402.schemas import ResourceInfo

    return ResourceInfo(
        url=settings.resource_url, description=task.description, mime_type="application/json",
        service_name=task.listing_name or task.service_name, tags=list(task.tags)[:5],
        icon_url=settings.icon_url,
    )  # fmt: skip


def _discovery_on_settle(resource: Any, count: Any) -> Any:
    """A before-settle hook: the settle call carries our discovery metadata.

    The CDP facilitator catalogues a resource in its Bazaar only when the settlement call
    carries `paymentPayload.extensions.bazaar` and `paymentPayload.resource`. Standard clients
    echo both from the 402, but some don't, and the facilitator then reports `not_submitted`
    (seen in production). This fills in what the buyer left out, from the route's own
    declaration, and never replaces what the buyer sent. Neither field is part of the signed
    authorization, so the payment itself is untouched. Counted as `bazaar_supplied:<what>`."""

    def hook(context: Any) -> None:
        try:
            payload = context.payment_payload
            if getattr(payload, "x402_version", None) != 2:
                return
            supplied = []
            declared = (context.declared_extensions or {}).get("bazaar")
            current = dict(payload.extensions or {})
            if declared and not current.get("bazaar"):
                payload.extensions = {**current, "bazaar": declared}
                supplied.append("extension")
            if getattr(payload, "resource", None) is None and resource is not None:
                payload.resource = resource
                supplied.append("resource")
            count("bazaar_supplied", "+".join(supplied) or "none")
        except Exception:  # noqa: BLE001 - discovery metadata never affects a settlement
            return

    return hook


def _bazaar_status(extension_responses: Any) -> tuple[str, str | None]:
    """(status, reason) of the facilitator's `bazaar` extension response for a settlement.

    status is one of success | processing | rejected (as the facilitator reports it),
    `not_submitted` (the response carries no `bazaar` key: discovery wasn't submitted with this
    payment), `absent` (no extension responses at all) or `unknown` (unexpected shape). The
    reason is the facilitator's own rejection text, shortened; it never contains buyer data.
    """
    if not isinstance(extension_responses, dict):
        return "absent", None
    entry = extension_responses.get("bazaar")
    if entry is None:
        return "not_submitted", None
    if not isinstance(entry, dict):
        return "unknown", None
    status = str(entry.get("status") or "").lower()
    reason = entry.get("rejectedReason") or entry.get("reason")
    reason = str(reason)[:200] if reason else None
    return (status if status in _BAZAAR_STATUSES else "unknown"), reason


def _payment_ref(payload: Any) -> tuple[str, str] | None:
    """(ledger key, payer) of a signed x402 payment, or None.

    EVM (EIP-3009): `payer:nonce`, lowercased, as before. Solana: `payer:svm:<message hash>`;
    the payer is the token-transfer authority read from the transaction with the SDK's own
    helper, and base58 case is kept. The message hash is what the facilitator itself dedupes on,
    so the same signed transfer always maps to the same ledger row."""
    inner = getattr(payload, "payload", None) or {}
    if isinstance(inner, dict) and inner.get("transaction"):
        return _svm_ref(inner)
    auth = inner.get("authorization") if isinstance(inner, dict) else None
    if not isinstance(auth, dict) or not auth.get("nonce") or not auth.get("from"):
        return None
    payer = str(auth["from"]).lower()
    return f"{payer}:{str(auth['nonce']).lower()}", payer


def _svm_ref(inner: dict[str, Any]) -> tuple[str, str] | None:
    try:
        from x402.mechanisms.svm.types import ExactSvmPayload
        from x402.mechanisms.svm.utils import (
            decode_transaction_from_payload,
            get_token_payer_from_transaction,
            transaction_message_hash,
        )

        tx = decode_transaction_from_payload(ExactSvmPayload.from_dict(inner))
        payer = get_token_payer_from_transaction(tx)
        if not payer:
            return None
        return f"{payer}:svm:{transaction_message_hash(tx)}", payer
    except Exception:  # malformed: not a payment we can key
        return None


def _paid_network(payload: Any, default: str) -> str:
    accepted = getattr(payload, "accepted", None)
    return str(getattr(accepted, "network", None) or default)


def _mcp_url(settings: Settings) -> str:
    """Where the paid MCP tool is mounted: next to the page route, at <prefix>/mcp/."""
    return settings.resource_url.rsplit("/v1/", 1)[0] + "/mcp/"


def _page_guide(settings: Settings) -> str:
    return (
        "# Inferrail Web Read\n\n"
        f"> {DESCRIPTION}\n\n"
        f'POST {settings.resource_url} with JSON {{"url": "https://..."}}.\n'
        + (
            f"Or GET {settings.resource_url}?url=...&request_id=... (same price and terms; "
            "use POST for URLs that carry secrets, since query strings can end up in logs).\n"
            if settings.allow_get
            else ""
        )
        + f"The first response is HTTP 402 (x402 v2, exact, ${settings.price_usd} USDC on "
        f"{settings.network} to {settings.x402_recipient}). Sign it and repeat the request with "
        "the PAYMENT-SIGNATURE header. HTTP 200 = delivered and paid; any error = not charged.\n"
        "A delivered page has title, content_markdown, word_count, content_sha256 and metadata: "
        "description, canonical_url, authors, published_at, modified_at (ISO 8601 as the page "
        "wrote it), language, site_name, image and type, each exactly as the page declares it "
        "and null (authors: []) when it doesn't.\n"
        'Firecrawl\'s response shape: add "formats": ["markdown"] (GET: &formats=markdown) and '
        "read data.markdown and data.metadata (title, description, language, sourceURL, url, "
        "statusCode); same price and receipt.\n"
        f"Lost the response? Send the same url, request_id and formats again from the same wallet "
        f"within {settings.recovery_s // 60} minutes: you get the paid page back and the new "
        "signature is not settled (no second charge).\n"
        + (
            f"Also payable with MPP on Tempo (chain {settings.mpp.chain_id}): the same 402 "
            "carries a WWW-Authenticate Payment challenge; repeat the request with "
            "Authorization: Payment <credential>. The transfer is broadcast only after the "
            "page is delivered.\n"
            if settings.mpp
            else ""
        )
        + (
            f"Also an MCP tool: {_mcp_url(settings)} (MCP streamable HTTP) has the tool "
            "read_page(url, request_id?). Call it unpaid to get the x402 PaymentRequired (same "
            'price, network and address); pay by repeating the call with _meta["x402/payment"] '
            "(x402 MCP transport). Settled only after the page is delivered.\n"
            if settings.mcp
            else ""
        )
        + "Errors (never charged): 422 {error: unsupported_url | non_public_address | "
        "dns_failed | disallowed_by_robots_txt | unsupported_content_type | too_large | "
        "too_many_redirects | no_readable_content (no text without running JavaScript) | "
        "bot_check (the site served a bot check instead of the page) | "
        "upstream_status (the site answered 4xx: missing, gone or "
        "forbidden; detail is its status)} means retrying the same URL won't help; "
        "502 {error: upstream_status (the site answered 5xx, 408 or 429) | fetch_failed} "
        "and 504 {error: timeout} may succeed later.\n"
    )


# A bot-check page is refused only when it is also short: the marker alone could, in theory, sit on
# a real page that carries a challenge widget next to its content.
BOT_CHECK_MAX_WORDS = 150


async def read_page(
    reader: Any, url: str, event: Callable[[str, str], None]
) -> tuple[int, dict[str, Any]]:
    """Fetch and convert one page: (200, row) or (422/502/504, error). Payment-agnostic; shared
    by the single-page task and the batch."""
    try:
        got = await reader.fetch(url.strip())
    except fetch.Refused as exc:
        event("refused", exc.code)
        status = refusal_status(exc)
        return status, {"error": exc.code, "detail": exc.detail, "charged": False}
    if got.content_type == fetch.PDF_TYPE:
        return await _read_pdf(url, got, event)
    text = got.body.decode(got.encoding, "replace")
    html = got.content_type in ("text/html", "application/xhtml+xml")
    if html:
        title, content = extract.html_to_markdown(text, got.final_url)
    else:
        title, content = "", text.strip()
    vendor = meta.bot_challenge(text) if html else None
    if vendor and len(content.split()) <= BOT_CHECK_MAX_WORDS:
        # The site served its bot check instead of the page: nothing the buyer asked for.
        event("refused", "bot_check")
        return 422, {"error": "bot_check",
                     "detail": f"the site served a {vendor} bot check instead of the page",
                     "charged": False}  # fmt: skip
    if not content.strip():
        # Nothing readable without running JavaScript (or an empty body): charging for an
        # empty page would bill the buyer for nothing, so it is refused like any other.
        event("refused", "no_readable_content")
        return 422, {"error": "no_readable_content",
                     "detail": "the page has no text without running JavaScript",
                     "charged": False}  # fmt: skip
    row = {
        "url": url,
        "final_url": got.final_url,
        "title": title,
        "content_markdown": content,
        "word_count": len(content.split()),
        "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
        "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "metadata": meta.page_metadata(text, got.final_url) if html else meta.empty_metadata(),
        "bytes": len(got.body),
    }
    return 200, row


async def _read_pdf(
    url: str, got: Any, event: Callable[[str, str], None]
) -> tuple[int, dict[str, Any]]:
    """A PDF's text layer as the page's content, its document info as the metadata."""
    pdf = _sibling("pdf")
    try:
        title, content, fields = await pdf.parse_async(got.body)
    except pdf.Unreadable as exc:
        event("refused", "unreadable_pdf")
        return 422, {"error": "unreadable_pdf", "detail": f"the PDF can't be read ({exc})",
                     "charged": False}  # fmt: skip
    if not content.strip():
        event("refused", "no_readable_content")
        return 422, {"error": "no_readable_content",
                     "detail": "the PDF has no text layer (a scan); nothing to read",
                     "charged": False}  # fmt: skip
    metadata = {**meta.empty_metadata(), **fields, "canonical_url": got.final_url}
    return 200, {
        "url": url,
        "final_url": got.final_url,
        "title": title,
        "content_markdown": content,
        "word_count": len(content.split()),
        "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
        "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "metadata": metadata,
        "bytes": len(got.body),
    }


def page_task(reader: Any) -> Task:
    """Web Read's task: fetch one public page and return it as markdown."""

    async def deliver(body: Any, event: Callable[[str, str], None]) -> tuple[int, dict[str, Any]]:
        """Fetch and convert the page: (200, row) or (422/502/504, error). Payment-agnostic."""
        status, row = await read_page(reader, body.url, event)
        if status == 200 and getattr(body, "formats", None):
            row = firecrawl_shape(row)
        return status, row

    async def preflight(body: Any) -> tuple[int, dict[str, Any]] | None:
        check = getattr(reader, "preflight", None)
        if check is None:
            return None
        try:
            check(str(body.url).strip())
        except fetch.Refused as exc:
            if exc.code in PREFLIGHT_CODES:
                return refusal_status(exc), {"error": exc.code, "detail": exc.detail,
                                             "charged": False, "preflight": True}  # fmt: skip
            return None
        except Exception:
            return None  # a failing check never blocks a sale: the paid read decides
        return None

    def example(price_usd: str) -> dict[str, Any]:
        return {
            "url": "https://example.com/",
            "final_url": "https://example.com/",
            "title": "Example Domain",
            "content_markdown": "# Example Domain\n\nThis domain is for use in examples...",
            "word_count": 28,
            "content_sha256": "3f1c…",
            "fetched_at": "2026-10-16T12:00:00Z",
            "metadata": {
                "description": None,
                "canonical_url": None,
                "authors": [],
                "published_at": None,
                "modified_at": None,
                "language": "en",
                "site_name": None,
                "image": None,
                "type": None,
            },
            "receipt": {"payment_ref": "0xpayer:0xnonce", "price_usd": price_usd},
        }

    discovery = {**OUTPUT_SCHEMA, "properties": {
        k: v for k, v in OUTPUT_SCHEMA["properties"].items() if k != "metadata"}}  # fmt: skip
    return Task(
        discovery_schema=discovery,
        path="/v1/page",
        request_model=PageRequest,
        service_name="Inferrail Web Read",
        description=DESCRIPTION,
        mpp_description=MPP_DESCRIPTION,
        # Phrases agents search the Bazaar with (each at most 32 characters, at most 5).
        # Two task phrases for semantic search, plus the exact single-word tags page readers use
        # most in the Bazaar: Wallet MCP's `search_x402_services` tag filter is exact match.
        tags=["web-read", "read web page", "url to markdown", "markdown", "web-scraping"],
        listing_name="Web Page to Markdown (Inferrail)",
        input_example={"url": "https://example.com/"},
        output_example=example,
        output_schema=OUTPUT_SCHEMA,
        # A retry in the other response shape is a different request, so it never recovers a page
        # stored in the wrong shape; without formats the identity is exactly what it always was.
        idem=lambda body: _idem(body.url, body.request_id) + ("|firecrawl" if body.formats else ""),
        deliver=deliver,
        preflight=preflight,
        ledger_fields=lambda row: (
            row["url"],
            row["final_url"],
            row["bytes"],
            row["word_count"],
            row["content_sha256"],
        ),
        guide=_page_guide,
        prepaid_offer=True,
    )


def _host(request: Any) -> str:
    return request.client.host if request.client else "unknown"


def _bundle_offers(
    settings: Settings, task: Any, credits: Any, event: Callable[[str, str], None]
) -> tuple[Any, dict[str, Any]]:
    """(the bundle offers for this route or None, what the operator sees about them).

    They need everything a buyer's credits need afterwards: a host that sells keyless bundles on
    this route's network, and sign-in credits running, so the paying wallet can use them here."""
    state: dict[str, Any] = {"configured": settings.bundle_offers, "active": False, "reason": "off"}
    if settings.bundle_offers == "off" or not getattr(task, "prepaid_offer", False):
        return None, state
    sales = getattr(credits, "sales", None)
    siwx = _sibling("siwx_credits")
    if sales is None and settings.bundle_offers != "redeem":
        state["reason"] = "the host sells no keyless bundle (BG_X402_BUNDLE_KEYLESS)"
    elif not settings.x402 or (sales is not None and sales.network != settings.network):
        state["reason"] = "x402 is off, or bundles are sold on another network"
    elif settings.siwx_credits == "off" or not siwx.supported(credits):
        state["reason"] = "sign-in credits are off (READ_SIWX_CREDITS)"
    elif not settings.recovery_s:
        state["reason"] = "retry recovery is off (READ_RECOVERY_S=0)"
    else:
        state.update(active=True, reason="running",
                     prices=[t.price_usd for t in sales.tiers] if sales else [])  # fmt: skip
        per_page = credits_for(task, credits)

        def has_credits(wallet: str) -> bool:
            workspace = credits.wallet_workspace(wallet)
            return workspace is not None and credits.workspace_balance(workspace) >= per_page

        offers = bundle_offers.BundleOffers(
            settings.bundle_offers, sales, event, has_credits, settings.bundle_order,
            settings.bundle_probe_page_only,
        )
        lead = offers.ranked if settings.bundle_offers == "first" else ()  # the order in use
        state["order"] = [t.price_usd for t in lead or offers.tiers]
        state["price_check"] = (
            "page" if offers.probe_page_only and settings.bundle_offers == "first" else "listed"
        )
        return offers, state
    log.error("READ_BUNDLE_OFFERS=%s but bundle offers are off on %s: %s",
              settings.bundle_offers, settings.resource_url, state["reason"])  # fmt: skip
    return None, state


def create_app(
    settings: Settings,
    *,
    facilitator: Any = None,
    fetcher: Any = None,
    tempo_rail: Any = None,
    task: Task | None = None,
    recorder: Any = None,
    aws_verifier: Any = None,  # tests: a payment-token verifier for the AWS rail (aws_rail.build)
    credits: Any = None,  # prepaid workspace credits with an API key (credits_rail.Credits)
    market: Any = None,  # an API marketplace that bills its own subscribers (market_rail.Market)
    # Where another route shares this one's receiving address and signed payments can identify a
    # wallet there: claims each payment for settlement first (WorkspaceLedger.claim_payment).
    claim_payment: Callable[..., bool] | None = None,
) -> FastAPI:
    from x402.extensions.bazaar import OutputConfig, declare_discovery_extension
    from x402.http import HTTPFacilitatorClient
    from x402.http.middleware.fastapi import payment_middleware
    from x402.http.types import HTTPResponseBody, PaymentOption, RouteConfig
    from x402.http.utils import decode_payment_signature_header
    from x402.mechanisms.evm.exact import register_exact_evm_server
    from x402.server import x402ResourceServer

    ledger = Ledger(settings.data_dir / "web_read.sqlite3")
    reader = fetcher or fetch.Fetcher(settings.user_agent, pdf=settings.pdf)
    task = task or page_task(reader)
    prepaid = prepaid_note(settings, task, credits)
    # Prepaid bundles in this route's own 402 (bundle_offers.py); None is today's route.
    offers, offers_state = _bundle_offers(settings, task, credits, ledger.event)
    if offers is not None:
        claim_payment = credits.claim_payment
    if prepaid is not None:
        task = dataclasses.replace(
            task,
            description=listed_description(
                settings, task, credits,
                offers.tiers if offers and offers.mode != "redeem" else (),
            ),  # fmt: skip
        )
    # Where a key holder whose credits ran out can still buy one result, with no key.
    per_result_elsewhere = (
        f"POST {settings.resource_url} with no key: ${settings.price_usd} per "
        f"{task.result_noun}, paid with x402 (USDC on Base)"
        + (" or MPP (Tempo)" if settings.mpp else "")
        if settings.x402 or settings.mpp
        else None
    )
    if not settings.x402 and settings.mpp is None and tempo_rail is None:
        raise ValueError("x402 is off and MPP isn't configured: nothing to sell")
    rail = tempo_rail or (
        mpp_rail.TempoRail(
            settings.mpp,
            settings.pay_to,
            settings.price_usd,
            mpp_rail.ReplayStore(settings.data_dir / "mpp_replay.sqlite3"),
            task.mpp_description,
        )
        if settings.mpp
        else None
    )
    # Commerce events: written next to the ledger, never in its way (see commerce_events.py).
    events = (
        recorder
        if recorder is not None
        else (
            commerce_events.EventStore(settings.data_dir / "commerce_events.sqlite3")
            if settings.commerce_events
            else commerce_events.NullRecorder()
        )
    )
    product, route = task.service_name, f"{settings.mount_prefix}{task.path}"
    price_atomic = int(Decimal(settings.price_usd) * 1_000_000)
    # Units this request buys (see Task.units): set per request before any offer or check.
    units_var: contextvars.ContextVar[int] = contextvars.ContextVar("inferrail_units", default=1)

    def units_of(body: Any) -> int:
        return task.units(body) if task.units else 1

    def rail_units(units: int | None = None) -> dict[str, int]:
        """The rail's `units` argument, passed only for a task priced per unit."""
        return {"units": units_var.get() if units is None else units} if task.units else {}

    mpp_network = f"tempo:{getattr(settings.mpp, 'chain_id', '')}".rstrip(":")

    def rec(type_: str, rail_name: str, **fields: Any) -> None:
        events.record(
            type_, product=product, route=route, rail=rail_name,
            pay_to=(settings.x402_recipient if rail_name == "x402" else settings.pay_to).lower(),
            **fields,
        )  # fmt: skip

    def purchase_of(ref: str | None) -> str | None:
        """The purchase a ledger payment_ref belongs to (MPP refs map to their credential)."""
        if not ref:
            return None
        known = getattr(events, "purchase_for", lambda _: None)(ref)
        return known or commerce_events.purchase_id("ledger", ref)

    def _signed_network(request: Request) -> str | None:
        header = request.headers.get("payment-signature")
        try:
            return _paid_network(decode_payment_signature_header(header), "") if header else None
        except Exception:
            return None

    def x402_ref(request: Request) -> tuple[str, str] | None:
        """(payer:nonce, payer) of a signed x402 request, or None."""
        header = request.headers.get("payment-signature")
        if not header:
            return None
        try:
            return _payment_ref(decode_payment_signature_header(header))
        except Exception:
            return None

    if facilitator is None and settings.x402:
        if settings.network == MAINNET:
            from cdp.x402 import create_facilitator_config

            facilitator = HTTPFacilitatorClient(
                create_facilitator_config(
                    api_key_id=os.environ["CDP_API_KEY_ID"],
                    api_key_secret=os.environ["CDP_API_KEY_SECRET"],
                )
            )
        else:
            facilitator = HTTPFacilitatorClient()

    async def after_settle(context: Any) -> None:
        ref = _payment_ref(context.payment_payload)
        if ref and getattr(context.result, "success", False):
            ledger.settled(ref[0])
            try:
                amount = int(
                    getattr(context.result, "amount", None) or price_atomic * units_var.get()
                )
            except (TypeError, ValueError):
                amount = price_atomic * units_var.get()
            # What the facilitator said about cataloguing this resource in its discovery index
            # (CDP Bazaar), from its EXTENSION-RESPONSES header. Observability only.
            status, reason = _bazaar_status(getattr(context.result, "extension_responses", None))
            try:
                ledger.event("bazaar_index", status)
            except Exception:  # noqa: BLE001 - never in the way of a settled sale
                pass
            rec(
                "settled", "x402", purchase_id=commerce_events.purchase_id("ledger", ref[0]),
                ledger_key=ref[0], payer=ref[1], amount_atomic=amount, asset="USDC",
                tx_hash=getattr(context.result, "transaction", None) or None,
                network=getattr(context.result, "network", None)
                or _paid_network(context.payment_payload, settings.network),
                outcome="settled",
                detail={"bazaar": {"status": status, "reason": reason}},
            )  # fmt: skip

    def make_x402_server(fac: Any, resource: Any = None) -> Any:
        """A resource server for every accepted network, with Web Read's settle accounting.

        `resource` (x402 ResourceInfo) is what the settle call names when the buyer's payment
        doesn't; by default the HTTP route's."""
        built = x402ResourceServer(fac)
        evm_networks = [n for n, _ in settings.accepted() if EXTRA_NETWORKS.get(n, "evm") == "evm"]
        register_exact_evm_server(built, networks=evm_networks)
        svm_networks = [n for n, _ in settings.accepted() if EXTRA_NETWORKS.get(n) == "svm"]
        if svm_networks:
            from x402.mechanisms.svm.exact import register_exact_svm_server

            register_exact_svm_server(built, networks=svm_networks)
        built.on_before_settle(
            _discovery_on_settle(resource or _http_resource(settings, task), ledger.event)
        )
        if claim_payment is not None:
            built.on_before_settle(claim_for_settlement)
        built.on_after_settle(after_settle)
        return built

    async def claim_for_settlement(context: Any) -> Any:
        """A payment that already showed whose credits to use is never submitted, and one that is
        submitted can't do that later (its signature is public once it settles)."""
        from x402.schemas.hooks import AbortResult

        payload = context.payment_payload
        ref = _payment_ref(payload)
        if ref is not None and not claim_payment(
            ref[0], "settle", bundle_offers.valid_before(payload)
        ):
            return AbortResult(reason="payment_already_used")
        return None

    if settings.x402:
        server = make_x402_server(ExplainedFacilitator(facilitator))
    example = task.output_example(settings.price_usd)
    offer_schema, offer_example = discovery_output(task, example)

    def unit_price(_context: Any) -> str:
        """The x402 price of this request: units x price (units set by the middleware)."""
        return f"${price_for(settings.price_usd, units_var.get())}"

    def offer(method: str, menu: str = "page") -> Any:
        body = {"body_type": "json"} if method == "POST" else {}  # GET takes the query string
        price: Any = unit_price if task.units else f"${settings.price_usd}"
        accepts = [
            PaymentOption(scheme="exact", pay_to=pay_to, price=price, network=net)
            for net, pay_to in settings.accepted()
        ]
        if menu != "page":
            before, after = offers.in_order(menu)
            accepts = [*bundle_options(before), *accepts, *bundle_options(after)]
        return RouteConfig(
            accepts=accepts,
            resource=settings.resource_url,
            description=task.description,
            mime_type="application/json",
            service_name=task.listing_name or task.service_name,
            tags=task.tags,
            icon_url=settings.icon_url,
            extensions=declare_discovery_extension(
                input=task.input_example,
                input_schema=task.request_model.model_json_schema(),
                output=OutputConfig(example=offer_example, schema=offer_schema),
                **body,
            ),
            unpaid_response_body=lambda ctx: unpaid_body(ctx, menu),
        )

    def bundle_options(tiers: Any) -> list[Any]:
        return [
            PaymentOption(scheme="exact", pay_to=offers.sales.pay_to, price=f"${t.price_usd}",
                          network=offers.sales.network,
                          extra={"offer": bundle_offers.label(t, credits_for(task, credits))})
            for t in tiers
        ]  # fmt: skip

    def unpaid_body(_ctx: Any, menu: str = "page") -> Any:
        # A count only (no payer, URL or client): how many unpaid 402s this route served, and
        # so how many carried the prepaid note when one is sold. Crawlers and catalog
        # validators are included: an exposure count, never a buyer count.
        ledger.event("x402", "unpaid_challenge_prepaid" if prepaid else "unpaid_challenge")
        return HTTPResponseBody(
            content_type="application/json",
            body={
                **unpaid_guide(
                    settings,
                    task,
                    units_var.get() if task.units else 1,
                    credits=credits is not None,
                    prepaid=prepaid,
                ),
                **(
                    {"offers": bundle_offers.explain(
                        offers, menu, credits_for(task, credits), settings.price_usd)}
                    if menu != "page" else {}
                ),
            },
        )  # fmt: skip

    methods = ("POST", "GET") if settings.allow_get else ("POST",)
    gate = (
        payment_middleware(
            {f"{m} {settings.mount_prefix}{task.path}": offer(m) for m in methods}, server
        )
        if settings.x402
        else None
    )
    # The unpaid 402s that also carry the bundles. A signed per-page payment never comes here.
    menu_gates = {
        menu: payment_middleware(
            {f"{m} {settings.mount_prefix}{task.path}": offer(m, menu) for m in methods}, server
        )
        for menu in (offers.menus() if offers and offers.tiers else ())
    }
    app = FastAPI(title=task.service_name)
    app.state.commerce_events = events
    app.state.task = task  # what the route sells (the pre-deploy offer check asks for its 402)
    app.state.mcp = None
    app.state.credits_app = None  # set below, once the credits route is mounted
    if settings.mcp and settings.x402:
        from mcp.server.transport_security import TransportSecuritySettings

        mcp_server = _sibling("mcp_tool").build(
            settings=settings, facilitator=facilitator, make_server=make_x402_server,
            task=task, ledger=ledger, rec=rec,
            payment_ref=_payment_ref, paid_network=_paid_network,
            commerce_events=commerce_events,
            credits_app=lambda: app.state.credits_app,
            price_note=mcp_price_note(settings, task, credits),
        )  # fmt: skip
        hosts = [urlsplit(settings.resource_url).netloc, *settings.extra_hosts]
        app.mount(
            "/mcp",
            mcp_server.streamable_http_app(
                streamable_http_path="/",
                stateless_http=True,
                json_response=True,
                transport_security=TransportSecuritySettings(
                    enable_dns_rebinding_protection=True,
                    allowed_hosts=hosts,
                    allowed_origins=[f"{s}://{h}" for h in hosts for s in ("https", "http")],
                ),
            ),  # fmt: skip
        )
        app.state.mcp = mcp_server
    app.state.ledger_path = settings.data_dir / "web_read.sqlite3"
    in_flight: dict[tuple[str, str], tuple[asyncio.Lock, int]] = {}

    def is_page(request: Request) -> bool:
        return request.method in methods and request.url.path.endswith(task.path)

    async def page_request(request: Request) -> Any:
        """The task's request: a POST's JSON body, or a GET's query string."""
        if request.method == "GET":
            return task.request_model.model_validate(dict(request.query_params))
        return task.request_model.model_validate_json(await request.body())

    async def _recover(request: Request) -> tuple[str, str] | None:
        """(payer, idem) for a signed page request from a valid payer; None otherwise."""
        header = request.headers.get("payment-signature")
        if not is_page(request) or not header:
            return None
        try:
            body = await page_request(request)
            payer = _signed_by_payer(
                decode_payment_signature_header(header), settings, units_of(body)
            )
        except Exception:
            return None
        return (payer, task.idem(body)) if payer else None

    @contextlib.asynccontextmanager
    async def exclusive(key: tuple[str, str]) -> Any:
        """One request per (payer, request) at a time, so a retry that arrives while the first
        is still settling waits for it and then gets its result."""
        lock, users = in_flight.get(key, (asyncio.Lock(), 0))
        in_flight[key] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            lock, users = in_flight[key]
            if users <= 1:
                del in_flight[key]
            else:
                in_flight[key] = (lock, users - 1)

    def recovered(stored: str, client: str, rail_name: str) -> JSONResponse:
        ledger.event("recovered", client)
        body = json.loads(stored)
        ref = (body.get("receipt") or {}).get("payment_ref")
        rec("recovered", rail_name, purchase_id=purchase_of(ref), ledger_key=ref, client=client,
            outcome="returned_without_charge")  # fmt: skip
        body["receipt"]["recovered"] = True
        return JSONResponse(body, headers={"x-inferrail-recovered": "1"})

    async def mpp_challenge(request: Request, error: str | None = None) -> JSONResponse:
        headers = (
            await rail.challenge_headers(str(request.url), request.method, **rail_units())
            if rail
            else []
        )
        body = {"error": error, "charged": False} if error else {}
        response = JSONResponse(body, status_code=402)
        for k, v in headers:
            response.headers.append(k, v)
        return response

    def credential_key(credential: Any, authorization: str) -> str:
        """One key per payment: the signed transfer (or its hash), not its encoding."""
        payload = getattr(credential, "payload", None)
        if isinstance(payload, dict) and payload:
            raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        else:
            raw = authorization
        return hashlib.sha256(raw.encode()).hexdigest()

    def unpaid_exposure(payer: str) -> str | None:
        """Why a sale paid by a not-yet-broadcast transfer must be refused before any supplier
        spend, if it must: this payer recently left a delivery unpaid, or unpaid deliveries hit
        the 24-hour ceiling."""
        day = time.time() - 86400
        if ledger.unpaid_since(day, payer)[1]:
            return "payer_left_a_delivery_unpaid"
        spent, _ = ledger.unpaid_since(day)
        if spent + task.unit_cost_usd > settings.unpaid_cap_usd:
            return "unpaid_ceiling_reached"
        return None

    def paid(
        row: dict[str, Any],
        receipt: Any,
        payer: str,
        idem: str,
        client: str,
        pid: str,
        units: int = 1,
    ) -> Any:
        """Record a settled sale and answer with it. The buyer has paid: a ledger failure is
        recorded as an event and never withholds the result."""
        ref = f"tempo:{receipt.reference}"
        with contextlib.suppress(Exception):  # telemetry never withholds a paid result
            who = str(receipt.payer or payer).lower()
            fields = {"purchase_id": pid, "ledger_key": ref, "payer": who, "network": mpp_network,
                      "amount_atomic": price_atomic * units, "client": client}  # fmt: skip
            rec("settled", "mpp", tx_hash=receipt.reference, outcome="settled", **fields)
            rec("receipt_issued", "mpp", receipt_ref=ref, **fields)
        try:
            ledger.delivered(
                ref, (receipt.payer or payer).lower(), task.ledger_fields(row),
                price_for(settings.price_usd, units), idem,
                json.dumps(row) if settings.recovery_s else None,
            )  # fmt: skip
            ledger.settled(ref)
        except Exception:
            log.exception("settled sale not recorded")
            with contextlib.suppress(Exception):
                ledger.event("attempt_failed", _reason("mpp", "ledger_write_failed"))
        return JSONResponse(row, headers={"Payment-Receipt": receipt.to_payment_receipt()})

    def outcome_unknown(client: str, pid: str) -> JSONResponse:
        rec("settlement_unknown", "mpp", purchase_id=pid, client=client, network=mpp_network,
            code="mpp:settle_outcome_unknown")  # fmt: skip
        ledger.event("attempt_failed", _reason("mpp", "settle_outcome_unknown"))
        ledger.event("payment_pending", client)
        return JSONResponse(
            {
                "error": "payment_outcome_unknown",
                "charged": "unknown",
                "detail": "Your transfer may have been sent. Do not pay again: repeat this "
                "request with the same Authorization credential to get the result.",
            },
            status_code=503,
            headers={"Retry-After": "5"},
        )

    async def mpp_purchase(request: Request, client: str) -> JSONResponse:
        """MPP (Tempo) purchase: validate the credential, deliver, then broadcast.

        One credential buys at most one delivery: it is claimed before delivery, and the result
        is stored under the claim before the transfer is broadcast, so a retry of the same
        credential (after a lost response, an unknown settlement outcome or a restart) settles
        it and returns that result without delivering twice. For a task with a delivery cost
        (a paid supplier call), a not-yet-broadcast transfer is checked for funds first, and
        payers or 24-hour totals that left deliveries unpaid are refused before any spend."""
        assert rail is not None
        ledger.event("payment_attempt", client)
        try:
            body = await page_request(request)
        except Exception:
            rec("payment_rejected", "mpp", client=client, network=mpp_network,
                code=_reason("mpp", "invalid_request"))  # fmt: skip
            ledger.event("attempt_failed", _reason("mpp", "invalid_request"))
            return JSONResponse({"error": "invalid_request", "charged": False}, status_code=422)
        units = units_of(body)
        authorization = request.headers["authorization"]
        valid = await rail.validate(authorization, str(request.url), **rail_units(units))
        if valid is None or isinstance(valid, str):  # a str is the rail's reason for refusing
            rec("payment_rejected", "mpp", client=client, network=mpp_network,
                code=_reason("mpp", valid))  # fmt: skip
            ledger.event("payment_rejected", client)
            ledger.event("attempt_failed", _reason("mpp", valid))
            return await mpp_challenge(request, "payment_invalid")
        credential, payer, kind = valid
        idem = task.idem(body)
        key = credential_key(credential, authorization)
        pid = commerce_events.purchase_id("mpp", key)
        rkey = commerce_events.request_key(getattr(body, "request_id", None))
        mine = {"purchase_id": pid, "payer": str(payer).lower(), "network": mpp_network,
                "client": client, "request_key": rkey}  # fmt: skip
        rec("payment_attempt", "mpp", amount_atomic=price_atomic * units, **mine)
        async with exclusive(("credential", key)), exclusive((payer, idem)):
            claim = ledger.claim(key)
            if claim and claim["idem"] and claim["idem"] != idem:  # one payment, one request
                rec("duplicate_credential", "mpp", code="mpp:credential_already_used", **mine)
                ledger.event("attempt_failed", _reason("mpp", "credential_already_used"))
                return JSONResponse(
                    {"error": "credential_already_used", "charged": False}, status_code=409
                )
            if claim and claim["state"] == "settled":
                if claim["result"]:  # the same payment, asked again: its result, no new charge
                    return recovered(claim["result"], client, "mpp")
                rec("duplicate_credential", "mpp", code="mpp:credential_already_used", **mine)
                ledger.event("attempt_failed", _reason("mpp", "credential_already_used"))
                return JSONResponse(
                    {"error": "credential_already_used", "charged": False}, status_code=409
                )
            if claim and claim["state"] in ("failed", "delivering"):
                # Already refused, or interrupted mid-delivery: never deliver on it again.
                rec("duplicate_credential", "mpp", code=f"mpp:credential_{claim['state']}", **mine)
                ledger.event("attempt_failed", _reason("mpp", f"credential_{claim['state']}"))
                return await mpp_challenge(request, "payment_invalid")
            if claim and claim["state"] == "delivered":  # delivered, settlement pending
                row = json.loads(claim["result"])
            else:
                if kind == "transaction" and settings.recovery_s:
                    stored = ledger.recoverable(payer, idem, settings.recovery_s)
                    if stored is not None:  # the new transfer is never broadcast: no 2nd charge
                        return recovered(stored, client, "mpp")
                if task.unit_cost_usd and kind != "hash":
                    refusal = unpaid_exposure(payer)
                    if refusal is None:
                        try:
                            if not await rail.funded(credential, payer):
                                refusal = "insufficient_funds"
                        except Exception:
                            refusal = "funds_unverifiable"
                    if refusal:
                        rec("payment_rejected", "mpp", code=_reason("mpp", refusal), **mine)
                        ledger.event("payment_rejected", client)
                        ledger.event("attempt_failed", _reason("mpp", refusal))
                        status = 503 if refusal == "unpaid_ceiling_reached" else 402
                        if status == 402:
                            return await mpp_challenge(request, refusal)
                        return JSONResponse({"error": refusal, "charged": False}, status_code=503)
                rec("payment_verified", "mpp", **mine)
                rec("delivery_started", "mpp", **mine)
                ledger.set_claim(key, "delivering", idem=idem)
                status, row = await task.deliver(body, ledger.event)
                if status != 200:
                    rec("delivery_failed", "mpp", code=_reason("mpp", f"http_{status}"), **mine,
                        **_refusal_detail(row))  # fmt: skip
                    ledger.event("attempt_failed", _reason("mpp", f"http_{status}"))
                    if kind == "hash":  # the client already paid on chain; we owe it back
                        ledger.set_claim(key, "failed")
                        with contextlib.suppress(Exception):
                            await rail.settle(credential, **rail_units(units))
                        ledger.event("refund_owed", client)
                        rec("refund_owed", "mpp", **mine)
                        row.update(charged=True, refund="owed")
                    else:  # nothing was broadcast: the buyer may use this credential again
                        ledger.release_claim(key)
                    return JSONResponse(row, status_code=status)
                row["receipt"] = {
                    "payment_ref": None,  # set once the transfer settles
                    "price_usd": price_for(settings.price_usd, units),
                    "request_id": body.request_id,
                    "rail": "mpp-tempo",
                }
                if prepaid:
                    row["prepaid"] = prepaid
                    ledger.event("prepaid", "offered_paid_mpp")  # a count only: no payer, no URL
                ledger.set_claim(key, "delivered", json.dumps(row))  # before the broadcast
                if source := _source(request):
                    ledger.event("channel", f"{source}:delivered")
                rec("delivered", "mpp", **mine)
            try:
                receipt = await rail.settle(credential, **rail_units(units))
            except mpp_rail.OutcomeUnknown:
                if task.unit_cost_usd:
                    ledger.record_unpaid(key, payer, task.unit_cost_usd, "unknown")
                return outcome_unknown(client, pid)
            except Exception as exc:  # definitely not settled: the buyer wasn't charged
                ledger.set_claim(key, "failed")
                if task.unit_cost_usd:
                    ledger.record_unpaid(key, payer, task.unit_cost_usd, "unsettled")
                cause = exc.__cause__ if isinstance(exc, mpp_rail.Unsettled) else exc
                failure = _reason("mpp", f"settle_{type(cause).__name__}")
                rec("settlement_failed", "mpp", code=failure, **mine)
                ledger.event("payment_rejected", client)
                ledger.event("attempt_failed", _reason("mpp", f"settle_{type(cause).__name__}"))
                return await mpp_challenge(request, "settlement_failed")
            ledger.clear_unpaid(key)
            row["receipt"]["payment_ref"] = f"tempo:{receipt.reference}"
            ledger.set_claim(key, "settled", json.dumps(row) if settings.recovery_s else "")
            return paid(row, receipt, payer, idem, client, pid, units)

    @app.middleware("http")
    async def _x402(request: Request, call_next: Any) -> Any:
        aws_path = f"{settings.mount_prefix}/aws/"
        if settings.aws is not None and request.url.path.startswith(aws_path):
            return await call_next(request)  # the AWS rail's own sub-app prices and sells these
        if credits is not None and request.url.path.startswith(f"{settings.mount_prefix}/credits/"):
            return await call_next(request)  # paid from workspace credits by the credits sub-app
        if market is not None and request.url.path.startswith(f"{settings.mount_prefix}/market/"):
            return await call_next(request)  # billed by the marketplace, gated by its secret
        response = await sell_or_challenge(request, call_next)
        if is_page(request):  # paid pages and one-time challenges must never be served from a cache
            response.headers["cache-control"] = "no-store"
        return response

    async def _preflight(request: Request) -> JSONResponse | None:
        """The task's free check before any offer (see Task.preflight); None to sell as usual."""
        if request.method == "GET" and not request.query_params:
            return None  # a bare price check gets the offer
        if request.method == "POST" and not (await request.body()).strip():
            return None
        try:
            body = await page_request(request)
        except Exception:
            return None  # an invalid request is refused as before
        assert task.preflight is not None
        got = await task.preflight(body)
        if got is None:
            return None
        status, row = got
        code = row.get("error", "")
        ledger.event("preflight_refused", code if code in REFUSALS else "other")
        return JSONResponse(row, status_code=status, headers={"cache-control": "no-store"})

    async def sell_or_challenge(request: Request, call_next: Any) -> Any:
        client = _client_class(request.headers.get("user-agent"))
        signed = bool(request.headers.get("payment-signature"))
        page = is_page(request)
        if signed and page and _v1_payload(request):
            # Answered as an unpaid request, with the reason, instead of the x402 server's 500.
            # Only a page request: elsewhere the header changes nothing and counts as nothing.
            _drop_payment_signature(request)
            signed = False
            request.scope["inferrail_v1_payload"] = True
            ledger.event("payment_attempt", client)
            ledger.event("attempt_failed", _reason("x402", "payload_version_1"))
            ledger.event("payment_rejected", client)
            rec("payment_rejected", "x402", client=client, network=settings.network,
                code=_reason("x402", "payload_version_1"))  # fmt: skip
        if page and task.units:
            # A per-unit price is quoted for a valid request only: an invalid one is refused
            # here, before any offer or payment check, and costs nothing. The exception is a
            # bare, unpaid POST with no body or an empty JSON object (a price check: CDP's
            # endpoint validator, the gate to Bazaar indexing, POSTs `{}`): it gets the one-unit
            # offer, like the single-page route. Anything else, or anything with a payment, is
            # validated as before, so a paid `{}` is still refused and never charged.
            bare_probe = (request.method == "POST" and not signed
                          and not request.headers.get("authorization")
                          and (await request.body()).strip() in (b"", b"{}"))  # fmt: skip
            try:
                units_var.set(1 if bare_probe else units_of(await page_request(request)))
            except Exception:
                ledger.event("refused", "invalid_request")
                return JSONResponse({"error": "invalid_request", "charged": False},
                                    status_code=422)  # fmt: skip
        unpaid = not signed and not mpp_rail.is_mpp_authorization(
            request.headers.get("authorization")
        )
        if page and unpaid and task.preflight is not None:
            # Only before an offer: a request already carrying a payment is read (and refused,
            # uncharged) as before, so payment attempts stay fully accounted.
            refused = await _preflight(request)
            if refused is not None:
                return refused
        source = _source(request) if page else None
        if source:
            mpp_paid = mpp_rail.is_mpp_authorization(request.headers.get("authorization"))
            paying_now = signed or mpp_paid
            ledger.event("channel", f"{source}:{'attempt' if paying_now else 'challenge'}")
        prepaid_note = prepaid_path(request) if page else None
        if prepaid_note and (
            signed or mpp_rail.is_mpp_authorization(request.headers.get("authorization"))
        ):
            ledger.event("prepaid_client", prepaid_note)
        if rail and page and mpp_rail.is_mpp_authorization(request.headers.get("authorization")):
            ledger.expire(settings.recovery_s)
            return await mpp_purchase(request, client)
        if gate is None:  # MPP only: every unpaid request for the task gets the MPP challenge
            if not page:
                return await call_next(request)
            if signed:  # an x402 payment this service doesn't accept: nothing is settled
                rec("payment_rejected", "x402", client=client, network=settings.network,
                    code=_reason("x402", "x402_not_accepted"))  # fmt: skip
                ledger.event("payment_attempt", client)
                ledger.event("attempt_failed", _reason("x402", "x402_not_accepted"))
                ledger.event("payment_rejected", client)
                return await mpp_challenge(request, "x402_not_accepted")
            ledger.event("challenge", client)
            events.count_challenge(product, client)
            return await mpp_challenge(request)
        if offers is not None and page and signed:
            if request.scope.get("inferrail_bundle") is not None:
                return await sell_bundle(request, client)
            who = x402_ref(request)
            here = (request.headers, _host(request))
            chosen = offers.evidence(*here, who[1] if who else None)
            ledger.event("bundle_fallback", chosen["bundle_fallback"])
        else:
            chosen = None
        paying = x402_ref(request) if signed and page else None
        x402_fields: dict[str, Any] = {"client": client, "network": settings.network}
        if paying:
            x402_fields["network"] = _signed_network(request) or settings.network
            x402_fields.update(
                purchase_id=commerce_events.purchase_id("ledger", paying[0]),
                ledger_key=paying[0], payer=paying[1],
            )  # fmt: skip
        if request.method == "POST" or page:
            ledger.expire(settings.recovery_s)
            if signed and page:
                rec("payment_attempt", "x402", amount_atomic=price_atomic * units_var.get(),
                    asset="USDC", detail=chosen, **x402_fields)  # fmt: skip
                ledger.event("payment_attempt", client)
        key = await _recover(request) if settings.recovery_s else None
        if offers is not None and page and unpaid:
            wallet = request.scope.get("inferrail.wallet")
            menu = offers.menu(
                request.headers, _host(request), wallet=wallet,
                balance=await offers.balance(wallet) if wallet and offers.choosing(
                    request.headers) else None,
                probe=not await names_a_page(request),
            )  # fmt: skip
            response = await menu_gates.get(menu, gate)(request, call_next)
        elif key is None:
            response = await gate(request, call_next)
        else:
            async with exclusive(key):
                stored = ledger.recoverable(*key, settings.recovery_s)
                if stored is not None:
                    return recovered(stored, client, "x402")
                response = await gate(request, call_next)
        if offers is not None and signed and page and response.status_code == 200:
            if who := x402_ref(request):  # verified and paid, so it is really this wallet
                offers.paid_per_page(request.headers, _host(request), who[1])
        if signed and page and response.status_code == 402:
            ledger.event("attempt_failed", _x402_rejection(response, request))
        elif signed and page and response.status_code >= 400:  # a refused page or a bad body
            ledger.event("attempt_failed", _reason("x402", f"http_{response.status_code}"))
        if signed and page:
            delivered = request.scope.get("inferrail_delivered")
            if response.status_code == 200:
                rec("receipt_issued", "x402", receipt_ref=x402_fields.get("ledger_key"),
                    **x402_fields)  # fmt: skip
            elif response.status_code == 402:
                note = _facilitator_note.get() if not delivered else None
                rec("settlement_failed" if delivered else "payment_rejected", "x402",
                    code=_x402_rejection(response, request), **x402_fields,
                    **({"detail": {"facilitator": note}} if note else {}))  # fmt: skip
            else:  # the payment was verified, but nothing was delivered: not charged
                why = _refusal_detail({"error": request.scope.get("inferrail_refusal")})
                rec("delivery_failed", "x402", code=_reason("x402", f"http_{response.status_code}"),
                    **x402_fields, **why)  # fmt: skip
        if signed and page and response.status_code == 402 and _undecodable_signature(request):
            # Same offer and headers, plus a body that says what was wrong with the payment.
            response = JSONResponse({"error": "payment_signature_undecodable", "charged": False,
                                     "detail": UNDECODABLE_HINT}, status_code=402,
                                    headers={k: v for k, v in response.headers.items()
                                             if k.lower() not in _BODY_HEADERS})  # fmt: skip
        v1 = bool(request.scope.get("inferrail_v1_payload"))
        if v1 and response.status_code == 402:
            try:  # keep what the offer already says (a bundle menu, for one), add the reason
                was = json.loads(bytes(response.body)) if hasattr(response, "body") else {}
            except ValueError:
                was = {}
            response = JSONResponse({**(was if isinstance(was, dict) else {}),
                                     "error": "payment_version_unsupported", "charged": False,
                                     "detail": V1_HINT}, status_code=402,
                                    headers={k: v for k, v in response.headers.items()
                                             if k.lower() not in _BODY_HEADERS})  # fmt: skip
        if response.status_code == 402:
            if not signed and not v1:  # a v1 payment was counted above, as a rejected attempt
                events.count_challenge(product, client)
            if not v1:
                ledger.event("payment_rejected" if signed else "challenge", client)
            if rail and page and not signed:  # offer MPP (Tempo) next to x402
                for k, v in await rail.challenge_headers(
                    str(request.url), request.method, **rail_units()
                ):
                    response.headers.append(k, v)
        return response

    if settings.aws is not None:
        try:  # fail-isolated: an AWS rail that can't start leaves the USDC and MPP rails serving
            aws_app = _sibling("aws_rail").build(
                task=task, aws=settings.aws, price_usd=settings.price_usd,
                data_dir=settings.data_dir, mount_prefix=settings.mount_prefix,
                allow_get=settings.allow_get, event=ledger.event, rec=rec,
                verifier=aws_verifier,
            )  # fmt: skip
            app.mount("/aws", aws_app)
        except Exception:
            log.exception("AWS Agentic Commerce rail not mounted")

    # A wallet's keyless credits on this paid route by sign-in (siwx_credits.py), off by default.
    siwx = None
    rail_credits = credits
    # What the operator sees in /v1/operator/stats: the mode asked for, and whether it runs.
    siwx_state: dict[str, Any] = {"configured": settings.siwx_credits, "active": False,
                                  "reason": "off", "env_value": settings.siwx_credits_env}
    if settings.siwx_credits == "off" and settings.siwx_credits_env.strip(" \"'").lower() not in (
        "", "off"
    ):
        siwx_state["reason"] = "READ_SIWX_CREDITS is not one of off, accept, on"
    if settings.siwx_credits != "off":
        if credits is None:
            # Also true of a route that never takes credits (the batch route, by design).
            siwx_state["reason"] = (
                "no credits rail on this route (READ_CREDITS is not 1, or the route never "
                "takes credits)"
            )
        elif not settings.x402:
            siwx_state["reason"] = "x402 is off"
    if credits is not None and settings.x402 and settings.siwx_credits != "off":
        siwx = _sibling("siwx_credits")
        if siwx.supported(credits):
            siwx_tokens = siwx._Tokens()
            rail_credits = siwx.WalletAwareCredits(credits, siwx_tokens)
            siwx_state.update(active=True, reason="running")
        else:
            log.error("READ_SIWX_CREDITS set but the credits adapter can't serve sign-ins; off")
            siwx_state["reason"] = "the credits adapter can't serve sign-ins"
            siwx = None
    if settings.siwx_credits != "off" and not siwx_state["active"]:
        log.error("READ_SIWX_CREDITS=%s but sign-in credits are off on %s: %s",
                  settings.siwx_credits, settings.resource_url, siwx_state["reason"])
    credits_app = None
    if credits is not None:
        try:  # fail-isolated, like the AWS rail
            credits_app = _sibling("credits_rail").build(
                task=task, credits=rail_credits, price_usd=settings.price_usd,
                data_dir=settings.data_dir, recovery_s=settings.recovery_s,
                allow_get=settings.allow_get, event=ledger.event,
                per_result_elsewhere=per_result_elsewhere,
            )  # fmt: skip
            app.mount("/credits", credits_app)
            app.state.credits_app = credits_app
        except Exception:
            log.exception("Credits rail not mounted")
    if offers is not None and credits_app is None:  # nothing could be read from what they buy
        offers = None
        offers_state.update(active=False, reason="the credits route is not mounted")
    app.state.bundle_offers = offers

    # -- prepaid bundles bought on this route (bundle_offers.py) ---------------------------------
    # Pages read for a bundle payment that is settling: payment ref -> what its credits pay for.
    bought: dict[str, tuple[str, str, dict[str, Any]]] = {}

    def make_bundle_gate() -> Any:
        """The gate for bundle payments only, on its own x402 server: Hosted's hooks turn the
        settled payment into credits, and Web Read's per-page accounting never sees it."""
        sales = offers.sales
        built = x402ResourceServer(ExplainedFacilitator(facilitator))
        register_exact_evm_server(built, networks=[sales.network])

        def no_listing(context: Any) -> None:
            # The settle call can make the facilitator's catalogue list the route it names, at
            # the settled price. This route's listing is the page's, so a bundle isn't one.
            extensions = dict(getattr(context.payment_payload, "extensions", None) or {})
            if extensions.pop("bazaar", None) is not None:
                context.payment_payload.extensions = extensions or None

        async def settled(context: Any) -> None:
            await sales.after_settle(context)  # adds the credits (or marks the purchase failed)
            ref = _payment_ref(context.payment_payload)
            read = bought.pop(ref[0], None) if ref else None
            if read is None or not getattr(context.result, "success", False):
                return
            workspace, spend, row = read
            per_page = credits_for(task, credits)
            state, _left = credits.hold(
                workspace, spend, per_page, fresh_after_s=max(settings.recovery_s, 600.0)
            )
            if state == "held":
                credits.finish(spend, True)
            credits_app.state.results.put(spend, row, max(settings.recovery_s, 600.0))

        async def failed(context: Any) -> None:
            await sales.settle_failed(context)
            if ref := _payment_ref(context.payment_payload):
                bought.pop(ref[0], None)

        built.on_before_settle(no_listing)
        built.on_after_settle(settled)
        built.on_settle_failure(failed)
        return payment_middleware(
            {f"{m} {settings.mount_prefix}{task.path}": RouteConfig(
                accepts=bundle_options(offers.tiers), resource=settings.resource_url,
                description=task.description, mime_type="application/json",
            ) for m in methods},
            built,
        )  # fmt: skip

    async def names_a_page(request: Request) -> bool:
        """Whether an unpaid ask is for a page of its own, not an empty or example price check."""
        if offers.mode != "first":
            return True
        try:
            url = getattr(await page_request(request), "url", None)
        except Exception:  # noqa: BLE001 -- an ask the route would refuse names no page
            return False
        return bool(url) and url != task.input_example.get("url")

    bundle_gate = make_bundle_gate() if offers is not None and offers.tiers else None

    async def not_bought(
        request: Request, reason: str, tier: Any = None, payer: str | None = None
    ) -> Any:
        """A bundle payment that wasn't taken: what the wallet can buy instead, with why. Not
        charged."""
        offers.count("bundle", f"refused:{reason}")
        menu = await offers.refused(request.headers, _host(request), tier, payer, reason)
        unpaid = Request(bundle_offers.without_payment(request.scope), request.receive)

        async def never(_request: Any) -> Any:  # an unpaid request never reaches the page
            raise RuntimeError("unpaid request passed the page gate")

        answer = await menu_gates.get(menu, gate)(unpaid, never)
        body = bundle_offers.refused_json(json.loads(answer.body), reason)
        headers = {k: v for k, v in answer.headers.items() if k.lower() != "content-length"}
        return Response(body, status_code=402, headers=headers, media_type="application/json")

    async def sell_bundle(request: Request, client: str) -> Any:
        """One signed payment buys a bundle and reads this page from it. The page is read first:
        if it can't be delivered nothing settles. Reached only for a payment whose signature
        already matched one bundle's exact amount and address (on_signed_payment)."""
        tier = request.scope["inferrail_bundle"]
        offers.count("bundle", f"selected:{tier.price_usd}")
        prepared: dict[str, Any] = {}

        async def read_then_record(paid: Request) -> Any:
            try:
                body = await page_request(paid)
            except Exception:
                return JSONResponse({"error": "invalid_request", "charged": False}, status_code=422)
            status, row = await task.deliver(body, ledger.event)
            if status != 200:
                offers.count("bundle", "page_not_delivered")
                return JSONResponse({**row, "charged": False}, status_code=status)
            payload = decode_payment_signature_header(paid.headers["payment-signature"])
            try:
                workspace, api_key, ref = offers.sales.begin(payload, tier)
            except HTTPException as ex:
                prepared["refused"] = str(ex.detail).split(":")[0]
                return JSONResponse({"error": prepared["refused"], "charged": False},
                                    status_code=ex.status_code)  # fmt: skip
            per_page = credits_for(task, credits)
            held = credits.workspace_balance(workspace)
            row = {**row, "receipt": {
                "rail": "prepaid_bundle", "payment_ref": ref, "price_usd": tier.price_usd,
                "credits_added": tier.total, "credits_charged": per_page,
                "credits_remaining": held + tier.total - per_page,
                "request_id": getattr(body, "request_id", None),
                "note": f"This payment bought {tier.total:,} prepaid credits "
                        f"({tier.total // per_page:,} pages) for the paying wallet; this page "
                        "used its first ones. Later requests here from this wallet are served "
                        "from them and not charged, whatever offer it signs.",
            }}  # fmt: skip
            row.pop("bytes", None)
            spend = _sibling("credits_rail").spend_ref(task, workspace, task.idem(body))
            bought[ref] = (workspace, spend, row)
            prepared["ref"] = ref
            recover = getattr(credits, "keyless_recover", None)
            answer = {**row, **({"api_key": api_key, "api_key_notice": "Optional: these credits "
                                 "also work with this key. Shown once; sign in with the paying "
                                 f"wallet at {recover} for a new one."} if api_key else {})}
            return StreamingResponse(iter([json.dumps(answer).encode()]),
                                     media_type="application/json")  # fmt: skip

        try:
            response = await bundle_gate(request, read_then_record)
        finally:
            if "ref" in prepared:
                bought.pop(prepared["ref"], None)
        if prepared.get("refused"):
            return await not_bought(request, prepared["refused"])
        if response.status_code == 402:
            if "ref" in prepared:
                # Submitted, and not confirmed. A failed settle call doesn't prove that nothing
                # moved, so the purchase stays pending until the chain says (Hosted's
                # reconciliation), and the buyer is told so: never "not charged, pay again".
                offers.count("bundle", "settlement_unknown")
                return JSONResponse(
                    {"error": "payment_outcome_unknown", "charged": "unknown",
                     "detail": f"Your ${tier.price_usd} payment for a prepaid bundle may have "
                               "settled. Don't pay again: if it did, its credits reach the paying "
                               "wallet within minutes, and this request is then served from them. "
                               "If it didn't, nothing was charged."},
                    status_code=503, headers={"Retry-After": "60"},
                )  # fmt: skip
            paying = x402_ref(request)
            return await not_bought(request, _x402_rejection(response, request), tier,
                                    paying[1] if paying else None)  # fmt: skip
        if response.status_code == 200:
            offers.count("bundle", f"settled:{tier.price_usd}")
            if paid_by := x402_ref(request):
                offers.used_credits(request.headers, _host(request), paid_by[1])
        return response

    async def on_signed_payment(
        mw: Any, scope: Any, receive: Any, send: Any, respond: Any
    ) -> None:
        """A request that carries a signed x402 payment, before any gate. A wallet that holds
        enough credits is answered from them and its payment is dropped. Otherwise a bundle
        payment goes to `sell_bundle`, and anything else to the per-page route as before."""
        siwx_mod = _sibling("siwx_credits")
        body = await siwx_mod._read_all(receive)
        request = Request(scope, siwx_mod._replay(body))

        async def go(target: Any = None) -> None:
            await mw.app(target or scope, siwx_mod._replay(body), respond)

        payload = None
        with contextlib.suppress(Exception):  # the per-page route refuses what it can't read
            payload = decode_payment_signature_header(request.headers["payment-signature"])
        ref = _payment_ref(payload) if payload is not None else None
        tier = offers.tier_of(payload) if ref else None
        if ref is None or (tier is None and credits.wallet_workspace(ref[1]) is None):
            await go()  # not a payment we can read, or per page by a wallet with no credits here
            return
        # The signature check costs milliseconds, so it is made only where it decides something.
        named = (offers.sales.pay_to, tier.atomic) if tier else None
        payer = _signed_by_payer(payload, settings, bundle=named)
        if payer is None or not bundle_offers.current(payload):
            if tier is None:
                await go()
                return
            why = "expired_or_not_yet_valid" if payer else "wallet_cannot_sign_in"
            await (await not_bought(request, why))(scope, receive, respond)
            return
        ref_id, until = ref[0], bundle_offers.valid_before(payload)
        sale = {**scope, "inferrail_bundle": tier} if tier else None
        try:
            asked = await page_request(request)
            idem = task.idem(asked)
        except Exception:  # noqa: BLE001 -- the route itself says what is wrong with the request
            await go(sale)
            return
        async with offers.locks.hold(payer) if tier else contextlib.nullcontext():
            stored = ledger.recoverable(payer, idem, settings.recovery_s)
            if stored is not None:  # this wallet already paid for this page on its own
                family = _client_class(request.headers.get("user-agent"))
                await recovered(stored, family, "x402")(scope, receive, send)
                return
            workspace = credits.wallet_workspace(payer)
            use = bundle_offers.for_credits(body)
            kept = credits_app.state.results.get(
                _sibling("credits_rail").spend_ref(task, workspace, idem),
                max(settings.recovery_s, 600.0),
            ) if workspace is not None else None  # fmt: skip
            if kept is not None:  # it already bought this page with credits
                ledger.event("credits", "recovered")
                kept["receipt"] = {**kept.get("receipt", {}), "recovered": True}
                await JSONResponse(kept, headers={"x-inferrail-recovered": "1"})(
                    scope, receive, send
                )
                return
            enough = workspace is not None and credits.workspace_balance(
                workspace
            ) >= credits_for(task, credits)
            if not enough:
                await go(sale)  # settles, unless this payment was already used for credits
                return
            if not credits.claim_payment(ref_id, use, until):
                offers.count("bundle", "signature_reused")
                await JSONResponse(
                    {"error": "payment_already_used", "charged": False,
                     "detail": "this signed payment was already used, for a purchase or for "
                               "another request; sign a new one"}, status_code=409,
                )(scope, receive, send)  # fmt: skip
                return
            offers.used_credits(request.headers, _host(request), payer)

            async def pay_after_all() -> None:  # the credits went to another request meanwhile
                credits.claim_payment(ref_id, "settle", until, hand_over=True)
                await go(sale)

            await mw.serve_from_credits(
                scope, body, workspace, send, respond, "signed_payment_credit",
                {"inferrail.signed_payment": True}, otherwise=pay_after_all,
            )

    if market is not None:
        try:  # fail-isolated, like the credits rail
            app.mount("/market", _sibling("market_rail").build(
                task=task, market=market, event=ledger.event,
            ))  # fmt: skip
        except Exception:
            log.exception("Marketplace rail not mounted")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "network": settings.network}

    @app.get("/llms.txt", response_class=PlainTextResponse)
    async def guide() -> str:
        text = task.guide(settings)
        text += (
            "\n## Availability and recovery boundaries\n"
            "Developer preview. Payment rails described above are generated from "
            "this deployment's settings. Recover a paid result only with the same complete "
            "request, request_id and payer identity within the stated recovery window. "
            "Use a new request_id for fresh evidence. Stored results support recovery; "
            "accounting records remain. A hash identifies returned content, not its truth.\n"
        )
        if task.path == "/v1/page":
            text += (
                "Web Read limits: public HTTP(S), ports 80/443, robots.txt respected; no "
                "JavaScript execution, login, paywall or bot-check bypass. HTML/text: 2 MB; "
                "fetch timeout 15 seconds per request; at most 3 redirects. "
                + (
                    "PDF: text layer only, 5 MB, first 50 pages, no OCR. "
                    if settings.pdf
                    else "PDF extraction is disabled on this deployment. "
                )
                + "Metadata is source-declared and may be missing or wrong. Inspect content "
                "for completeness; a JavaScript shell can yield thin text.\n"
            )
        if credits is not None:
            text += (
                "\n## Prepaid API-key access\n"
                f"POST {settings.resource_url.replace('/v1/', '/credits/v1/')} with "
                "Authorization: Bearer <workspace-key> (or x-api-key) and the same JSON input. "
                f"Costs {credits_for(task, credits)} credits per delivered {task.result_noun}; "
                "one credit is $0.001. 401 workspace_key_required for a missing/invalid key; "
                "402 insufficient_credits before delivery. Same workspace, complete request "
                "and request_id are required for recovery. Credit result cleanup is lazy; "
                "the recovery window is not a precise content-deletion deadline.\n"
                f"Funding and workspace creation: {json.dumps(credits.top_up)}. "
                "A person completes card checkout when offered; no automatic replenishment.\n"
            )
            if offers is not None and offers.mode != "redeem":
                said = bundle_offers.explain(
                    offers, settings.bundle_offers, credits_for(task, credits), settings.price_usd
                )
                text += (
                    f"\n## Prepaid bundles in this route's 402\n{said['order']} Bundles: "
                    f"{json.dumps(said['bundles'])}. {said['then']}\n"
                )
            note = prepaid_note(settings, task, credits)
            if note:  # the 402 body's own words, so the guide and the payment response agree
                text += (
                    f"\n## Prepaid bundle\n{note['summary']} Buy: {note['buy']}. Buy it only "
                    f"if {note['only_if']} Then: {note['then']}. {note['if_it_fails']}\n"
                )
        return text

    async def page_post(body: Any, request: Request) -> JSONResponse:
        return await sell(body, request)

    page_post.__annotations__["body"] = task.request_model  # FastAPI validates the JSON body
    app.post(task.path)(page_post)

    if settings.allow_get:

        @app.get(task.path, include_in_schema=False)
        async def page_get(request: Request) -> JSONResponse:
            try:
                body = await page_request(request)
            except Exception:
                return JSONResponse({"error": "invalid_request", "charged": False}, status_code=422)
            return await sell(body, request)

    async def sell(body: Any, request: Request) -> JSONResponse:
        """Deliver a page the x402 gate has already verified payment for (settled after)."""
        header = request.headers.get("payment-signature")
        decoded = decode_payment_signature_header(header) if header else None
        ref = _payment_ref(decoded) if decoded is not None else None
        mine: dict[str, Any] = {
            "network": _paid_network(decoded, settings.network),
            "request_key": commerce_events.request_key(getattr(body, "request_id", None)),
        }
        if ref:
            mine.update(purchase_id=commerce_events.purchase_id("ledger", ref[0]),
                        ledger_key=ref[0], payer=ref[1])  # fmt: skip
        rec("payment_verified", "x402", **mine)
        rec("delivery_started", "x402", **mine)
        units = units_of(body)
        status, row = await task.deliver(body, ledger.event)
        if status != 200:
            request.scope["inferrail_refusal"] = row.get("error")  # for the delivery_failed event
            return JSONResponse(row, status_code=status)
        request.scope["inferrail_delivered"] = True
        if source := _source(request):
            ledger.event("channel", f"{source}:delivered")
        rec("delivered", "x402", amount_atomic=price_atomic * units, asset="USDC", **mine)
        row["receipt"] = {
            "payment_ref": ref[0] if ref else None,
            "price_usd": price_for(settings.price_usd, units),
            "request_id": body.request_id,
        }
        held = entitlement_note(settings, task, credits, ref[1] if ref else None)
        if held:  # the payer already holds credits: say so instead of offering more
            ledger.event("prepaid", "entitlement_paid_x402")  # a count only: no payer, no URL
        elif prepaid:
            row["prepaid"] = prepaid
            ledger.event("prepaid", "offered_paid_x402")  # a count only: no payer, no URL
        if ref:
            ledger.delivered(
                ref[0], ref[1], task.ledger_fields(row), price_for(settings.price_usd, units),
                task.idem(body),
                json.dumps(row) if settings.recovery_s else None,
            )  # fmt: skip
        if held:  # not stored for recovery: a balance read later would be stale
            row = {**row, "entitlement": held}
        return JSONResponse(row)

    @app.get("/v1/operator/rejections", include_in_schema=False)
    async def rejections(request: Request) -> JSONResponse:
        """Read-only, operator token only: recent purchases that didn't settle, with their
        recorded reason, the facilitator's explanation, client, route, payer and whether that
        payer ever settled a purchase here. No payment payloads, signatures or request bodies
        are stored, so none can be returned."""
        import hmac

        token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not settings.operator_token or not hasattr(events, "rows"):
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        if not hmac.compare_digest(token.encode(), settings.operator_token.encode()):
            return JSONResponse({"detail": "operator token required"}, status_code=401)
        try:
            since = float(request.query_params.get("since", "0") or 0)
            limit = max(1, min(int(request.query_params.get("limit", "100")), 500))
        except ValueError:
            return JSONResponse({"error": "invalid_request"}, status_code=422)
        failed = ("payment_rejected", "settlement_failed", "delivery_failed",
                  "duplicate_credential", "settlement_unknown")  # fmt: skip
        rows = events.rows(
            "SELECT purchase_id, type, at, product, route, rail, network, payer, code, client, "
            "attempt, detail FROM events WHERE purchase_id IN (SELECT purchase_id FROM events "
            f"WHERE type IN ({','.join('?' * len(failed))}) AND at >= ?) ORDER BY seq",
            (*failed, since),
        )  # fmt: skip
        settled_sql = "SELECT DISTINCT payer FROM events WHERE type='settled' AND payer IS NOT NULL"
        paid = {str(r["payer"]).lower() for r in events.rows(settled_sql)}
        by: dict[str, dict[str, Any]] = {}
        for r in rows:
            p = by.setdefault(r["purchase_id"], {
                "purchase_id": r["purchase_id"], "first_at": r["at"], "types": [], "codes": [],
                "facilitator": [], "attempts": 0})  # fmt: skip
            for k in ("product", "route", "rail", "network", "payer", "client"):
                p[k] = p.get(k) or r[k]
            p["last_at"] = r["at"]
            p["types"].append(r["type"])
            p["attempts"] += r["type"] == "payment_attempt"
            if r["code"] and r["code"] not in p["codes"]:
                p["codes"].append(r["code"])
            try:
                note = (json.loads(r["detail"]) if r["detail"] else {}).get("facilitator")
            except (ValueError, AttributeError):
                note = None
            if note:
                p["facilitator"].append(note)
        out = []
        for p in by.values():
            if "settled" in p["types"]:
                continue
            p["payer_ever_settled"] = bool(p["payer"]) and str(p["payer"]).lower() in paid
            p["types"] = sorted(set(p["types"]))
            out.append(p)
        out.sort(key=lambda p: p["first_at"], reverse=True)
        return JSONResponse({"product": product, "route": route, "count": len(out),
                             "rejections": out[:limit]})  # fmt: skip

    @app.get("/v1/operator/stats", include_in_schema=False)
    async def stats(request: Request) -> JSONResponse:
        import hmac

        token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not settings.operator_token and not settings.stats_token:
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        full = bool(settings.operator_token) and hmac.compare_digest(
            token.encode(), (settings.operator_token or "").encode())  # fmt: skip
        reporting = bool(settings.stats_token) and hmac.compare_digest(
            token.encode(), (settings.stats_token or "").encode())  # fmt: skip
        if not (full or reporting):
            return JSONResponse({"detail": "operator token required"}, status_code=401)
        out = ledger.stats()
        out["siwx_credits"] = siwx_state
        out["bundle_offers"] = offers_state
        if not full:  # the reporting credential gets counts only, never wallet addresses
            out.pop("reads_by_payer", None)
        return JSONResponse(json.loads(json.dumps(out, default=str)))

    if siwx is not None:  # added last: it runs before the x402 gate
        app.add_middleware(
            siwx.SiwxCredits,
            mode=settings.siwx_credits, page_path=f"{settings.mount_prefix}{task.path}",
            task_path=task.path,
            resource_url=settings.resource_url, network=settings.network, credits=credits,
            tokens=siwx_tokens, per_result=credits_for(task, credits), max_units=10,
            batch=task.units is not None, event=ledger.event,
            signed_payment=on_signed_payment if offers is not None else None,
        )  # fmt: skip
    return app
