"""Card purchases of governed-run credits through Stripe Checkout.

Disabled unless `STRIPE_SECRET_KEY` and `STRIPE_WEBHOOK_SECRET` are both set. Credits are granted
only from a signature-verified `checkout.session.completed` event whose `payment_status` is
`paid`, at most once per Checkout session id. Returning to the success URL grants nothing.

Signature verification follows Stripe's published scheme: header `Stripe-Signature:
t=<ts>,v1=<hex>`, HMAC-SHA256 of `f"{t}.{raw_body}"` with the endpoint secret, and a timestamp
tolerance against replay. No Stripe SDK dependency.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from typing import Any

import httpx

API = "https://api.stripe.com/v1/checkout/sessions"
TOLERANCE_SECONDS = 300


class SignatureError(ValueError):
    pass


@dataclass(frozen=True)
class StripeConfig:
    secret_key: str
    webhook_secret: str
    pack_price_cents: int
    pack_runs: int
    success_url: str
    cancel_url: str
    # Promotional credits each pack adds (BG_STRIPE_PACK_BONUS_CREDITS; 0 = none, the default).
    pack_bonus: int = 0

    @property
    def livemode(self) -> bool:
        """True for a live key, False for a test (Sandbox) key. Events must match: a Sandbox
        event never grants credits on a live deployment, and the reverse."""
        return key_livemode(self.secret_key)


def key_livemode(secret_key: str) -> bool:
    """Live or test from the key's own prefix (secret or restricted key)."""
    if secret_key.startswith(("sk_live_", "rk_live_")):
        return True
    if secret_key.startswith(("sk_test_", "rk_test_")):
        return False
    raise ValueError("STRIPE_SECRET_KEY must be a Stripe secret or restricted key")


def event_matches_mode(event: dict[str, Any], cfg: StripeConfig) -> bool:
    """A verified event counts only if it comes from the same mode (live/test) as our key."""
    return event.get("livemode") is cfg.livemode


def verify_event(
    raw_body: bytes, signature_header: str, secret: str, now: float | None = None
) -> dict[str, Any]:
    parts: dict[str, list[str]] = {}
    for item in signature_header.split(","):
        key, _, value = item.strip().partition("=")
        parts.setdefault(key, []).append(value)
    try:
        timestamp = int(parts["t"][0])
    except (KeyError, ValueError) as ex:
        raise SignatureError("missing timestamp") from ex
    now = time.time() if now is None else now
    if abs(now - timestamp) > TOLERANCE_SECONDS:
        raise SignatureError("timestamp outside tolerance")
    expected = hmac.new(
        secret.encode(), f"{timestamp}.".encode() + raw_body, hashlib.sha256
    ).hexdigest()
    if not any(hmac.compare_digest(expected, sig) for sig in parts.get("v1", [])):
        raise SignatureError("no matching v1 signature")
    return json.loads(raw_body)


def paid_session(event: dict[str, Any]) -> tuple[str, str, int, int, str | None] | None:
    """(session_id, workspace_id, packs, amount_total_cents, payment_intent) for a paid Checkout
    session, else None. `packs` comes from our own metadata, never from a client-supplied
    amount."""
    if event.get("type") != "checkout.session.completed":
        return None
    session = (event.get("data") or {}).get("object") or {}
    if session.get("payment_status") != "paid" or session.get("mode") != "payment":
        return None
    meta = session.get("metadata") or {}
    workspace_id, packs = meta.get("workspace_id"), meta.get("packs")
    if not workspace_id or not str(packs).isdigit():
        return None
    return (
        session["id"],
        workspace_id,
        int(packs),
        int(session.get("amount_total") or 0),
        session.get("payment_intent"),
    )


def session_bonus(event: dict[str, Any], cfg: StripeConfig, packs: int) -> int:
    """Bonus credits promised when this Checkout session was created (our own metadata), so a
    setting changed while the buyer pays neither removes nor adds any. Never more than the paid
    credits; anything unreadable is no bonus."""
    meta = ((event.get("data") or {}).get("object") or {}).get("metadata") or {}
    raw = str(meta.get("bonus_credits", "0"))
    return min(int(raw), packs * cfg.pack_runs) if raw.isascii() and raw.isdigit() else 0


# Stripe's dispute statuses. An inquiry (warning_*) moves no money, so it holds no credits.
_DISPUTE_OPEN = frozenset({"needs_response", "under_review"})
_DISPUTE_CLEAR = frozenset(
    {"won", "prevented", "warning_needs_response", "warning_under_review", "warning_closed"}
)


def disputed_charge(event: dict[str, Any]) -> tuple[str, str, int, str, int] | None:
    """(dispute_id, payment_intent, disputed_cents, state, event_time) for a `charge.dispute.*`
    event, else None. state is open, lost, won or clear."""
    if not str(event.get("type", "")).startswith("charge.dispute."):
        return None
    dispute = (event.get("data") or {}).get("object") or {}
    status, intent = dispute.get("status"), dispute.get("payment_intent")
    if not dispute.get("id") or not intent:
        return None
    if status in ("lost", "won"):
        state = str(status)
    elif status in _DISPUTE_OPEN:
        state = "open"
    elif status in _DISPUTE_CLEAR:
        state = "clear"
    else:
        return None
    return (str(dispute["id"]), str(intent), int(dispute.get("amount") or 0), state,
            int(event.get("created") or 0))  # fmt: skip


def refunded_charge(event: dict[str, Any]) -> tuple[str, int] | None:
    """(payment_intent, cumulative amount_refunded_cents) for a `charge.refunded` event."""
    if event.get("type") != "charge.refunded":
        return None
    charge = (event.get("data") or {}).get("object") or {}
    intent = charge.get("payment_intent")
    if not intent:
        return None
    return str(intent), int(charge.get("amount_refunded") or 0)


async def create_session(
    cfg: StripeConfig, workspace_id: str, packs: int, client: httpx.AsyncClient
) -> str:
    """Create a one-time Checkout session and return its hosted payment URL."""
    form = {
        "mode": "payment",
        "success_url": cfg.success_url,
        "cancel_url": cfg.cancel_url,
        "client_reference_id": workspace_id,
        "metadata[workspace_id]": workspace_id,
        "metadata[packs]": str(packs),
        "line_items[0][quantity]": str(packs),
        "line_items[0][price_data][currency]": "usd",
        "line_items[0][price_data][unit_amount]": str(cfg.pack_price_cents),
        "line_items[0][price_data][product_data][name]": (
            f"Inferrail credits: {cfg.pack_runs:,} ($0.001 each: one Hosted run, or half a Web "
            "Read page)"
            + (f" + {cfg.pack_bonus:,} bonus credits" if cfg.pack_bonus else "")
        ),
    }
    if cfg.pack_bonus:
        form["metadata[bonus_credits]"] = str(packs * cfg.pack_bonus)
    r = await client.post(API, data=form, auth=(cfg.secret_key, ""), timeout=30)
    r.raise_for_status()
    return r.json()["url"]
