"""Inferrail Hosted: the Inferrail gateway run for you. Per-run budgets hold across every agent and
machine that calls the same workspace.

Lives outside `src/inferrail`, like the other hosted services (docs/adr/0004). The self-hosted
gateway is unchanged and unrestricted. What this service adds is operation: a durable workspace,
one central budget ledger that every client of the workspace shares, and self-service billing.

**Deployment constraint: exactly one instance per data directory.**
- Every guarantee comes from one process owning its SQLite files. Many client machines may call
  one instance.
- Multiple gateway replicas sharing state are **not supported**.
- `create_app` takes an exclusive OS lock on the data directory and refuses to start if
  another instance holds it.

**How a call works**
1. `Authorization: Bearer irw_...` identifies the workspace.
2. The provider key travels in `X-Provider-Api-Key` on every request. It is never stored,
   logged or returned, and it is scrubbed from any error text.
3. `X-Inferrail-Attribute-Work-Id` names the run, and `X-Inferrail-Budget-Usd` sets its ceiling.
   Concurrent calls in one run share it through the same atomic reservation as the self-hosted
   gateway.
4. The run is metered (`workspaces.py`): billed only if one of its calls is answered by the
   provider.
5. Past the free allowance with no credits, a call gets 402 `allowance_exhausted`. Nothing is
   sent to the provider.

**Credits, one ledger, two rails**
- `POST /v1/credits/x402`, agents, USDC:
  - the handler records a pending purchase, keyed by payer and EIP-3009 nonce, before
    settlement;
  - the after-settle hook grants credits;
  - a crash in between is resolved from the chain (`chain_check.py`) at startup and
    periodically.
- `POST /v1/credits/checkout`, people, card:
  - Stripe Checkout;
  - only a signature-verified webhook grants credits;
  - refunds reverse them.

Both rails are off until configured. Mainnet x402 also requires `BG_X402_MAINNET_APPROVED=1`.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hmac
import json
import logging
import os
import secrets
import sys
import threading
import time
import uuid
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse

sys.path.insert(0, str(Path(__file__).resolve().parent))

import chain_check  # noqa: E402
import report  # noqa: E402
import start_page  # noqa: E402
import stripe_checkout  # noqa: E402
from workspaces import WorkspaceLedger  # noqa: E402

from inferrail.budgets.enforcement import BudgetEnforcer  # noqa: E402
from inferrail.budgets.store import BudgetStore  # noqa: E402
from inferrail.config.models import ProviderConfig  # noqa: E402
from inferrail.errors import (  # noqa: E402
    AuthenticationError,
    BudgetDeclarationError,
    BudgetExceededError,
    BudgetUnpricedModelError,
    InferrailError,
    InvalidRequestError,
    ProviderError,
    ProviderTimeoutError,
    RateLimitError,
    RoutingError,
    UnsupportedFeatureError,
    UpstreamBudgetExceededError,
)
from inferrail.errors.codes import code_for, docs_url_for  # noqa: E402
from inferrail.gateway.anthropic_execution import AnthropicInferenceEngine  # noqa: E402
from inferrail.gateway.anthropic_schemas import (  # noqa: E402
    MessagesRequest,
    absent_cache_usage_fields,
)
from inferrail.gateway.attribution import extract_attributes, extract_declared_budget  # noqa: E402
from inferrail.gateway.execution import InferenceEngine  # noqa: E402
from inferrail.gateway.schemas import (  # noqa: E402
    ChatCompletionRequest,
    ErrorDetail,
    ErrorResponse,
)
from inferrail.pricing.resolver import PricingResolver  # noqa: E402
from inferrail.providers.anthropic import AnthropicProvider  # noqa: E402
from inferrail.providers.openai import OpenAIProvider  # noqa: E402
from inferrail.receipts.sqlite_store import ReceiptsStore  # noqa: E402
from inferrail.routing.router import Router  # noqa: E402
from inferrail.telemetry.sinks import NullTelemetrySink  # noqa: E402

# Integrations that label their requests (`x-inferrail-source`). A fixed set, so no caller-chosen
# text reaches the ledger. Same set as hosted/web_read/credits_rail.py SOURCES (a test keeps them
# equal; the two services don't import each other).
INTEGRATION_SOURCES = frozenset(
    {"dify", "mcp-local", "mcp-hosted", "ai-sdk", "n8n", "langchain", "llama-index", "skill",
     "plugin"}
)

log = logging.getLogger("inferrail.hosted")
PROVIDER_KEY_HEADER = "x-provider-api-key"

# Payload-free client classes for the activation funnel (the operator report), so real SDK
# callers can be told apart from catalog crawlers and probes. Matched in order, lower-cased.
_CLIENTS = (
    ("openai/", "openai-sdk"), ("anthropic/", "anthropic-sdk"), ("x402scan", "x402scan"),
    ("agentcash", "agentcash"), ("agent402", "agent402"), ("inferrail", "inferrail"),
    ("curl", "curl"), ("python", "python"), ("httpx", "python"), ("aiohttp", "python"),
    ("node", "node"), ("undici", "node"), ("axios", "node"), ("go-http", "go"),
    ("bot", "crawler"), ("spider", "crawler"), ("crawl", "crawler"), ("mozilla", "browser"),
)  # fmt: skip


def client_class(user_agent: str | None) -> str:
    ua = (user_agent or "").lower()
    if not ua:
        return "none"
    return next((cls for needle, cls in _CLIENTS if needle in ua), "other")


MAINNET = "eip155:8453"
TESTNET = "eip155:84532"
BILLING_RULE = (
    "A governed run is a distinct work id (X-Inferrail-Attribute-Work-Id) in a UTC month. It is "
    "billed only if at least one of its calls is answered by the provider; runs whose calls all "
    "fail or are refused by their own budget cost nothing. Calls without a work id are each "
    "their own run."
)

# The engine's remediation text is written for the self-hosted gateway (inferrail.yaml, CLI
# commands). A Hosted customer can't act on those, so these codes get Hosted wording. The codes
# themselves are unchanged.
_HOSTED_REMEDIATION = {
    "INFERRAIL_E002": "Your provider rejected the key sent in X-Provider-Api-Key. Check that "
    "header; Inferrail never stores provider keys.",
    "INFERRAIL_E003": "Your provider is rate-limiting your key. Safe to retry with backoff.",
    "INFERRAIL_E004": "The provider call timed out. Safe to retry.",
    "INFERRAIL_E007": "Send a model id your provider accepts (e.g. gpt-4o-mini, claude-haiku-4-5).",
    "INFERRAIL_E008": "This is a service-side problem. Retry later.",
    "INFERRAIL_E010": "This run's ceiling (X-Inferrail-Budget-Usd) would be exceeded. A run "
    "keeps its first ceiling. Not retryable as-is: start a new work id with a larger ceiling "
    "only if the extra spend is intended.",
    "INFERRAIL_E012": "A budgeted run needs a model with a known price. Use a priced model, or "
    "send the call without X-Inferrail-Budget-Usd.",
    "INFERRAIL_E013": "Send X-Inferrail-Budget-Usd as a positive decimal (at most the per-run "
    "maximum in GET /pricing) together with X-Inferrail-Attribute-Work-Id, and the same value "
    "on every call of the run.",
    "INFERRAIL_E014": "Your provider refused this call: the provider account behind your key "
    "has no credits or quota left (for OpenAI, insufficient_quota). Inferrail's budget didn't "
    "block it and nothing was charged. Add credits or raise the limit with the provider, then "
    "retry; retrying before that won't help.",
}

_STATUS_BY_ERROR: list[tuple[type[InferrailError], int]] = [
    (AuthenticationError, 401),
    (BudgetExceededError, 402),
    # A budgeted call on a model with no verified price is refused before the provider, like
    # an over-ceiling call (402, as the open-source gateway answers). It is not a server error:
    # a 500 made SDK clients retry a request that can never succeed.
    (BudgetUnpricedModelError, 402),
    (BudgetDeclarationError, 400),
    # The provider's own quota or billing refusal (OpenAI `insufficient_quota`, sent as 429) is
    # not a server failure and not a rate limit: 402, never retried, as the OSS gateway answers.
    (UpstreamBudgetExceededError, 402),
    (RateLimitError, 429),
    (ProviderTimeoutError, 504),
    (InvalidRequestError, 400),
    (UnsupportedFeatureError, 400),
    (RoutingError, 400),
    (ProviderError, 502),
]


def openai_client_factory() -> httpx.AsyncClient | None:
    """Test seam (httpx.MockTransport), same as hosted/cost_gateway."""
    return None


def anthropic_client_factory() -> httpx.AsyncClient | None:
    return None


def stripe_client_factory() -> httpx.AsyncClient:
    return httpx.AsyncClient()


def authorization_checker(settings: Settings) -> Any:
    """`(authorizer, nonce) -> bool | None` against the chain, or None if no RPC is configured."""
    if not settings.rpc_url:
        return None
    return lambda authorizer, nonce: chain_check.authorization_used(
        settings.rpc_url or "", settings.x402_network, authorizer, nonce
    )


# CDP's x402 schema caps resource.description at 500 characters: a longer one makes the facilitator
# reject the offer ("invalid discovery configuration"), so it is never listed and may not settle.
X402_DESCRIPTION_MAX = 500


def _bundle_description(text: str) -> str:
    """The bundle offer's description, refused at startup if CDP would reject it."""
    if len(text) > X402_DESCRIPTION_MAX:
        raise ValueError(
            f"the bundle's x402 description is {len(text)} characters; CDP accepts at most "
            f"{X402_DESCRIPTION_MAX} (shorten it, or the base URL)"
        )
    return text


def bundle_terms(settings: Any) -> tuple[int, int, int, str]:
    """(paid credits, bonus credits, total, how to say it) for the prepaid bundle."""
    paid = int(settings.x402_bundle_credits)
    bonus = int(getattr(settings, "x402_bundle_bonus_credits", 0) or 0)
    said = f"{paid:,} Inferrail credits" + (f" + {bonus:,} bonus credits" if bonus else "")
    return paid, bonus, paid + bonus, said


def bundle_value(price_usd: str, credits: int, page_credits: int = 2) -> str:
    """What a bundle is worth next to paying per page, said only as far as its numbers bear it:
    the page price when every page is used, and from how many pages it is cheaper."""
    pages = credits // page_credits
    each = Decimal(page_credits) / 1000  # one credit is sold at $0.001
    price = Decimal(price_usd)
    if not pages:
        return ""
    if price / pages >= each:
        return f"The same ${each} a Web Read page as paying one at a time."
    return (
        f"${Decimal(f'{price / pages:.3g}'):f} a Web Read page if you use all {pages:,}, against "
        f"${each} one at a time: cheaper for more than {int(price / each):,} pages."
    )


def bundle_offer(price_usd: str, credits: int, page_credits: int = 2) -> dict[str, Any]:
    """The prepaid bundle as a schema.org Offer: what it costs, how many pages that buys, and the
    price of one if all are used, marked as needing the whole bundle, so that neither number
    passes for the price of a single page."""
    pages = credits // page_credits
    one = {"@type": "QuantitativeValue", "value": 1, "unitText": "page"}
    offer: dict[str, Any] = {
        "@type": "Offer",
        "name": "Prepaid bundle",
        "price": price_usd,
        "priceCurrency": "USD",
        "includesObject": {
            "@type": "TypeAndQuantityNode",
            "amountOfThisGood": pages,
            "unitText": "page",
        },
    }
    if pages:
        offer["priceSpecification"] = {
            "@type": "UnitPriceSpecification",
            "name": "Each page if all are used",
            "price": f"{Decimal(f'{Decimal(price_usd) / pages:.3g}').normalize():f}",
            "priceCurrency": "USD",
            "referenceQuantity": one,
            # Only to a buyer of the whole bundle: nobody can pay this for one page.
            "eligibleQuantity": {
                "@type": "QuantitativeValue",
                "minValue": pages,
                "unitText": "page",
            },
        }
    return offer


@dataclass(frozen=True)
class BundleTier:
    """One prepaid bundle: its price, the credits paid for and the bonus credits with them."""

    price_usd: str
    credits: int
    bonus: int

    @property
    def total(self) -> int:
        return self.credits + self.bonus

    @property
    def cents(self) -> int:
        return int(Decimal(self.price_usd) * 100)

    @property
    def atomic(self) -> int:  # USDC has 6 decimals
        return self.cents * 10_000


@dataclass(frozen=True)
class WalletSales:
    """What another route on this deployment needs to sell a keyless bundle through this ledger,
    under the same guards as the bundle's own route (sales caps, one unresolved purchase per
    wallet, pending record before settlement, reconciliation from the chain).

    `begin(payload, tier)` records the signed purchase as pending and returns (workspace, key or
    None, payment ref); it raises HTTPException, with nothing charged, when it can't be sold.
    `after_settle` / `settle_failed` are the x402 hooks the selling server must register.
    `balance(address)` is a wallet's public USDC balance in base units, or None if unknown."""

    pay_to: str
    network: str
    tiers: tuple[BundleTier, ...]
    begin: Callable[[Any, BundleTier], tuple[str, str | None, str]]
    is_open: Callable[[], bool]
    after_settle: Callable[[Any], Any]
    settle_failed: Callable[[Any], Any]
    balance: Callable[[str], int | None] = lambda _address: None


# Coarse client families for bundle price checks: the same table as Web Read's per-page funnel
# (hosted/web_read/service.py _CLIENTS), where the family predicts who pays.
BUNDLE_CLIENTS = (
    ("x402scan", "x402scan"), ("agentcash", "agentcash"), ("coinbase", "cdp"), ("cdp", "cdp"),
    ("inferrail", "inferrail"), ("curl", "curl"), ("python", "python"), ("httpx", "python"),
    ("aiohttp", "python"), ("node", "node"), ("undici", "node"), ("axios", "node"),
    ("go-http", "go"), ("bot", "crawler"), ("spider", "crawler"), ("crawl", "crawler"),
    ("mozilla", "browser"),
)  # fmt: skip


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    free_runs_per_month: int = 250
    per_work_max_usd: Decimal = Decimal("100")
    creation_enabled: bool = True
    max_workspaces: int = 10_000
    creations_per_ip_per_hour: int = 5
    # Free trial credits for a new workspace key (BG_TRIAL_CREDITS; 0 = off), so a developer can
    # try the credit-paid tools before buying. At most once per client address per 24 hours and
    # BG_TRIAL_GRANTS_PER_DAY keys a day in total. Recorded as source "trial" at $0: never revenue,
    # never a purchase, never refundable.
    trial_credits: int = 0
    trial_grants_per_day: int = 100
    max_body_bytes: int = 2_000_000
    x402_network: str = TESTNET
    x402_pay_to: str | None = None
    x402_pack_price_usd: str = "1.00"
    x402_pack_runs: int = 1000
    # Optional prepaid bundle sold at its own route (BG_X402_BUNDLE_PRICE_USD; unset = off).
    # The paid credits cost $0.001 each and no per-request price changes. With bonus credits the
    # bundle is a volume discount (`bundle_value` says how much); without them it is none.
    x402_bundle_price_usd: str | None = None
    x402_bundle_credits: int = 2000
    # Promotional credits granted with each bundle at $0 (a separate grant line): the paid
    # credits stay at $0.001 each, so no credits route is repriced. 0 = none (default).
    x402_bundle_bonus_credits: int = 0
    # Keyless bundle (BG_X402_BUNDLE_KEYLESS=1): a buyer with no workspace key pays from its
    # wallet and the answer carries a key for a workspace bound to that wallet, recoverable by
    # signing in with the same wallet (POST /v1/wallet/key). Off by default.
    x402_bundle_keyless: bool = False
    # A smaller bundle, sold only as an offer on Web Read's page route (READ_BUNDLE_OFFERS), at
    # the same $0.001 a credit and with no bonus (BG_X402_SMALL_BUNDLE_PRICE_USD; unset = off).
    x402_small_bundle_price_usd: str | None = None
    # Still smaller ones, largest first, on the same terms (BG_X402_STARTER_BUNDLES_USD, such as
    # "0.10,0.02"; unset = none): what a client with a small per-payment limit can buy.
    x402_starter_bundles_usd: tuple[str, ...] = ()
    # Key recovery by wallet sign-in (POST /v1/wallet/key) is not part of selling: it is on while
    # keyless sales are on OR any wallet-bound workspace exists, so pausing sales (this flag or
    # the bundle) never locks a buyer out of credits it already paid for.
    # BG_WALLET_KEY_RECOVERY=off is an emergency stop only (existing keys keep working).
    wallet_key_recovery_off: bool = False
    rpc_url: str | None = None
    reconcile_seconds: int = 60
    stripe: stripe_checkout.StripeConfig | None = None
    public_base_url: str = "http://localhost:8424"
    mount_prefix: str = ""
    client_ip_header: str = "true-client-ip"
    max_daily_sales_usd: Decimal = Decimal("100")
    max_outstanding_credits_usd: Decimal = Decimal("100")
    rate_limit_per_minute: int = 600
    operator_token: str | None = None

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        e = dict(os.environ if env is None else env)
        network = e.get("BG_X402_NETWORK", TESTNET)
        if network not in (MAINNET, TESTNET):
            raise ValueError(f"unsupported BG_X402_NETWORK {network}")
        pay_to = e.get("BG_X402_PAY_TO") or None
        if network == MAINNET and pay_to and e.get("BG_X402_MAINNET_APPROVED") != "1":
            raise RuntimeError("mainnet credit sales require BG_X402_MAINNET_APPROVED=1")
        if network == MAINNET and pay_to and not e.get("BG_BASE_RPC_URL"):
            # Without chain reconciliation, a payment that settled while the process crashed
            # could stay uncredited. Refuse rather than risk it.
            raise RuntimeError("mainnet credit sales require BG_BASE_RPC_URL for reconciliation")
        base = e.get("BG_PUBLIC_BASE_URL", "http://localhost:8424")
        bundle_price = e.get("BG_X402_BUNDLE_PRICE_USD", "").strip() or None
        bundle_credits = int(e.get("BG_X402_BUNDLE_CREDITS", "2000"))
        if bundle_price is not None:
            cents = Decimal(bundle_price) * 100
            if cents <= 0 or cents != cents.to_integral_value():
                raise ValueError("BG_X402_BUNDLE_PRICE_USD must be a positive whole-cent amount")
            if int(cents) * 10 != bundle_credits:
                # One credit is $0.001 on every rail; a bundle that changed it would reprice
                # every credits route. Refuse rather than sell a silent discount or markup.
                raise ValueError(
                    "a bundle must sell credits at $0.001 each: "
                    "BG_X402_BUNDLE_CREDITS = BG_X402_BUNDLE_PRICE_USD x 1000"
                )
        small_price = e.get("BG_X402_SMALL_BUNDLE_PRICE_USD", "").strip() or None
        if small_price is not None:
            cents = Decimal(small_price) * 100
            if cents <= 0 or cents != int(cents):
                raise ValueError("BG_X402_SMALL_BUNDLE_PRICE_USD must be a positive whole-cent "
                                 "amount")  # fmt: skip
            if bundle_price is None or cents >= Decimal(bundle_price) * 100:
                raise ValueError("BG_X402_SMALL_BUNDLE_PRICE_USD needs a larger "
                                 "BG_X402_BUNDLE_PRICE_USD")  # fmt: skip
        starters = tuple(
            p.strip() for p in e.get("BG_X402_STARTER_BUNDLES_USD", "").split(",") if p.strip()
        )
        above = small_price or bundle_price
        for p in starters:
            cents = Decimal(p) * 100
            if above is None or cents <= 0 or cents != int(cents) or cents >= Decimal(above) * 100:
                raise ValueError("BG_X402_STARTER_BUNDLES_USD must be whole-cent amounts, largest "
                                 "first, each below the other bundles")  # fmt: skip
            above = p
        if len(starters) > 2:
            # Each offer adds about 400 bytes to the 402's header; some clients stop at 8 KB.
            raise ValueError("BG_X402_STARTER_BUNDLES_USD takes at most 2 amounts")
        bundle_bonus = int(e.get("BG_X402_BUNDLE_BONUS_CREDITS", "0") or 0)
        if bundle_bonus and (bundle_price is None or not 0 < bundle_bonus <= bundle_credits):
            # Bonus credits exist only with a bundle, and never exceed the paid credits.
            raise ValueError(
                "BG_X402_BUNDLE_BONUS_CREDITS needs a bundle and must be between 0 and "
                "BG_X402_BUNDLE_CREDITS"
            )
        stripe = None
        if e.get("STRIPE_SECRET_KEY") and e.get("STRIPE_WEBHOOK_SECRET"):
            live = stripe_checkout.key_livemode(e["STRIPE_SECRET_KEY"])
            if not live and network != TESTNET and e.get("BG_STRIPE_ALLOW_TEST_KEY") != "1":
                # A test (Sandbox) key on a mainnet deployment would let anyone buy real
                # credits with Stripe's public test cards. Card sales stay off instead.
                log.error("STRIPE_SECRET_KEY is a test key on a mainnet deployment: card sales off")
            else:
                pack_runs = int(e.get("BG_STRIPE_PACK_RUNS", "10000"))
                pack_bonus = int(e.get("BG_STRIPE_PACK_BONUS_CREDITS", "0") or 0)
                if not 0 <= pack_bonus <= pack_runs:
                    raise RuntimeError(
                        "BG_STRIPE_PACK_BONUS_CREDITS must be between 0 and BG_STRIPE_PACK_RUNS"
                    )
                stripe = stripe_checkout.StripeConfig(
                    secret_key=e["STRIPE_SECRET_KEY"],
                    webhook_secret=e["STRIPE_WEBHOOK_SECRET"],
                    pack_price_cents=int(e.get("BG_STRIPE_PACK_CENTS", "1000")),
                    pack_runs=pack_runs,
                    pack_bonus=pack_bonus,
                    success_url=f"{base}/v1/credits/thanks",
                    cancel_url=f"{base}/pricing",
                )
        return cls(
            data_dir=Path(e.get("BG_DATA_DIR", "/tmp/inferrail_budget_gateway")),
            free_runs_per_month=int(e.get("BG_FREE_RUNS_PER_MONTH", "250")),
            per_work_max_usd=Decimal(e.get("BG_PER_WORK_MAX_USD", "100")),
            creation_enabled=e.get("BG_WORKSPACE_CREATION_ENABLED", "1") == "1",
            max_workspaces=int(e.get("BG_MAX_WORKSPACES", "10000")),
            creations_per_ip_per_hour=int(e.get("BG_CREATIONS_PER_IP_PER_HOUR", "5")),
            trial_credits=max(0, int(e.get("BG_TRIAL_CREDITS", "0"))),
            trial_grants_per_day=max(0, int(e.get("BG_TRIAL_GRANTS_PER_DAY", "100"))),
            max_body_bytes=int(e.get("BG_MAX_BODY_BYTES", "2000000")),
            x402_network=network,
            x402_pay_to=pay_to,
            x402_pack_price_usd=e.get("BG_X402_PACK_PRICE_USD", "1.00"),
            x402_pack_runs=int(e.get("BG_X402_PACK_RUNS", "1000")),
            x402_bundle_price_usd=bundle_price,
            x402_bundle_credits=bundle_credits,
            x402_bundle_bonus_credits=bundle_bonus,
            x402_small_bundle_price_usd=small_price,
            x402_starter_bundles_usd=starters,
            x402_bundle_keyless=e.get("BG_X402_BUNDLE_KEYLESS", "").strip().lower()
            in ("1", "true", "yes"),
            wallet_key_recovery_off=e.get("BG_WALLET_KEY_RECOVERY", "").strip().lower()
            in ("0", "off", "false", "no"),
            rpc_url=e.get("BG_BASE_RPC_URL") or None,
            reconcile_seconds=int(e.get("BG_RECONCILE_SECONDS", "60")),
            stripe=stripe,
            public_base_url=base,
            mount_prefix=e.get("BG_MOUNT_PREFIX", "").rstrip("/"),
            client_ip_header=e.get("BG_CLIENT_IP_HEADER", "true-client-ip").strip().lower(),
            max_daily_sales_usd=Decimal(e.get("BG_MAX_DAILY_SALES_USD", "100")),
            max_outstanding_credits_usd=Decimal(e.get("BG_MAX_OUTSTANDING_CREDITS_USD", "100")),
            rate_limit_per_minute=int(e.get("BG_RATE_LIMIT_PER_MINUTE", "600")),
            operator_token=e.get("BG_OPERATOR_TOKEN") or None,
        )


class _BodyLimit:
    """Refuse oversized request bodies, with or without `Content-Length` (chunked uploads are
    counted as they arrive). Bodies under the limit are buffered and replayed unchanged."""

    def __init__(self, app: Any, max_bytes: int) -> None:
        self.app, self.max_bytes = app, max_bytes

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        length = dict(scope.get("headers") or []).get(b"content-length", b"")
        if length.isdigit() and int(length) > self.max_bytes:
            await JSONResponse({"detail": "request body too large"}, 413)(scope, receive, send)
            return
        chunks: list[bytes] = []
        total, more = 0, True
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body = message.get("body", b"")
            total += len(body)
            if total > self.max_bytes:
                await JSONResponse({"detail": "request body too large"}, 413)(scope, receive, send)
                return
            chunks.append(body)
            more = message.get("more_body", False)
        data, replayed = b"".join(chunks), False

        async def replay() -> Any:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": data, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


class InstanceLockError(RuntimeError):
    pass


def _acquire_instance_lock(data_dir: Path) -> int:
    fd = os.open(data_dir / "instance.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as ex:
        os.close(fd)
        raise InstanceLockError(
            f"another Inferrail Hosted instance is using {data_dir}; exactly one instance per "
            "data directory is supported"
        ) from ex
    return fd


class _Stores:
    def __init__(self, data_dir: Path, pricing: PricingResolver, per_work_max: Decimal) -> None:
        self._dir, self._pricing, self._max = data_dir, pricing, per_work_max
        self._cache: dict[str, tuple[ReceiptsStore, BudgetEnforcer]] = {}
        self._lock = threading.Lock()

    def get(self, workspace_id: str) -> tuple[ReceiptsStore, BudgetEnforcer]:
        with self._lock:
            hit = self._cache.get(workspace_id)
            if hit is None:
                receipts = ReceiptsStore(self._dir / f"{workspace_id}-receipts.sqlite3")
                budgets = BudgetStore(self._dir / f"{workspace_id}-budgets.sqlite3")
                enforcer = BudgetEnforcer(
                    budgets,
                    receipts,
                    self._pricing,
                    per_work_max_usd=self._max,
                    allow_declared_budgets=True,
                )
                hit = self._cache[workspace_id] = (receipts, enforcer)
            return hit


def _pricing() -> PricingResolver:
    return PricingResolver(
        providers={
            "openai": ProviderConfig(type="openai", api_key_env="BG_UNUSED_OPENAI"),
            "anthropic": ProviderConfig(type="anthropic", api_key_env="BG_UNUSED_ANTHROPIC"),
        },
        overrides={},
    )


def _authorization(payload: Any) -> dict[str, Any]:
    auth = (getattr(payload, "payload", None) or {}).get("authorization") or {}
    return auth if isinstance(auth, dict) else {}


def _payer_signs_for_itself(payload: Any) -> bool:
    """True only when the payment's EIP-3009 signature is a plain ECDSA signature by its `from`
    address: an ordinary wallet (or an EIP-7702 account, which still signs with its own key).
    Such a wallet can later sign the EIP-191 sign-in that recovers a lost key. A smart-contract
    wallet (EIP-1271, or EIP-6492 before deployment) can't, so it must not buy without a key
    until sign-in supports it. Offline (no RPC); anything unreadable is False."""
    try:
        from x402.mechanisms.evm.eip712 import build_typed_data_for_signing, hash_typed_data
        from x402.mechanisms.evm.erc6492 import is_erc6492_signature
        from x402.mechanisms.evm.types import ExactEIP3009Payload
        from x402.mechanisms.evm.utils import get_evm_chain_id, hex_to_bytes
        from x402.mechanisms.evm.verify import verify_eoa_signature

        evm = ExactEIP3009Payload.from_dict(payload.payload)
        signature = hex_to_bytes(evm.signature or "")
        if len(signature) != 65 or is_erc6492_signature(signature):
            return False
        accepted = payload.accepted
        extra = accepted.extra or {}
        typed = build_typed_data_for_signing(
            evm.authorization,
            get_evm_chain_id(str(accepted.network)),
            accepted.asset,
            str(extra["name"]),
            str(extra["version"]),
        )
        return verify_eoa_signature(
            hash_typed_data(*typed), signature, evm.authorization.from_address
        )
    except Exception:  # noqa: BLE001 -- not provably the payer's own key: no keyless purchase
        return False


def _payment_ref(payload: Any) -> str | None:
    auth = _authorization(payload)
    nonce, payer = auth.get("nonce"), auth.get("from")
    return f"{str(payer).lower()}:{str(nonce).lower()}" if nonce and payer else None


def _agent_guide(p: dict[str, Any], settings: Settings) -> str:
    """`/llms.txt`: the whole contract in one plain-text page, generated from live settings so
    it can't drift from what this deployment actually does."""
    base = settings.public_base_url
    x402 = p["credits"].get("x402")
    card = p["credits"].get("card")
    if x402:
        buy = (
            f"- USDC over x402 ({x402['network']}): POST {x402['url']} with your workspace key. "
            "The first response is HTTP 402 with a PAYMENT-REQUIRED header (x402 v2, scheme "
            f"exact, ${x402['price_usd']} to {x402['pay_to']}). Sign it with your wallet and "
            "repeat the same request with the PAYMENT-SIGNATURE header. "
            f"One pack = {x402['governed_runs']:,} governed runs. No account.\n"
            "- Each signed payment adds credits at most once; re-sending the same signed "
            "payment can't charge twice. Its id is payment_ref = '<payer>:<nonce>' (both "
            "lower-case, from the authorization you signed).\n"
            "- After you send PAYMENT-SIGNATURE:\n"
            f"  - HTTP 200 (status settled): paid and credited. See GET {base}/v1/workspace.\n"
            "  - HTTP 402, or a timeout: do NOT sign a new payment yet. Look up your payment_ref "
            f"in GET {base}/v1/workspace/ledger -> purchases:\n"
            "    - pending: wait; it is settled or failed from on-chain state within a few "
            "minutes;\n"
            "    - settled: you were charged once and credited;\n"
            "    - failed, or not listed: you were not charged; you may pay again.\n"
            "  - HTTP 503: a sales limit is reached; nothing is charged. Retry later.\n"
        )
    else:
        buy = "- Credit purchases are not open on this deployment yet.\n"
    bundle = p["credits"].get("x402_bundle")
    if bundle and bundle.get("key_needed") is False:
        buy += (
            f"- Optional bundle: POST {bundle['url']} the same way, with no key needed: "
            f"${bundle['price_usd']} in one payment for {bundle['credits']:,} credits "
            f"({bundle['credits'] // 2:,} Web Read pages at 2 credits each). "
            f"{bundle_value(bundle['price_usd'], bundle['credits'])} Buy a bundle only if your "
            f"spending policy allows a ${bundle['price_usd']} payment.\n"
            "  - With no key, from a wallet that signs for itself: the answer carries api_key, "
            "a key for these credits, shown once: store it. Paying again from the same wallet "
            "adds to the same credits.\n"
            f"  - Lost the key, or the answer? Don't pay again: {bundle['key_recovery']} with "
            "no header returns a sign-in-with-x challenge (no payment); sign it with the paying "
            "wallet for a new key, then read purchases in GET "
            f"{base}/v1/workspace/ledger as above.\n"
            "  - A smart-contract wallet is refused with no key (409, nothing charged): send "
            "your workspace key. A key sent always gets the credits.\n"
        )
    elif bundle:
        buy += (
            f"- Optional bundle: POST {bundle['url']} with your workspace key, the same way: "
            f"${bundle['price_usd']} in one payment for {bundle['credits']:,} credits "
            f"({bundle['credits'] // 2:,} Web Read pages at 2 credits each). "
            f"{bundle_value(bundle['price_usd'], bundle['credits'])} Same outcomes and "
            "payment_ref as above. Buy a bundle only if your spending policy allows a "
            f"${bundle['price_usd']} payment.\n"
        )
    if card:
        buy += (
            f"- Card: {card['endpoint']} returns a Stripe Checkout URL. "
            "A person completes checkout; no automatic replenishment.\n"
        )
    return (
        "# Inferrail Hosted\n\n"
        "> Per-run dollar budgets for AI agents. A call that would push a run past its ceiling "
        "is refused before it reaches OpenAI or Anthropic. The ceiling is shared by every "
        "agent and machine using the same workspace and work id. Bring your own provider key; "
        "it is never stored. Receipts hold costs and ids, never prompts or responses.\n\n"
        "## Start (no account)\n"
        f'1. POST {base}/v1/workspaces -> {{"api_key": "irw_..."}}. Shown once; keep it.\n'
        "2. Send every call with:\n"
        "   - workspace key: `Authorization: Bearer <api_key>` or `x-api-key: <api_key>`\n"
        "   - provider key: `X-Provider-Api-Key: <your OpenAI or Anthropic key>`\n"
        "   - run id: `X-Inferrail-Attribute-Work-Id: <id>` (one id per task/run)\n"
        "   - ceiling: `X-Inferrail-Budget-Usd: <usd>` (e.g. 0.50; max "
        f"{p['per_run_budget_max_usd']})\n"
        f"3. OpenAI shape: POST {base}/v1/chat/completions (OpenAI SDK base_url = {base}/v1, "
        "api_key = workspace key).\n"
        f"   Anthropic shape: POST {base}/v1/messages (Anthropic SDK base_url = {base}, "
        "api_key = workspace key).\n\n"
        "## Budgets\n"
        "- The first ceiling declared for a work id is kept for the whole run; a different "
        "value later is refused (400).\n"
        "- Without X-Inferrail-Budget-Usd a call is metered and receipted but not capped.\n"
        "- Over the ceiling: HTTP 402, error.type BudgetExceededError, code INFERRAIL_E010. "
        "Nothing reached the provider. Not retryable as-is.\n\n"
        "## Usage and receipts\n"
        f"- GET {base}/v1/workspace: runs this month, free runs left, credits left.\n"
        f"- GET {base}/v1/work/<work id>: the run's calls, cost and receipts.\n"
        f"- GET {base}/v1/workspace/ledger: credit purchases, refunds and pending payments.\n\n"
        "## Price\n"
        f"- {BILLING_RULE}\n"
        f"- {p['free_governed_runs_per_month']} governed runs per workspace per month free "
        f"(resets 00:00 UTC on the 1st), then ${p['price_per_governed_run_usd']} per run from "
        "prepaid credits. No subscription, no auto top-up, no overage.\n"
        "- Allowance and credits used up: HTTP 402 with detail.error allowance_exhausted, "
        "before the provider is called.\n"
        "- Model spend is billed by your provider on your own key.\n"
        f"- Machine-readable: GET {base}/pricing\n\n"
        "## Buying credits\n"
        f"{buy}\n"
        "## Errors and retries\n"
        "- 400: missing provider key, bad budget header or conflicting ceiling. Fix the request.\n"
        "- 401: missing or invalid workspace key.\n"
        "- 402: run ceiling (BudgetExceededError), a budgeted call on an unpriced model "
        "(BudgetUnpricedModelError, INFERRAIL_E012) or allowance_exhausted. Not retryable as-is.\n"
        "- 413: request body too large.\n"
        "- 429: workspace rate limit; wait for the Retry-After seconds.\n"
        "- 502/504: provider error or timeout; error.remediation says whether to retry.\n\n"
        "## Free alternative\n"
        "The open-source gateway does the same per-run enforcement on one machine: "
        "pip install inferrail. Hosted is for many agents or machines sharing one budget "
        "ledger without running it yourself.\n\n"
        f"OpenAPI: {base}/openapi.json\n"
    )


def _next_month_utc(now: float | None = None) -> str:
    """When the free allowance resets: 00:00 UTC on the 1st of next month (ISO 8601)."""
    t = time.gmtime(time.time() if now is None else now)
    year, month = (t.tm_year + 1, 1) if t.tm_mon == 12 else (t.tm_year, t.tm_mon + 1)
    return f"{year:04d}-{month:02d}-01T00:00:00Z"


def _scrub(text: str, request: Request) -> str:
    key = request.headers.get(PROVIDER_KEY_HEADER, "").strip()
    return text.replace(key, "[redacted]") if len(key) >= 8 else text


def create_app(settings: Settings, *, facilitator: Any | None = None) -> FastAPI:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    lock_fd = _acquire_instance_lock(settings.data_dir)
    ledger = WorkspaceLedger(
        settings.data_dir / "workspaces.sqlite3", free_runs_per_month=settings.free_runs_per_month
    )
    released = ledger.release_orphaned_holds()
    if released:
        log.warning("released %d run holds left by a previous process", released)
    pricing_resolver = _pricing()  # stateless; shared by every workspace
    stores = _Stores(settings.data_dir, pricing_resolver, settings.per_work_max_usd)
    creations: dict[str, list[float]] = {}
    trials: dict[str, float] = {}  # client address -> when it last received trial credits
    checker = authorization_checker(settings) if settings.x402_pay_to else None

    def _within_daily_sales_cap(cents: int) -> None:
        """Bounded experiment. Two separate limits on refund exposure:
        - daily: confirmed plus pending sales in the last 24 hours;
        - outstanding: the value of all unspent prepaid credits plus pending purchases."""
        sold = ledger.sales_cents_since(time.time() - 86_400)
        if sold + cents > int(settings.max_daily_sales_usd * 100):
            raise HTTPException(503, "daily credit sales limit reached; try again tomorrow")
        owed = ledger.outstanding_liability_cents()
        if owed + cents > int(settings.max_outstanding_credits_usd * 100):
            raise HTTPException(503, "credit sales are paused: outstanding prepaid credit limit")

    def reconcile() -> dict[str, int] | None:
        return ledger.reconcile_pending(checker) if checker else None

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        task = None
        if checker:
            await asyncio.to_thread(reconcile)

            async def loop() -> None:
                while True:
                    await asyncio.sleep(settings.reconcile_seconds)
                    try:
                        await asyncio.to_thread(reconcile)
                    except Exception:  # keep reconciling; never take the API down
                        log.exception("reconciliation pass failed")

            task = asyncio.create_task(loop())
        yield
        if task:
            task.cancel()

    app = FastAPI(title="Inferrail Hosted", lifespan=lifespan)
    app.state.ledger = ledger
    app.state.reconcile = reconcile

    def release_instance_lock() -> None:
        with contextlib.suppress(OSError):
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

    app.state.release_instance_lock = release_instance_lock

    app.add_middleware(_BodyLimit, max_bytes=settings.max_body_bytes)
    calls: dict[str, deque[float]] = defaultdict(deque)

    # -- published terms ---------------------------------------------------------------------------
    def price_sheet() -> dict[str, Any]:
        rails: dict[str, Any] = {}
        if settings.x402_pay_to:
            rails["x402"] = {
                "endpoint": f"POST {settings.mount_prefix}/v1/credits/x402",
                "url": settings.public_base_url + "/v1/credits/x402",
                "pay_to": settings.x402_pay_to,
                "network": settings.x402_network,
                "asset": "USDC",
                "price_usd": settings.x402_pack_price_usd,
                "governed_runs": settings.x402_pack_runs,
                "account_needed": False,
            }
            if settings.x402_bundle_price_usd:
                rails["x402_bundle"] = {
                    "endpoint": f"POST {settings.mount_prefix}/v1/credits/x402/bundle",
                    "url": settings.public_base_url + "/v1/credits/x402/bundle",
                    "pay_to": settings.x402_pay_to,
                    "network": settings.x402_network,
                    "asset": "USDC",
                    "price_usd": settings.x402_bundle_price_usd,
                    "credits": bundle_terms(settings)[2],
                    "paid_credits": settings.x402_bundle_credits,
                    "bonus_credits": settings.x402_bundle_bonus_credits,
                    "credit_price_usd": "0.001",
                    "amount_atomic": str(int(Decimal(settings.x402_bundle_price_usd) * 10**6)),
                    "purchase_type": "prepaid_bundle",
                    "optional": True,
                    "offer": bundle_offer(
                        settings.x402_bundle_price_usd, bundle_terms(settings)[2]
                    ),
                    "account_needed": False,
                    "note": "Optional. "
                    + bundle_value(settings.x402_bundle_price_usd, bundle_terms(settings)[2])
                    + " Buy it when your operator's "
                    "spending policy allows prepaid purchases, or (unless that policy forbids "
                    "them) when the pages you still have "
                    "to read in your task would cost more than the bundle at $0.002 each and the "
                    "bundle fits your budget. Credits don't expire; unused credits aren't "
                    "refunded.",
                }
                if settings.x402_bundle_keyless:
                    rails["x402_bundle"].update(
                        key_needed=False,
                        key_needed_note="Pay with no key from a wallet that signs for itself: "
                        "the answer carries a key for the credits, shown once. A smart-contract "
                        "wallet sends a workspace key. A key sent gets the credits.",
                        key_recovery=f"POST {settings.public_base_url}/v1/wallet/key",
                    )  # fmt: skip
        if settings.stripe:
            rails["card"] = {
                "endpoint": f"POST {settings.mount_prefix}/v1/credits/checkout",
                "price_usd": f"{settings.stripe.pack_price_cents / 100:.2f}",
                "governed_runs": settings.stripe.pack_runs + settings.stripe.pack_bonus,
            }
            if settings.stripe.pack_bonus:
                rails["card"].update(
                    credits=settings.stripe.pack_runs + settings.stripe.pack_bonus,
                    paid_credits=settings.stripe.pack_runs,
                    bonus_credits=settings.stripe.pack_bonus,
                )
        return {
            "product": "Inferrail Hosted",
            "status": "experimental pricing",
            "billable_unit": BILLING_RULE,
            "free_governed_runs_per_month": settings.free_runs_per_month,
            "price_per_governed_run_usd": "0.001",
            "credits": rails,
            "credit_purchases_open": bool(rails),
            "per_run_budget_max_usd": str(settings.per_work_max_usd),
            "api_base_url": settings.public_base_url + "/v1",
            "docs": {
                "llms_txt": settings.public_base_url + "/llms.txt",
                "openapi": settings.public_base_url + "/openapi.json",
            },
            "no_surprise_charges": (
                "Credits are prepaid; there is no subscription, no auto top-up and no overage "
                "billing. When the allowance and credits run out, calls are refused with 402 "
                "before reaching the provider."
            ),
            "subscription": None,
            "self_hosted": (
                "The open-source gateway is free and unrestricted: pip install inferrail"
            ),
            "provider_spend": (
                "Billed by your provider on your own key. Inferrail never resells model access "
                "and never stores your provider key."
            ),
            "deployment": "single instance; budgets are shared by every client of a workspace",
        }

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/pricing")
    async def pricing() -> dict[str, Any]:
        return price_sheet()

    @app.get("/llms.txt", response_class=PlainTextResponse)
    async def llms() -> str:
        return _agent_guide(price_sheet(), settings)

    # -- workspaces -------------------------------------------------------------------------------
    def _new_workspace(request: Request) -> tuple[str, str]:
        """Create a workspace under the same limits for every entry point (API or browser)."""
        if not settings.creation_enabled:
            raise HTTPException(503, "workspace creation is paused")
        if ledger.count_workspaces() >= settings.max_workspaces:
            raise HTTPException(503, "workspace capacity reached")
        ip = (
            request.headers.get(settings.client_ip_header, "").strip()
            if settings.client_ip_header
            else ""
        ) or (request.client.host if request.client else "unknown")
        now = time.time()
        recent = [t for t in creations.get(ip, []) if now - t < 3600]
        if len(recent) >= settings.creations_per_ip_per_hour:
            raise HTTPException(429, "too many workspaces created from this address")
        creations[ip] = [*recent, now]
        workspace_id, api_key = ledger.create_workspace()
        ledger.count_event(
            workspace_id, f"created_by:{client_class(request.headers.get('user-agent'))}"
        )
        request.state.trial_credits = _grant_trial(ip, workspace_id, now)
        return workspace_id, api_key

    def _grant_trial(ip: str, workspace_id: str, now: float) -> int:
        """Trial credits for a new key, or 0: off, this address had a trial in the last 24
        hours, or today's trial budget is spent."""
        if settings.trial_credits <= 0:
            return 0
        midnight = int(now) - int(now) % 86_400
        # Counted from the ledger, so a restart or redeploy can't reopen today's budget.
        if ledger.grants_since("trial", midnight) >= settings.trial_grants_per_day:
            return 0
        if now - trials.get(ip, 0.0) < 86_400:
            return 0
        if not ledger.grant("trial", f"trial:{workspace_id}", workspace_id,
                            settings.trial_credits, 0):  # fmt: skip
            return 0
        trials[ip] = now
        if len(trials) > 50_000:
            for key in [k for k, t in trials.items() if now - t >= 86_400]:
                del trials[key]
        ledger.count_event(workspace_id, "trial_granted")
        return settings.trial_credits

    @app.post("/v1/workspaces", status_code=201)
    async def create_workspace(request: Request) -> dict[str, Any]:
        workspace_id, api_key = _new_workspace(request)
        trial = getattr(request.state, "trial_credits", 0)
        return {
            "workspace_id": workspace_id,
            "api_key": api_key,
            **({"trial_credits": trial,
                "trial_note": f"{trial} free trial credits: {trial // 2} Web Read pages at 2 "
                              "credits each; other tools use their own credit price. Trial "
                              "credits don't pay for Robust Read or Web Search. Top up by card "
                              f"at POST {settings.public_base_url}/v1/credits/checkout."}
               if trial else {}),  # fmt: skip
            "api_key_notice": "Shown once. Inferrail stores only its hash.",
            "base_url": settings.public_base_url + "/v1",
            "next": f"POST {settings.public_base_url}/v1/chat/completions (OpenAI shape) or "
            f"{settings.public_base_url}/v1/messages (Anthropic shape) with "
            "Authorization: Bearer <api_key>, X-Provider-Api-Key: <your provider key>, "
            "X-Inferrail-Attribute-Work-Id: <run id> and X-Inferrail-Budget-Usd: <ceiling>. "
            "Every agent using the same run id shares that ceiling.",
            "pricing": price_sheet(),
        }

    def _workspace(request: Request) -> str:
        # `Authorization: Bearer` (OpenAI SDKs, curl) or `x-api-key` (the Anthropic SDK's
        # default for `api_key=`). The provider key never travels in either.
        header = request.headers.get("authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        token = token or request.headers.get("x-api-key", "").strip()
        workspace_id = ledger.authenticate(token) if token else None
        if workspace_id is None:
            raise HTTPException(
                401,
                "missing or invalid workspace key: send it as 'Authorization: Bearer <key>' or "
                "'x-api-key: <key>'. Create one with POST "
                f"{settings.public_base_url}/v1/workspaces",
            )
        now = time.monotonic()
        window = calls[workspace_id]
        while window and now - window[0] > 60:
            window.popleft()
        if len(window) >= settings.rate_limit_per_minute:
            retry_after = max(1, int(60 - (now - window[0])) + 1)
            raise HTTPException(
                429,
                f"workspace rate limit reached ({settings.rate_limit_per_minute}/minute); retry "
                f"after {retry_after}s",
                headers={"Retry-After": str(retry_after)},
            )
        window.append(now)
        request.state.workspace_id = workspace_id
        return workspace_id

    require_workspace = Depends(_workspace)

    @app.get("/v1/workspace")
    async def workspace_status(
        request: Request, workspace_id: str = require_workspace
    ) -> dict[str, Any]:
        label = request.headers.get("x-inferrail-source", "").strip().lower()
        if label in INTEGRATION_SOURCES:  # e.g. Dify checks a key when it is saved
            ledger.count_event(workspace_id, f"source:{label}:key_check")
        u = ledger.usage(workspace_id)
        return {
            "workspace_id": workspace_id,
            "month": u.month,
            "governed_runs": u.month_runs,
            "billed_runs": u.billed_runs,
            "free_runs_remaining": u.free_runs_remaining,
            "credits_remaining": u.credits_remaining,
            "pricing": price_sheet(),
        }

    @app.get("/v1/workspace/ledger")
    async def workspace_ledger(workspace_id: str = require_workspace) -> dict[str, Any]:
        return ledger.statement(workspace_id)

    # -- proxy ------------------------------------------------------------------------------------
    @app.exception_handler(InferrailError)
    async def inferrail_error(request: Request, exc: InferrailError) -> JSONResponse:
        status = next((s for t, s in _STATUS_BY_ERROR if isinstance(exc, t)), 500)
        workspace_id = getattr(request.state, "workspace_id", None)
        if workspace_id and isinstance(exc, BudgetExceededError | BudgetUnpricedModelError):
            ledger.count_event(workspace_id, "budget_refused")
            if isinstance(exc, BudgetUnpricedModelError):  # a model our catalog can't price
                ledger.count_event(workspace_id, "unpriced_model")
        code = code_for(exc)
        body = ErrorResponse(
            error=ErrorDetail(
                message=_scrub(str(exc), request),
                type=type(exc).__name__,
                code=code.code,
                remediation=_HOSTED_REMEDIATION.get(code.code, code.remediation),
                docs_url=docs_url_for(code.code),
            )
        )
        return JSONResponse(status_code=status, content=body.model_dump())

    @app.exception_handler(Exception)
    async def unexpected_error(_: Request, exc: Exception) -> JSONResponse:
        log.error("unhandled %s", type(exc).__name__)  # never the message: it could hold a key
        return JSONResponse({"detail": "internal error"}, status_code=500)

    def _admit(request: Request, workspace_id: str) -> tuple[dict[str, str], Decimal | None, Any]:
        ledger.count_event(
            workspace_id, f"call_by:{client_class(request.headers.get('user-agent'))}"
        )
        provider_key = request.headers.get(PROVIDER_KEY_HEADER, "").strip()
        if not provider_key:
            ledger.count_event(workspace_id, "missing_provider_key")
            raise HTTPException(400, "send your provider key in X-Provider-Api-Key")
        attributes = extract_attributes(request.headers)
        declared = extract_declared_budget(request.headers)
        work_id = attributes.setdefault("work_id", f"call_{uuid.uuid4().hex[:16]}")
        admission = ledger.hold_run(workspace_id, work_id)
        if not admission.admitted:
            ledger.count_event(workspace_id, "allowance_exhausted")
            rails = price_sheet()["credits"]
            how = (
                "Buy credits to continue (see 'purchase')"
                if rails
                else "Credit purchases are not open on this deployment yet"
            )
            raise HTTPException(
                status_code=402,
                detail={
                    "error": "allowance_exhausted",
                    "message": "This month's free governed runs are used and no credits remain. "
                    f"{how}, or wait for the monthly reset. Nothing was sent to the provider.",
                    "purchase": rails,
                    "free_allowance_resets_at": _next_month_utc(),
                    "pricing_url": settings.public_base_url + "/pricing",
                },
            )
        return attributes, declared, (workspace_id, admission.month, work_id)

    async def _run(
        engine: Any,
        provider: Any,
        payload: Any,
        request: Request,
        workspace_id: str,
        serialize: Any,
    ) -> Any:
        attributes, declared, hold = _admit(request, workspace_id)
        if payload.stream:
            try:
                body = await engine.prepare_stream(
                    payload, attributes=attributes, declared_budget_usd=declared
                )
            except BaseException:
                ledger.finish_call(*hold, answered=False)
                await provider.aclose()
                raise

            async def stream() -> AsyncIterator[bytes]:
                try:
                    async for chunk in body:
                        yield chunk
                finally:
                    ledger.finish_call(*hold, answered=True)
                    await provider.aclose()

            return StreamingResponse(stream(), media_type="text/event-stream")
        answered = False
        try:
            result = await engine.execute(
                payload, attributes=attributes, declared_budget_usd=declared
            )
            answered = True
            return serialize(result)
        finally:
            ledger.finish_call(*hold, answered=answered)
            await provider.aclose()

    @app.post("/v1/chat/completions", response_model=None)
    async def chat_completions(
        payload: ChatCompletionRequest, request: Request, workspace_id: str = require_workspace
    ) -> Any:
        receipts, enforcer = stores.get(workspace_id)
        provider = OpenAIProvider(
            name="openai",
            api_key=request.headers.get(PROVIDER_KEY_HEADER, "").strip(),
            base_url="https://api.openai.com/v1",
            is_verified_openai=True,
            client=openai_client_factory(),
        )
        engine = InferenceEngine(
            Router(routes={}, default_provider="openai"),
            {"openai": provider},
            NullTelemetrySink(),
            pricing_resolver,
            receipts,
            budgets=enforcer,
        )
        return await _run(engine, provider, payload, request, workspace_id, lambda r: r)

    @app.post("/v1/messages", response_model=None)
    async def messages(
        payload: MessagesRequest, request: Request, workspace_id: str = require_workspace
    ) -> Any:
        receipts, enforcer = stores.get(workspace_id)
        provider = AnthropicProvider(
            name="anthropic",
            api_key=request.headers.get(PROVIDER_KEY_HEADER, "").strip(),
            base_url="https://api.anthropic.com/v1",
            client=anthropic_client_factory(),
        )
        engine = AnthropicInferenceEngine(
            Router(routes={}, default_provider="anthropic"),
            {"anthropic": provider},
            NullTelemetrySink(),
            pricing_resolver,
            receipts,
            budgets=enforcer,
        )
        return await _run(
            engine,
            provider,
            payload,
            request,
            workspace_id,
            lambda r: JSONResponse(
                r.model_dump(mode="json", exclude={"usage": absent_cache_usage_fields(r.usage)})
            ),
        )

    @app.get("/v1/work/{work_id}")
    async def work(work_id: str, workspace_id: str = require_workspace) -> dict[str, Any]:
        receipts, _ = stores.get(workspace_id)
        rows = receipts.query(work_id=work_id)
        priced = [r.estimated_cost_usd for r in rows if r.estimated_cost_usd is not None]
        return {
            "work_id": work_id,
            "calls": len(rows),
            "cost_usd": str(sum(priced, Decimal(0))),
            "unpriced_calls": len(rows) - len(priced),
            "unsuccessful_calls": sum(1 for r in rows if r.status != "success"),
            "receipts": [
                {
                    "request_id": r.request_id,
                    "model": r.model,
                    "status": r.status,
                    "estimated_cost_usd": None
                    if r.estimated_cost_usd is None
                    else str(r.estimated_cost_usd),
                }
                for r in rows
            ],
        }

    # -- operator ---------------------------------------------------------------------------------
    @app.get("/v1/operator/report", include_in_schema=False)
    async def operator_report(request: Request) -> dict[str, Any]:
        """The operator's funnel, money and liability report (report.py). Off (404) unless
        BG_OPERATOR_TOKEN is set. Internal workspaces and test wallets to leave out of the
        commercial numbers are passed by the caller: `?exclude=ws_a:test,ws_b:founder` and
        `?exclude_wallets=0xabc:test`."""
        if not settings.operator_token:
            raise HTTPException(404)
        header = request.headers.get("authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if not hmac.compare_digest(token.encode(), settings.operator_token.encode()):
            raise HTTPException(401, "operator token required")
        q = request.query_params
        return await asyncio.to_thread(
            report.build,
            ledger,
            exclude_workspaces=report.parse_labels(q.get("exclude", "")),
            exclude_wallets=report.parse_labels(q.get("exclude_wallets", "")),
        )

    # -- credits: card ----------------------------------------------------------------------------
    @app.post("/v1/credits/checkout")
    async def checkout(request: Request, workspace_id: str = require_workspace) -> dict[str, str]:
        if settings.stripe is None:
            raise HTTPException(501, "card purchases are not enabled on this deployment")
        packs_raw = request.query_params.get("packs", "1")
        if not packs_raw.isdigit() or not 1 <= int(packs_raw) <= 100:
            raise HTTPException(400, "packs must be 1-100")
        _within_daily_sales_cap(int(packs_raw) * settings.stripe.pack_price_cents)
        async with stripe_client_factory() as client:
            url = await stripe_checkout.create_session(
                settings.stripe, workspace_id, int(packs_raw), client
            )
        return {"checkout_url": url, "note": "Credits are added when Stripe confirms payment."}

    # -- browser start page: create a key, fund it once by card ------------------------------
    def _origin() -> str:
        base = settings.public_base_url
        prefix = getattr(settings, "mount_prefix", "") or ""
        return base[: -len(prefix)] if prefix and base.endswith(prefix) else base

    def _pack_line() -> str:
        cfg = settings.stripe
        if cfg is None:
            return ""
        return start_page.pack_line(cfg.pack_price_cents, cfg.pack_runs, cfg.pack_bonus)

    async def _checkout_url(workspace_id: str) -> str | None:
        if settings.stripe is None:
            return None
        _within_daily_sales_cap(settings.stripe.pack_price_cents)
        async with stripe_client_factory() as client:
            return await stripe_checkout.create_session(settings.stripe, workspace_id, 1, client)

    def _html(body: str, status: int = 200) -> HTMLResponse:
        # Never cached: the created-key page holds a secret shown once.
        return HTMLResponse(body, status_code=status, headers={"cache-control": "no-store"})

    @app.get("/v1/start", response_class=HTMLResponse)
    async def start() -> HTMLResponse:
        cfg = settings.stripe
        cents, credits = (cfg.pack_price_cents, cfg.pack_runs) if cfg else (1000, 10_000)
        page = start_page.start(settings.public_base_url, cents, credits, cfg is not None,
                                settings.trial_credits, cfg.pack_bonus if cfg else 0)  # fmt: skip
        return _html(page)

    @app.post("/v1/start", response_class=HTMLResponse)
    async def start_create(request: Request) -> HTMLResponse:
        try:
            workspace_id, api_key = _new_workspace(request)
            url = await _checkout_url(workspace_id)
        except HTTPException as ex:
            page = start_page.problem(str(ex.detail), settings.public_base_url)
            return _html(page, ex.status_code)
        page = start_page.created(settings.public_base_url, _origin(), api_key, url, _pack_line(),
                                  getattr(request.state, "trial_credits", 0))
        return _html(page, 201)

    @app.post("/v1/start/top-up", response_class=HTMLResponse)
    async def start_top_up(request: Request) -> HTMLResponse:
        from urllib.parse import parse_qs

        raw = (await request.body())[:4096].decode("utf-8", "replace")
        key = (parse_qs(raw).get("api_key") or [""])[0].strip()
        workspace_id = ledger.authenticate(key) if key else None
        if workspace_id is None:
            page = start_page.problem("That API key is not valid.", settings.public_base_url)
            return _html(page, 401)
        try:
            url = await _checkout_url(workspace_id)
        except HTTPException as ex:
            page = start_page.problem(str(ex.detail), settings.public_base_url)
            return _html(page, ex.status_code)
        return _html(start_page.top_up(url, _pack_line(), settings.public_base_url))

    @app.post("/v1/stripe/webhook")
    async def stripe_webhook(request: Request) -> dict[str, Any]:
        if settings.stripe is None:
            raise HTTPException(404)
        raw = await request.body()
        try:
            event = stripe_checkout.verify_event(
                raw, request.headers.get("stripe-signature", ""), settings.stripe.webhook_secret
            )
        except stripe_checkout.SignatureError as ex:
            raise HTTPException(400, f"invalid signature: {ex}") from ex
        if not stripe_checkout.event_matches_mode(event, settings.stripe):
            # A Sandbox event on a live deployment (or the reverse) never moves credits.
            log.warning("ignored a Stripe event from the other mode (livemode=%s)",
                        event.get("livemode"))  # fmt: skip
            return {"granted": False, "reason": "event livemode does not match this deployment"}
        refund = stripe_checkout.refunded_charge(event)
        if refund is not None:
            intent, refunded = refund
            reversed_runs = ledger.apply_refund("stripe", None, refunded, external_id=intent)
            return {"refund_applied": reversed_runs is not None, "runs_reversed": reversed_runs}
        if str(event.get("type", "")).startswith("charge.dispute."):
            dispute = stripe_checkout.disputed_charge(event)
            if dispute is None:
                log.error("card dispute event not understood; no credits withheld: check Stripe")
                return {"dispute_recorded": False}
            dispute_id, intent, cents, state, at = dispute
            known = ledger.record_dispute("stripe", dispute_id, intent, cents, state, at)
            log.warning("card dispute %s: %s (%d cents)", dispute_id, state, cents)
            return {"dispute_recorded": True, "state": state, "purchase_known": known}
        paid = stripe_checkout.paid_session(event)
        if paid is None:
            return {"granted": False, "reason": "not a paid checkout session"}
        session_id, workspace_id, packs, amount, intent = paid
        if amount != packs * settings.stripe.pack_price_cents:
            log.error(
                "checkout %s amount %d does not match the published price", session_id, amount
            )
            return {"granted": False, "reason": "amount does not match the published price"}
        granted = ledger.grant(
            "stripe",
            session_id,
            workspace_id,
            packs * settings.stripe.pack_runs,
            amount,
            external_id=intent,
            bonus_runs=stripe_checkout.session_bonus(event, settings.stripe, packs),
        )
        return {"granted": granted}

    @app.get("/v1/credits/thanks", response_class=PlainTextResponse)
    async def thanks() -> str:
        return "Payment submitted. Credits appear once Stripe confirms it (usually seconds)."

    # -- credits: x402 ----------------------------------------------------------------------------
    if settings.x402_pay_to:
        from x402.extensions.bazaar import OutputConfig, declare_discovery_extension
        from x402.http import HTTPFacilitatorClient
        from x402.http.middleware.fastapi import payment_middleware
        from x402.http.types import HTTPResponseBody, PaymentOption, RouteConfig
        from x402.http.utils import decode_payment_signature_header
        from x402.mechanisms.evm.exact import register_exact_evm_server
        from x402.server import x402ResourceServer

        if facilitator is None:
            if settings.x402_network == MAINNET:
                from cdp.x402 import create_facilitator_config

                facilitator = HTTPFacilitatorClient(
                    create_facilitator_config(
                        api_key_id=os.environ["CDP_API_KEY_ID"],
                        api_key_secret=os.environ["CDP_API_KEY_SECRET"],
                    )
                )
            else:
                facilitator = HTTPFacilitatorClient()
        server = x402ResourceServer(facilitator)
        register_exact_evm_server(server, networks=settings.x402_network)
        pack_cents = int(Decimal(settings.x402_pack_price_usd) * 100)

        # Credit purchases between their pending record and the end of their settle call. One
        # process (see the deployment constraint), so this set is the whole truth; after a
        # restart nothing is in flight and every pending purchase counts as unresolved.
        in_flight: set[str] = set()

        async def after_settle(context: Any) -> None:
            ref = _payment_ref(context.payment_payload)
            if ref is None:
                return
            in_flight.discard(ref)
            if getattr(context.result, "success", False):
                ledger.settle_pending("x402", ref)
            else:
                ledger.fail_pending("x402", ref)

        async def settle_failed(context: Any) -> None:
            # A failed settle call is not proof the transfer didn't happen (timeouts).
            # Reconciliation decides from the chain; nothing is granted here.
            ref = _payment_ref(context.payment_payload)
            if ref is not None:
                in_flight.discard(ref)  # now unresolved: blocks a second purchase on the key
            log.warning("x402 settlement failed; left pending for reconciliation")

        server.on_after_settle(after_settle)
        server.on_settle_failure(settle_failed)
        routes = {
            f"POST {settings.mount_prefix}/v1/credits/x402": RouteConfig(
                accepts=PaymentOption(
                    scheme="exact",
                    pay_to=settings.x402_pay_to,
                    price=f"${settings.x402_pack_price_usd}",
                    network=settings.x402_network,
                ),
                resource=settings.public_base_url + "/v1/credits/x402",
                description=(
                    f"{settings.x402_pack_runs:,} governed runs of Inferrail Hosted: per-run "
                    "dollar budgets for AI agents, reserved before every provider call. Send "
                    "your workspace key as a Bearer token."
                ),
                mime_type="application/json",
                service_name="Inferrail Hosted credits",
                tags=["agent-budgets", "llm-gateway", "spend-control"],
                # Discovery metadata for facilitators that catalog x402 resources (Bazaar).
                # The request body is empty; the workspace key travels in Authorization.
                extensions=declare_discovery_extension(
                    input={},
                    input_schema={"type": "object", "properties": {}},
                    body_type="json",
                    output=OutputConfig(
                        example={
                            "workspace_id": "ws_0123456789abcdef0123",
                            "governed_runs": settings.x402_pack_runs,
                            "payment_ref": "0xpayer:0xnonce",
                            "status": "settled",
                            "next": f"Credits are in GET {settings.public_base_url}/v1/workspace.",
                        },
                        schema={
                            "type": "object",
                            "properties": {
                                "workspace_id": {"type": "string"},
                                "governed_runs": {"type": "integer"},
                                "payment_ref": {"type": "string"},
                                "status": {"type": "string", "enum": ["settled"]},
                                "next": {"type": "string"},
                            },
                            "required": ["workspace_id", "governed_runs", "status"],
                        },
                    ),
                ),
            )
        }
        def _bundle_unpaid_body() -> dict[str, Any]:
            """What the bundle is, for an agent reading the unpaid 402 (nothing charged)."""
            _paid, _bonus, n, said = bundle_terms(settings)
            base = settings.public_base_url
            origin = base.removesuffix(settings.mount_prefix)
            body: dict[str, Any] = {
                "error": "payment_required",
                "charged": False,
                "product": f"Prepaid credits: {said} for "
                f"${settings.x402_bundle_price_usd} in one USDC payment on Base "
                f"({n // 2:,} Web Read pages at 2 credits each, no expiry; "
                + (
                    f"the {_paid:,} paid credits are $0.001 each and the {_bonus:,} bonus "
                    "credits are free, granted with the purchase)."
                    if _bonus
                    else "$0.001 a credit)."
                ),
                "pay": "Pay the offer in this response's PAYMENT-REQUIRED header with any x402 "
                "client, then repeat this request with the PAYMENT-SIGNATURE header.",
                "then": f"POST {origin}/read/credits/v1/page with 'Authorization: Bearer "
                "<api_key>': 2 credits per delivered page, nothing for a page that isn't "
                "delivered. GET " + base + "/v1/workspace shows what is left.",
                "only_if": "your operator's spending policy allows prepaid purchases, or (unless "
                "that policy forbids them) the "
                "pages you still have to read in this task would cost more than "
                f"${settings.x402_bundle_price_usd} at $0.002 each (over "
                f"{int(Decimal(str(settings.x402_bundle_price_usd)) / Decimal('0.002')):,}) and "
                f"${settings.x402_bundle_price_usd} fits your budget: then prepaying never spends "
                "more than paying per page. Credits don't expire; unused credits aren't refunded. "
                f"Otherwise pay per page at POST {origin}/read/v1/page ($0.002 a page): nothing "
                "changes.",
                "if_it_fails": "A purchase refused or failed before it settled charged "
                "nothing. If you can't tell whether it settled, don't pay again: GET "
                f"{base}/v1/workspace/ledger with your key shows it.",
            }
            if settings.x402_bundle_keyless:
                body["key"] = (
                    "No key needed from a wallet that signs for itself: the paid answer "
                    "carries `api_key`, shown once. Lost it, or a new session? Sign in with the "
                    f"same wallet at POST {base}/v1/wallet/key for a new key to the same "
                    "credits. A smart-contract wallet sends a workspace key (POST "
                    f"{base}/v1/workspaces) as 'Authorization: Bearer <key>'."
                )
                body["if_it_fails"] = (
                    "A purchase refused or failed before it settled charged nothing. If you "
                    "can't tell whether it settled, don't pay again: sign in with the same "
                    f"wallet at POST {base}/v1/wallet/key for a key to its credits."
                )
            return body

        bundle_cents = 0
        if settings.x402_bundle_price_usd:
            bundle_cents = int(Decimal(settings.x402_bundle_price_usd) * 100)
            routes[f"POST {settings.mount_prefix}/v1/credits/x402/bundle"] = RouteConfig(
                accepts=PaymentOption(
                    scheme="exact",
                    pay_to=settings.x402_pay_to,
                    price=f"${settings.x402_bundle_price_usd}",
                    network=settings.x402_network,
                ),
                resource=settings.public_base_url + "/v1/credits/x402/bundle",
                description=_bundle_description(
                    f"Prepaid bundle: {bundle_terms(settings)[3]} "
                    f"(${settings.x402_bundle_price_usd}), {bundle_terms(settings)[2] // 2:,} "
                    "Web Read pages at 2 credits each, or any credits route at its own price. "
                    "Single reads stay $0.002 per page. "
                    + (
                        "No key needed (a wallet that signs for itself; smart-contract wallets "
                        "send a key): pay from your wallet and the answer includes an API key "
                        "for these credits (lost it? sign in with the same wallet at POST "
                        f"{settings.mount_prefix}/v1/wallet/key). Or send a workspace key as "
                        "a Bearer token to add the credits to it."
                        if settings.x402_bundle_keyless
                        else "Send your workspace key as a Bearer token."
                    )
                ),
                mime_type="application/json",
                # The unpaid 402's JSON body, for an agent reading it with a plain HTTP tool
                # (x402 clients act on the PAYMENT-REQUIRED header, which is unchanged).
                unpaid_response_body=lambda _ctx: HTTPResponseBody(
                    content_type="application/json", body=_bundle_unpaid_body()
                ),
                service_name="Inferrail credit bundle",
                tags=["prepaid-credits", "web-read", "bundle"],
                extensions=declare_discovery_extension(
                    input={},
                    input_schema={"type": "object", "properties": {}},
                    body_type="json",
                    output=OutputConfig(
                        example={
                            "workspace_id": "ws_0123456789abcdef0123",
                            "credits": bundle_terms(settings)[2],
                            "payment_ref": "0xpayer:0xnonce",
                            "status": "settled",
                            "next": f"Credits are in GET {settings.public_base_url}/v1/workspace.",
                        },
                        schema={
                            "type": "object",
                            "properties": {
                                "workspace_id": {"type": "string"},
                                "credits": {"type": "integer"},
                                "payment_ref": {"type": "string"},
                                "status": {"type": "string", "enum": ["settled"]},
                                "next": {"type": "string"},
                            },
                            "required": ["workspace_id", "credits", "status"],
                        },
                    ),
                ),
            )
        x402_gate = payment_middleware(routes, server)

        def _client_family(user_agent: str | None) -> str:
            """The caller's coarse client family, from the User-Agent only (never stored raw; no
            IP), with Web Read's table (web_read/service.py _CLIENTS; a test keeps them equal):
            so a bundle price check is told apart as a crawler, a validator, our own probe or an
            agent client that can pay."""
            ua = (user_agent or "").lower()
            if not ua:
                return "none"
            return next((cls for needle, cls in BUNDLE_CLIENTS if needle in ua), "other")

        @app.middleware("http")
        async def _x402(request: Request, call_next: Any) -> Any:
            response = await x402_gate(request, call_next)
            path = request.url.path
            bundle = path.endswith("/v1/credits/x402/bundle")
            if (
                response.status_code == 402
                and (path.endswith("/v1/credits/x402") or bundle)
                and not request.headers.get("payment-signature")
            ):
                # Purchase intent: a payment challenge was served. Counted per workspace when
                # the caller sent a valid key (the challenge itself needs none).
                header = request.headers.get("authorization", "")
                token = header[7:].strip() if header.lower().startswith("bearer ") else ""
                ledger.count_event(
                    (ledger.authenticate(token) if token else None) or "",
                    "x402_bundle_challenge" if bundle else "x402_challenge",
                )
                if bundle:  # payload-free: a family label, no workspace, never the raw header
                    try:  # telemetry only: it never changes the 402 the caller gets
                        family = _client_family(request.headers.get("user-agent"))
                        ledger.count_event("", "x402_bundle_client:" + family)
                    except Exception:  # noqa: BLE001
                        log.warning("bundle client family not counted", exc_info=True)
            return response

        def _signed_payload(request: Request) -> Any:
            header = request.headers.get("payment-signature")
            return decode_payment_signature_header(header) if header else None

        def _record_purchase(
            payload: Any, workspace_id: str, runs: int, cents: int, bonus: int = 0
        ) -> str:
            """Record the signed payment as pending before settlement (see the module doc):
            the settle hook or chain reconciliation turns it into credits exactly once. While the
            key already holds a purchase whose settlement isn't known and is no longer in flight
            (a failed settle that may still land on chain), or one still in flight from the same
            payer (a retry signed during a slow settlement), a new one is refused before
            settlement, so neither can become a second charge. Different payers' purchases
            in flight don't block each other."""
            ref = _payment_ref(payload) if payload else None
            auth = _authorization(payload)
            if ref is None or not auth.get("validBefore"):
                raise HTTPException(400, "missing x402 payment")
            _within_daily_sales_cap(cents)
            if not ledger.claim_payment(ref, "settle", int(auth["validBefore"])):
                raise HTTPException(
                    409,
                    "payment_already_used: this signed payment already showed whose credits to "
                    "use for a page, and is never submitted. Nothing was charged; sign a new one.",
                )
            if not ledger.record_pending(
                "x402",
                ref,
                workspace_id,
                runs,
                cents,
                authorizer=str(auth["from"]),
                nonce=str(auth["nonce"]),
                valid_before=int(auth["validBefore"]),
                in_flight=in_flight,
                bonus=bonus,
            ):
                ledger.count_event(workspace_id, "x402_purchase_pending_refused")
                raise HTTPException(
                    409,
                    "purchase_pending: this key has a credit purchase whose settlement is not "
                    "known yet. Nothing was charged for this request. See GET "
                    f"{settings.public_base_url}/v1/workspace/ledger: credits arrive within "
                    "minutes if it settled; buy again only once it shows failed.",
                )
            in_flight.add(ref)
            return ref

        @app.post("/v1/credits/x402")
        async def buy_credits_x402(
            request: Request, workspace_id: str = require_workspace
        ) -> dict[str, Any]:
            ref = _record_purchase(
                _signed_payload(request), workspace_id, settings.x402_pack_runs, pack_cents
            )
            # The payment middleware delivers this body only after the payment settled (a
            # failed settlement replaces it with a 402), and the settle hook has granted the
            # credits by then.
            return {
                "workspace_id": workspace_id,
                "governed_runs": settings.x402_pack_runs,
                "payment_ref": ref,
                "status": "settled",
                "next": f"Credits are in GET {settings.public_base_url}/v1/workspace. If they "
                "are not there yet, they "
                "arrive within a minute from on-chain reconciliation; do not pay again.",
            }

        if settings.x402_bundle_price_usd:

            def _presents_key(request: Request) -> bool:
                header = request.headers.get("authorization", "").strip()
                return bool(header or request.headers.get("x-api-key", "").strip())

            def _keyless_workspace(payload: Any, cents: int) -> tuple[str, str | None, str]:
                """The paying wallet's own workspace. The payer is the `from` of the EIP-3009
                authorization, whose signature the facilitator verified before this handler
                runs; settlement then proves the funds moved from it."""
                payer = str(_authorization(payload).get("from") or "")
                if not payer:
                    raise HTTPException(400, "missing x402 payment")
                if not _payer_signs_for_itself(payload):
                    # Refused before settlement (an error response is never settled): a wallet
                    # that can't sign in could never recover a lost key for what it paid.
                    log.info("keyless purchase refused: payer can't sign in for recovery")
                    raise HTTPException(
                        409,
                        "keyless_needs_a_wallet_that_signs_for_itself: this wallet (a "
                        "smart-contract wallet) couldn't sign in later to recover a lost key, "
                        "so it can't buy without one. Nothing was charged. Buy with a key "
                        f"instead: POST {settings.public_base_url}/v1/workspaces, then pay this "
                        "route with 'Authorization: Bearer <key>'.",
                    )
                _within_daily_sales_cap(cents)  # refuse before creating anything
                if ledger.wallet_workspace(payer) is None:
                    if not settings.creation_enabled:
                        raise HTTPException(503, "workspace creation is paused")
                    if ledger.count_workspaces() >= settings.max_workspaces:
                        raise HTTPException(503, "workspace capacity reached")
                workspace_id, api_key = ledger.wallet_workspace_for_purchase(payer)
                return workspace_id, api_key, payer

            def _wallet_sales() -> WalletSales:
                """This ledger's keyless sales, for a route that offers bundles itself."""
                paid, bonus, _total, _said = bundle_terms(settings)
                tiers = [BundleTier(str(settings.x402_bundle_price_usd), paid, bonus)]
                small = settings.x402_small_bundle_price_usd
                for price in ((small,) if small else ()) + settings.x402_starter_bundles_usd:
                    tiers.append(BundleTier(price, int(Decimal(price) * 1000), 0))

                def begin(payload: Any, tier: BundleTier) -> tuple[str, str | None, str]:
                    workspace_id, api_key, _ = _keyless_workspace(payload, tier.cents)
                    ref = _record_purchase(
                        payload, workspace_id, tier.credits, tier.cents, tier.bonus
                    )
                    ledger.count_event(workspace_id, "x402_bundle_keyless_recorded")
                    return workspace_id, api_key, ref

                def is_open() -> bool:
                    try:
                        _within_daily_sales_cap(max(t.cents for t in tiers))
                    except HTTPException:
                        return False
                    return settings.creation_enabled and (
                        ledger.count_workspaces() < settings.max_workspaces
                    )

                balances = httpx.Client(timeout=1.0)  # kept open: a lookup is one round trip

                return WalletSales(
                    pay_to=str(settings.x402_pay_to), network=settings.x402_network,
                    tiers=tuple(tiers), begin=begin, is_open=is_open,
                    after_settle=after_settle, settle_failed=settle_failed,
                    balance=lambda address: chain_check.usdc_balance(
                        settings.rpc_url, settings.x402_network, address, balances
                    ) if settings.rpc_url else None,
                )  # fmt: skip

            @app.post("/v1/credits/x402/bundle")
            async def buy_credit_bundle_x402(request: Request) -> dict[str, Any]:
                api_key: str | None = None
                payer: str | None = None
                if settings.x402_bundle_keyless and not _presents_key(request):
                    workspace_id, api_key, payer = _keyless_workspace(
                        _signed_payload(request), bundle_cents
                    )
                else:
                    workspace_id = _workspace(request)  # a key sent must be valid (401)
                paid, bonus, credits, _said = bundle_terms(settings)
                ref = _record_purchase(
                    _signed_payload(request), workspace_id, paid, bundle_cents, bonus
                )
                kind = "x402_bundle_keyless_recorded" if payer else "x402_bundle_recorded"
                ledger.count_event(workspace_id, kind)
                key_fields: dict[str, Any] = {}
                if payer:
                    recover = f"POST {settings.public_base_url}/v1/wallet/key"
                    key_fields = (
                        {"api_key": api_key,
                         "api_key_notice": "Shown once; Inferrail stores only its hash. Lost "
                                           f"it? Sign in with the paying wallet at {recover}.",
                         "wallet": payer.lower()}
                        if api_key
                        else {"wallet": payer.lower(),
                              "api_key_notice": "Credits added to this wallet's workspace. Use "
                                                "its key, or get a new one by signing in with "
                                                f"this wallet at {recover} (the old key then "
                                                "stops working)."}
                    )  # fmt: skip
                return {
                    **key_fields,
                    "workspace_id": workspace_id,
                    "credits": credits,
                    **({"paid_credits": paid, "bonus_credits": bonus} if bonus else {}),
                    "price_usd": settings.x402_bundle_price_usd,
                    "payment_ref": ref,
                    "status": "settled",
                    "uses": f"{credits:,} credits: {credits // 2:,} Web Read pages at 2 credits "
                    "each, or any credits route at its own published price. Charged only "
                    "on delivery; a failed read costs nothing.",
                    "next": f"Credits are in GET {settings.public_base_url}/v1/workspace. If "
                    "they are not there yet, they arrive within a minute from on-chain "
                    "reconciliation; do not pay again.",
                }

            if settings.x402_bundle_keyless:
                app.state.wallet_sales = _wallet_sales()

    # Whether POST /v1/wallet/key is served: catalogs list it exactly when it is (cohost).
    app.state.wallet_key_recovery = not settings.wallet_key_recovery_off and (
        settings.x402_bundle_keyless or ledger.count_wallet_workspaces() > 0
    )
    if app.state.wallet_key_recovery:
        # Recovery serves buyers who already paid: it stays while any wallet-bound workspace
        # exists, whether or not keyless sales, the bundle or x402 itself are still on sale.
        from x402.extensions.sign_in_with_x import (
            parse_siwx_header,
            validate_siwx_message,
            verify_siwx_signature,
        )
        from x402.extensions.sign_in_with_x.schema import build_siwx_schema
        from x402.http.utils import safe_base64_encode

        key_url = settings.public_base_url + "/v1/wallet/key"
        parts = urlsplit(settings.public_base_url)
        origin = f"{parts.scheme}://{parts.netloc}"

        def _sign_in_challenge() -> JSONResponse:
            """A 402 that offers no payment, only Sign-In-With-X: x402 clients that sign
            in automatically (AgentCash) answer it with no charge possible."""
            now = time.time()
            stamp = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))  # noqa: E731
            required = {
                "x402Version": 2,
                "error": "Sign in with the wallet that bought the credits",
                "resource": {
                    "url": key_url,
                    "description": "A new API key for the credits your wallet bought "
                    "without a key. No payment: sign in with the same wallet. Any "
                    "earlier key for those credits stops working.",
                    "mimeType": "application/json",
                },
                "accepts": [],
                "extensions": {
                    "sign-in-with-x": {
                        "info": {
                            "domain": parts.netloc,
                            "uri": key_url,
                            "version": "1",
                            "nonce": secrets.token_hex(16),
                            "issuedAt": stamp(now),
                            "expirationTime": stamp(now + 300),
                            "statement": "Get a new Inferrail API key for the credits "
                            "this wallet bought.",
                            "resources": [key_url],
                        },
                        "supportedChains": [
                            {"chainId": settings.x402_network, "type": "eip191"}
                        ],
                        "schema": build_siwx_schema(),
                    }
                },
            }
            header = safe_base64_encode(json.dumps(required, separators=(",", ":")))
            return JSONResponse(
                {"error": "sign_in_required", "charged": False,
                 "detail": "Answer this response's PAYMENT-REQUIRED sign-in-with-x "
                           "challenge with the wallet that bought the credits (AgentCash "
                           "does it automatically). Nothing is ever charged here."},
                status_code=402,
                headers={"PAYMENT-REQUIRED": header, "Cache-Control": "no-store"},
            )  # fmt: skip

        def _refused(status: int, error: str, detail: str) -> JSONResponse:
            log.info("wallet key refused: %s", error)  # no workspace to count it on
            return JSONResponse(
                {"error": error, "charged": False, "detail": detail}, status_code=status
            )

        @app.post("/v1/wallet/key")
        async def wallet_key(request: Request) -> Any:
            header = request.headers.get("sign-in-with-x", "").strip()
            if not header:
                return _sign_in_challenge()
            try:
                signed = parse_siwx_header(header)
            except Exception:  # noqa: BLE001 -- any malformed header is just refused
                return _refused(400, "invalid_sign_in", "unreadable SIGN-IN-WITH-X")
            valid = await validate_siwx_message(signed, origin)
            if not valid.is_valid:
                return _refused(401, "invalid_sign_in", str(valid.invalid_reason))
            if signed.uri != key_url or not signed.chain_id.startswith("eip155:"):
                return _refused(401, "invalid_sign_in", "wrong resource or chain")
            verified = await verify_siwx_signature(signed)
            if not verified.is_valid or not verified.payer:
                return _refused(401, "invalid_sign_in", str(verified.invalid_reason))
            if not ledger.use_nonce(signed.nonce):
                return _refused(401, "sign_in_replayed", "this sign-in was already used")
            workspace_id = ledger.wallet_workspace(verified.payer)
            if workspace_id is None:
                return _refused(
                    404, "no_wallet_credits", "this wallet bought no credits without a key"
                )
            api_key = ledger.rotate_key(workspace_id)
            ledger.count_event(workspace_id, "wallet_key_recovered")
            return {
                "workspace_id": workspace_id,
                "wallet": verified.payer.lower(),
                "api_key": api_key,
                "api_key_notice": "Shown once; any earlier key for this workspace no "
                "longer works.",
                "credits_remaining": ledger.usage(workspace_id).credits_remaining,
            }

    return app


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        create_app(Settings.from_env()),
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8424")),
        proxy_headers=True,
        workers=1,  # one process: see the deployment constraint above
    )
