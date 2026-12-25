"""God Mode: the operator's private view of commercial activity, served by the existing process.

Read-only over the payment ledger (`web_read.sqlite3`, opened `mode=ro`) and over the commerce
event file written by the payment code (commerce_events.py). It shows each purchase's lifecycle,
reconciles the ledger, the event history and (optionally) the chain, and produces a sanitized
evidence export. It never sells, settles, refunds or edits a ledger row.

**Off unless configured.** Nothing is mounted without `GODMODE_PASSKEYS=1` or
`GODMODE_LOGIN_SECRET` (at least 32 characters). Access is by passkey (godmode_passkeys.py), on the
https origin in `GODMODE_ORIGIN` (default: the host's `RENDER_EXTERNAL_URL`). A sign-in gets a
random session token in a `HttpOnly; Secure; SameSite=Strict; Path=/ops` cookie; the server keeps
only its hash, and ends the session after 8 hours, after 1 idle hour, on sign-out, or when its
passkey is removed. Changing passkeys needs a passkey sign-in from the last 5 minutes.

The login secret is the previous way in, kept only for the move to passkeys. It opens 1-hour
sessions that can read but not manage passkeys. The operator can turn it off once two different
passkeys have signed in (so a way back in is proven), and 7 days after that it turns itself off.
That is recorded in both data files, so losing either one doesn't bring the secret back, and a
trigger in the event file makes older builds refuse it too (a rollback can restore an old build and
its old variables, but not the disk). A restored disk copy is covered only by deleting the
variable, so every page says so until it is gone. `GODMODE_PASSKEYS=1` retires the secret at once.

Failed logins are throttled per source, and every login and export is written to an access log
(sources are keyed hashes, never IP addresses). Every response is `no-store` and `noindex` with a
strict content security policy; nothing here is listed in OpenAPI, llms.txt or the API catalog.

Optional, each off unless set:
- `GODMODE_ARCHIVE_TOKEN`: a separate read-only bearer token for `GET /ops/api/archive`, so an
  off-host job can pull the event history (and pin its hash-chain head). It grants nothing else.
- `GODMODE_CHAIN_CHECK=1`: confirm settled purchases on chain through public RPC (a few calls,
  at most every 10 minutes, only for purchases not yet confirmed).
- `GODMODE_PAYER_CLASSES`: `0xwallet=independent,0xother=affiliated`: the operator's own buyer
  classification. Anything unlisted is shown as unconfirmed; a new wallet is never assumed to be
  an independent customer.
- `GODMODE_TX_HINTS`: `payer:nonce=0xtxhash,...`: transaction hashes for x402 sales recorded
  before this recorder existed. A hint is shown as unverified until the chain check confirms it.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import hashlib
import hmac
import html
import importlib.util
import json
import logging
import os
import secrets
import shutil
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route


def _sibling(name: str) -> Any:
    """Load a module from this directory (the service runs from files, not as a package)."""
    full = f"web_read_{name}"
    if full not in sys.modules:
        spec = importlib.util.spec_from_file_location(full, Path(__file__).with_name(f"{name}.py"))
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[full] = module
        spec.loader.exec_module(module)
    return sys.modules[full]


pk = _sibling("godmode_passkeys")
log = logging.getLogger("inferrail.godmode")

COOKIE, CSRF_COOKIE = "__Secure-gm_session", "gm_csrf"
CEREMONY_COOKIE = "__Secure-gm_ceremony"
MAX_JSON = 64 * 1024


def request_key_of(request_id: str) -> str:
    """Same hash as commerce_events.request_key (the recorder never keeps the raw id)."""
    return hashlib.sha256(f"request|{request_id}".encode()).hexdigest()[:24]


PREFIX = "/ops"
MIN_SECRET = 32
FRESH_S = 300  # how recent a passkey sign-in must be to change passkeys or the old secret
LEGACY_GRACE_S = 7 * 86400  # the old secret's life once two passkeys have signed in
# Builds from before passkeys record a successful sign-in with the secret before opening a session.
# Once the secret is retired this stops that write, and so the sign-in, in any of them.
RETIRE_SECRET = """CREATE TRIGGER IF NOT EXISTS secret_retired BEFORE INSERT ON access_log
WHEN NEW.kind='login' AND NEW.ok=1 BEGIN SELECT RAISE(ABORT, 'access secret retired'); END"""
# Failed sign-ins per source before further failures are slowed and answered 429. There is no
# lockout: the correct secret is always accepted, so nobody can deny the operator access by
# failing on purpose. Guessing is not a threat model here: the secret is 32+ random bytes.
FAILS_PER_SOURCE, SOURCE_WINDOW_S = 5, 900
THROTTLE_DELAY_S = 1.0
# Storage health: warn below either threshold, critical below the hard floor.
DISK_WARN_BYTES, DISK_WARN_RATIO, DISK_CRITICAL_BYTES = 100 * 2**20, 0.10, 25 * 2**20
CHAIN_INTERVAL_S, CHAIN_BATCH = 600, 5
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
AUTHORIZATION_USED = "0x98de503528ee59b575ef0c0a2576a82497bfc029a5685b209e9ec333479b10a5"
CLASSES = ("independent", "affiliated", "test", "unconfirmed")
EXPLORERS = {
    "eip155:8453": "https://basescan.org/tx/",
    "eip155:84532": "https://sepolia.basescan.org/tx/",
    "tempo:4217": "https://explore.tempo.xyz/tx/",
}
RPCS = {
    "eip155:8453": "https://base-rpc.publicnode.com",
    "eip155:84532": "https://sepolia.base.org",
    "tempo:4217": "https://rpc.tempo.xyz",
}
STATUS_LABELS = {
    "settled": "Settled",
    "delivered_unsettled": "Delivered, settlement pending",
    "settlement_failed": "Settlement failed",
    "settlement_unknown": "Settlement unknown",
    "delivery_failed": "Delivery failed (not charged)",
    "rejected": "Payment rejected",
    "duplicate": "Duplicate payment",
    "in_progress": "In progress",
}
SECURITY_HEADERS = {
    "cache-control": "no-store",
    "x-robots-tag": "noindex, nofollow, noarchive",
    "content-security-policy": "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'self'; object-src 'none'",
    "x-frame-options": "DENY",
    # same-origin, not no-referrer: with no-referrer browsers send `Origin: null` on our own
    # form posts, which the origin check (rightly) refuses. Nothing is sent to other sites.
    "referrer-policy": "same-origin",
    "x-content-type-options": "nosniff",
    "permissions-policy": "camera=(), microphone=(), geolocation=()",
}


def _pairs(raw: str) -> dict[str, str]:
    out = {}
    for item in filter(None, (p.strip() for p in raw.split(","))):
        key, sep, value = item.rpartition("=")
        if not sep or not key.strip() or not value.strip():
            raise RuntimeError(f"malformed God Mode setting entry: {item[:20]}...")
        out[key.strip().lower()] = value.strip().lower()
    return out


@dataclass(frozen=True)
class GodModeSettings:
    login_secret: str | None = None
    origin: str | None = None  # the exact browser origin passkeys are bound to
    secret_set: bool = False  # the variable still exists on the host, honoured or not
    archive_token: str | None = None
    chain_check: bool = False
    payer_classes: dict[str, str] = field(default_factory=dict)
    tx_hints: dict[str, str] = field(default_factory=dict)
    rpcs: dict[str, str] = field(default_factory=lambda: dict(RPCS))
    session_s: int = 8 * 3600
    idle_s: int = 3600
    legacy_session_s: int = 3600

    @classmethod
    def from_env(cls, env: dict[str, str]) -> GodModeSettings | None:
        passkeys_only = env.get("GODMODE_PASSKEYS") == "1"
        secret = None if passkeys_only else env.get("GODMODE_LOGIN_SECRET") or None
        if not secret and not passkeys_only:
            return None
        origin = pk.origin_from_env(env)
        if passkeys_only and origin is None:
            raise RuntimeError("GODMODE_PASSKEYS=1 needs GODMODE_ORIGIN")
        if secret and len(secret) < MIN_SECRET:
            raise RuntimeError(f"GODMODE_LOGIN_SECRET must be at least {MIN_SECRET} characters")
        archive = env.get("GODMODE_ARCHIVE_TOKEN") or None
        if archive is not None and (len(archive) < MIN_SECRET or archive == secret):
            raise RuntimeError("GODMODE_ARCHIVE_TOKEN must be 32+ characters and differ")
        classes = _pairs(env.get("GODMODE_PAYER_CLASSES", ""))
        if bad := sorted(set(classes.values()) - set(CLASSES)):
            raise RuntimeError(f"GODMODE_PAYER_CLASSES: unknown class {bad[0]}")
        rpcs = dict(RPCS)
        for network in RPCS:
            override = env.get(f"GODMODE_RPC_{network.replace(':', '_').upper()}")
            if override:
                rpcs[network] = override
        return cls(
            login_secret=secret,
            origin=origin,
            secret_set=bool(env.get("GODMODE_LOGIN_SECRET")),
            archive_token=archive,
            chain_check=env.get("GODMODE_CHAIN_CHECK") == "1",
            payer_classes=classes,
            tx_hints=_pairs(env.get("GODMODE_TX_HINTS", "")),
            rpcs=rpcs,
        )


def usd(atomic: int | None) -> str:
    return "—" if atomic is None else format(Decimal(atomic) / Decimal(1_000_000), "f")


def iso(ts: float | None) -> str:
    if ts is None:
        return "—"
    return dt.datetime.fromtimestamp(ts, dt.UTC).strftime("%Y-%m-%d %H:%M:%SZ")


def short(value: str | None, keep: int = 6) -> str:
    if not value:
        return "—"
    return value if len(value) <= 2 * keep + 2 else f"{value[: keep + 2]}…{value[-keep:]}"


# -- the data model -----------------------------------------------------------------------------


class Evidence:
    """Everything God Mode shows, computed from the ledger (read-only) and the event history."""

    def __init__(
        self, store: Any, ledger_path: Path, read_settings: Any, gm: GodModeSettings,
        hosted_ledger_path: Path | None = None,
    ):  # fmt: skip
        self.store, self.ledger_path, self.read, self.gm = store, ledger_path, read_settings, gm
        self.hosted_ledger_path = hosted_ledger_path
        self.price_atomic = int(Decimal(read_settings.price_usd) * 1_000_000)
        chain = getattr(read_settings.mpp, "chain_id", None)
        self.mpp_network = f"tempo:{chain}" if chain else "tempo:4217"
        self.last_chain_run = 0.0
        self.purchase_id = sys.modules[type(store).__module__].purchase_id
        self.prepare_error: str | None = None

    def ledger_rows(self, sql: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        if not self.ledger_path.is_file():
            return []
        db = sqlite3.connect(f"file:{self.ledger_path}?mode=ro", uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in db.execute(sql, args).fetchall()]
        finally:
            db.close()

    def hosted_rows(self, sql: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        """Inferrail Hosted's ledger (prepaid purchases), read-only; nothing when not given."""
        path = self.hosted_ledger_path
        if path is None or not path.is_file():
            return []
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in db.execute(sql, args).fetchall()]
        finally:
            db.close()

    def prepaid(self) -> dict[str, Any]:
        """The prepaid conversion funnel, from payload-free counts: Web Read's events (sign-in
        credits, the path a prepaid-aware client reports) and Hosted's ledger (bundle price
        checks, signed purchases, settlements, recoveries, prepaid read days per workspace).
        Request-level counts, except purchasers and workspaces, which are distinct."""
        ev = {
            f"{r['kind']}:{r['code']}": r["n"]
            for r in self.ledger_rows(
                "SELECT kind, code, COUNT(*) AS n FROM events "
                "WHERE kind IN ('prepaid', 'prepaid_client', 'credits') GROUP BY kind, code"
            )
        }
        kinds = {
            r["kind"]: r
            for r in self.hosted_rows(
                "SELECT kind, SUM(count) AS n, COUNT(DISTINCT workspace_id) AS workspaces "
                "FROM usage_events WHERE kind IN ('x402_bundle_challenge', 'x402_challenge', "
                "'x402_bundle_recorded', 'x402_bundle_keyless_recorded', 'x402_recorded', "
                "'x402_purchase_pending_refused', 'wallet_key_recovered') GROUP BY kind"
            )
        }
        days = self.hosted_rows(
            "SELECT COUNT(*) AS days FROM usage_events WHERE kind='prepaid_read' "
            "GROUP BY workspace_id"
        )
        settled = self.hosted_rows(
            "SELECT p.authorizer AS payer, p.workspace_id AS ws, p.amount_usd_cents AS cents, "
            "b.runs AS bonus FROM pending_purchases p LEFT JOIN purchase_bonuses b "
            "ON b.source = p.source AND b.ref = p.ref WHERE p.state='settled' AND p.source='x402'"
        )
        bundle_ws = {
            r["workspace_id"]
            for r in self.hosted_rows(
                "SELECT DISTINCT workspace_id FROM usage_events "
                "WHERE kind IN ('x402_bundle_recorded', 'x402_bundle_keyless_recorded')"
            )
        }
        bundles = [r for r in settled if r["ws"] in bundle_ws or r["bonus"]]
        payers = {str(r["payer"]).lower() for r in bundles}
        cls = Counter(self.gm.payer_classes.get(w, "unconfirmed") for w in payers)
        by_client = {
            r["kind"].split(":", 1)[1]: int(r["n"] or 0)
            for r in self.hosted_rows(
                "SELECT kind, SUM(count) AS n FROM usage_events "
                "WHERE kind LIKE 'x402_bundle_client:%' GROUP BY kind"
            )
        }
        n = lambda k: int(kinds.get(k, {}).get("n") or 0)  # noqa: E731
        client = {k.split(":", 1)[1]: v for k, v in ev.items() if k.startswith("prepaid_client:")}
        return {
            "hosted_ledger": "read" if self.hosted_ledger_path else "not configured",
            "bundle_price_checks": n("x402_bundle_challenge"),
            # Counted from the deploy that added it: earlier checks have no family.
            "bundle_price_checks_by_client": dict(sorted(by_client.items(), key=lambda kv: -kv[1])),
            "bundle_purchases_signed": n("x402_bundle_recorded")
            + n("x402_bundle_keyless_recorded"),
            "bundle_purchases_settled": len(bundles),
            "bundle_purchasers": len(payers),
            "bundle_purchasers_independent": cls["independent"],
            "bundle_purchasers_affiliated_or_test": cls["affiliated"] + cls["test"],
            "bundle_purchasers_unconfirmed": cls["unconfirmed"],
            "duplicate_purchases_refused": n("x402_purchase_pending_refused"),
            "credits_recovered_by_wallet": n("wallet_key_recovered"),
            "workspaces_with_a_prepaid_read": len(days),
            "workspaces_with_repeat_prepaid_use": sum(1 for r in days if r["days"] >= 2),
            "prepaid_reads_by_key": ev.get("credits:delivered", 0),
            "prepaid_reads_by_wallet_sign_in": ev.get("prepaid:siwx_credit_read", 0),
            "wallet_sign_ins": ev.get("prepaid:siwx_seen", 0),
            "wallet_sign_ins_without_credits": ev.get("prepaid:siwx_no_wallet_credits", 0)
            + ev.get("prepaid:siwx_too_few_credits", 0),
            "client_paths": dict(sorted(client.items(), key=lambda kv: -kv[1])),
            "client_paths_note": "what a prepaid-aware client (@inferrail/ai-sdk-tools 0.5+) "
            "reports on paid requests only: per_page:<why prepaid wasn't used>, or credits. "
            "Clients without it report nothing.",
        }

    # Historical sales: one idempotent import per settled ledger row with no live events.
    def backfill(self) -> int:
        purchase_id = self.purchase_id
        added = 0
        rows = self.ledger_rows(
            "SELECT payment_ref, payer, price_usd, created_at FROM reads WHERE settled=1"
        )
        for row in rows:
            ref = row["payment_ref"]
            pid = self.store.purchase_for(ref) or purchase_id("ledger", ref)
            mpp = ref.startswith("tempo:")
            tx = ref.removeprefix("tempo:") if mpp else self.gm.tx_hints.get(ref.lower())
            amount = int(Decimal(row["price_usd"]) * 1_000_000)
            reconstructed = ["rail", "network", "amount_atomic", "at (ledger delivery time)"]
            if tx:
                reconstructed.append("tx_hash" if mpp else "tx_hash (operator hint, unverified)")
            common = {
                "purchase_id": pid,
                "ledger_key": ref,
                "payer": (row["payer"] or "").lower() or None,
                "pay_to": self.read.pay_to.lower(),
                "rail": "mpp" if mpp else "x402",
                "network": self.mpp_network if mpp else self.read.network,
                "amount_atomic": amount,
                "asset": None if mpp else "USDC",
                "product": "Inferrail Web Read",
                "route": f"{self.read.mount_prefix}/v1/page",
            }
            detail = {
                "source": "web_read.sqlite3 reads (settled=1)",
                "reconstructed": reconstructed,
                "not_recoverable": ["earlier attempts and rejections", "request id", "client"],
            }
            for kind in ("delivered", "settled"):
                seq = self.store.append(
                    kind,
                    at=row["created_at"],
                    provenance="ledger_backfill",
                    detail=detail,
                    tx_hash=tx if kind == "settled" else None,
                    outcome=kind,
                    **common,
                )
                added += seq is not None
        return added

    def purchases(self) -> list[dict[str, Any]]:
        events = self.store.rows("SELECT * FROM events ORDER BY seq")
        chain = self.chain_status()
        by: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for e in events:
            if e["purchase_id"]:
                by[e["purchase_id"]].append(e)
        out = []
        for pid, evs in by.items():
            types = Counter(e["type"] for e in evs)
            settled = next((e for e in evs if e["type"] == "settled"), None)
            first = evs[0]
            pick = lambda k, evs=evs: next((e[k] for e in evs if e[k]), None)  # noqa: E731
            if settled:
                status = "settled"
            elif types["settlement_unknown"]:
                status = "settlement_unknown"
            elif types["settlement_failed"]:
                status = "settlement_failed"
            elif types["delivered"]:
                status = "delivered_unsettled"
            elif types["delivery_failed"]:
                status = "delivery_failed"
            elif types["duplicate_credential"] and not types["payment_verified"]:
                status = "duplicate"
            elif types["payment_rejected"]:
                status = "rejected"
            else:
                status = "in_progress"
            payer = pick("payer")
            tx = (settled or {}).get("tx_hash")
            network = pick("network")
            out.append(
                {
                    "purchase_id": pid,
                    "first_at": first["at"],
                    "settled_at": settled["at"] if settled else None,
                    "status": status,
                    "product": pick("product"),
                    "route": pick("route"),
                    "rail": pick("rail"),
                    "network": network,
                    "payer": payer,
                    "pay_to": pick("pay_to"),
                    "amount_atomic": (settled or {}).get("amount_atomic") or pick("amount_atomic"),
                    "tx_hash": tx,
                    "tx_verified": chain.get(pid, {}).get("outcome") == "chain_confirmed",
                    "tx_from_hint": bool(
                        settled
                        and settled["provenance"] == "ledger_backfill"
                        and tx
                        and settled["rail"] == "x402"
                    ),
                    "explorer": EXPLORERS.get(network or "", "") + tx
                    if tx and network in EXPLORERS
                    else None,  # fmt: skip
                    "ledger_key": pick("ledger_key"),
                    "attempts": types["payment_attempt"],
                    "retries": max(types["payment_attempt"] - 1, 0),
                    "recoveries": types["recovered"],
                    "delivered": bool(types["delivered"]),
                    "provenance": "ledger_backfill"
                    if all(e["provenance"] == "ledger_backfill" for e in evs)
                    else "live",
                    "classification": self.gm.payer_classes.get(
                        (payer or "").lower(), "unconfirmed"
                    )
                    if settled
                    else None,
                    "chain": chain.get(pid),
                    "codes": sorted({e["code"] for e in evs if e["code"]}),
                    "request_keys": sorted({e["request_key"] for e in evs if e["request_key"]}),
                    "asset": pick("asset"),
                    "client": pick("client"),
                    "events": len(evs),
                }
            )
        return sorted(out, key=lambda p: -(p["settled_at"] or p["first_at"]))

    def chain_status(self) -> dict[str, dict[str, Any]]:
        rows = self.store.rows(
            "SELECT purchase_id, outcome, code, at, detail FROM events "
            "WHERE type='reconciliation' AND code LIKE 'chain:%' ORDER BY seq"
        )
        return {r["purchase_id"]: r for r in rows if r["purchase_id"]}

    def timeline(self, pid: str) -> list[dict[str, Any]]:
        return self.store.rows("SELECT * FROM events WHERE purchase_id=? ORDER BY seq", (pid,))

    def summary(self) -> dict[str, Any]:
        purchases = self.purchases()
        settled = [p for p in purchases if p["status"] == "settled"]
        events = self.store.rows(
            "SELECT type, COUNT(*) AS n, COALESCE(SUM(attempt > 1), 0) AS retries FROM events "
            "GROUP BY type"
        )
        n = {r["type"]: r["n"] for r in events}
        payers = Counter(p["payer"] for p in settled if p["payer"])
        classes = Counter(
            self.gm.payer_classes.get(w.lower(), "unconfirmed") for w in payers
        )  # fmt: skip
        by_product: dict[str, int] = defaultdict(int)
        by_rail: dict[str, int] = defaultdict(int)
        days: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for p in settled:
            by_product[p["product"] or "unknown"] += p["amount_atomic"] or 0
            by_rail[f"{p['rail']} · {p['network']}"] += p["amount_atomic"] or 0
            days[iso(p["settled_at"])[:10]]["settled"] += 1
            days[iso(p["settled_at"])[:10]]["revenue_atomic"] += p["amount_atomic"] or 0
        for p in purchases:
            days[iso(p["first_at"])[:10]]["purchases"] += 1
        for row in self.store.rows(
            "SELECT hour, SUM(n) AS n FROM challenges GROUP BY hour ORDER BY hour"
        ):
            days[iso(row["hour"] * 3600)[:10]]["price_checks"] += row["n"]
        ledger = self.ledger_rows(
            "SELECT COUNT(*) AS n, COALESCE(SUM(CAST(price_usd AS REAL)), 0) AS usd "
            "FROM reads WHERE settled=1"
        )
        legacy = self.ledger_rows(
            "SELECT kind, code, COUNT(*) AS n FROM events GROUP BY kind, code"
        )
        storage = self.storage()
        head = self.store.head()
        return {
            "generated_at": time.time(),
            "money": {
                "settled_revenue_usd": usd(sum(p["amount_atomic"] or 0 for p in settled)),
                "settled_purchases": len(settled),
                "delivered_paid_requests": sum(1 for p in settled if p["delivered"]),
                "by_product_usd": {k: usd(v) for k, v in by_product.items()},
                "by_rail_usd": {k: usd(v) for k, v in by_rail.items()},
                "fees_usd": "0 recorded (MPP network fees are paid by the buyer; x402 facilitator "
                "fees are not recorded per sale)",
            },
            "buyers": {
                "paying_wallets": len(payers),
                "independent_confirmed": classes["independent"],
                "unconfirmed": classes["unconfirmed"],
                "affiliated_or_test": classes["affiliated"] + classes["test"],
                "repeat_buyers": sum(1 for c in payers.values() if c >= 2),
            },
            "intent": {
                "payment_attempts": n.get("payment_attempt", 0),
                "retries": sum(r["retries"] for r in events),
                "rejected": n.get("payment_rejected", 0),
                "duplicate_payments": n.get("duplicate_credential", 0),
                "delivery_failures": n.get("delivery_failed", 0),
                "settlement_failures": n.get("settlement_failed", 0),
                "settlement_unknown": n.get("settlement_unknown", 0),
                "recoveries": n.get("recovered", 0),
                "refunds_owed": n.get("refund_owed", 0),
            },
            "prepaid": self.prepaid(),
            "demand": {
                "price_checks_since_recorder": sum(d["price_checks"] for d in days.values()),
                "legacy_funnel": {f"{r['kind']}:{r['code']}": r["n"] for r in legacy},
            },
            "history": [{"day": k, **v} for k, v in sorted(days.items())],
            "reconciliation": self.reconcile_local(settled, ledger[0] if ledger else None),
            "freshness": {
                "head_seq": head["seq"],
                "head_hash": head["hash"],
                "last_event_at": head["at"],
                "chain_check": "on" if self.gm.chain_check else "off",
                "last_chain_check_at": self.last_chain_run or None,
                **self.store.health(),
                "storage": storage,
                "recorder": self.recorder_health(storage),
                "release": os.environ.get("RENDER_GIT_COMMIT", "unknown")[:12],
            },
        }

    def reconcile_local(self, settled: list[dict[str, Any]], ledger: Any) -> dict[str, Any]:
        refs = {r["payment_ref"] for r in self.ledger_rows(
            "SELECT payment_ref FROM reads WHERE settled=1")}  # fmt: skip
        event_refs = {p["ledger_key"] for p in settled}
        events_usd = sum(p["amount_atomic"] or 0 for p in settled)
        ledger_usd = int(Decimal(str(ledger["usd"])) * 1_000_000) if ledger else 0
        issues = []
        for ref in sorted(refs - event_refs):
            issues.append({"kind": "ledger_sale_without_event", "ledger_key": ref})
        for ref in sorted(event_refs - refs):
            issues.append({"kind": "event_sale_without_ledger_row", "ledger_key": ref})
        if ledger and abs(events_usd - ledger_usd) > 1:
            issues.append(
                {"kind": "revenue_mismatch", "events_usd": usd(events_usd),
                 "ledger_usd": usd(ledger_usd)}
            )  # fmt: skip
        mismatched = [p for p in settled if (p["chain"] or {}).get("outcome") == "chain_mismatch"]
        issues += [{"kind": "chain_mismatch", "purchase_id": p["purchase_id"]} for p in mismatched]
        return {
            "ledger_settled": len(refs),
            "event_settled": len(event_refs),
            "chain_confirmed": sum(1 for p in settled if p["tx_verified"]),
            "issues": issues,
            "chain_verified": self.store.verify_chain(),
        }

    def storage(self) -> dict[str, Any]:
        """Free space on the volume holding the event file, and what uses it (like `df` and
        `du` on the data root: the parent of the service's data directory)."""
        out: dict[str, Any] = {"path": str(self.store.path.parent)}
        with contextlib.suppress(OSError):
            du = shutil.disk_usage(self.store.path.parent)
            out.update(disk_total_bytes=du.total, disk_free_bytes=du.free)
        root = self.store.path.parent.parent
        usage: dict[str, int] = {}
        seen = 0
        for top in sorted(root.iterdir()) if root.is_dir() else []:
            size = 0
            with contextlib.suppress(OSError):
                files = [top] if top.is_file() else top.rglob("*")
                for f in files:
                    seen += 1
                    if seen > 5000:  # bounded walk
                        break
                    if f.is_file():
                        size += f.stat().st_size
            usage[top.name] = size
        out["usage_by_entry"] = usage
        for f in (self.store.path, self.ledger_path):
            with contextlib.suppress(OSError):
                out[f"{f.name}_bytes"] = f.stat().st_size
        return out

    def recorder_health(self, storage: dict[str, Any]) -> dict[str, Any]:
        """ok / warning / critical, with reasons. Visible even when no write has succeeded since
        a failure (the counter lives in the running process and is also logged)."""
        problems: list[tuple[str, str]] = []
        lost = getattr(self.store, "lost", 0)
        if lost:
            problems.append(("critical", f"{lost} event(s) not recorded since the last good write "
                             f"({self.store.last_error})"))  # fmt: skip
        gaps = self.store.health()["gaps_recorded"]
        if gaps["n"]:
            problems.append(("warning", f"{int(gaps['lost'] or 0)} event(s) lost earlier "
                             f"({gaps['n']} recorded gap(s))"))  # fmt: skip
        free, total = storage.get("disk_free_bytes"), storage.get("disk_total_bytes")
        if free is None:
            problems.append(("warning", "disk usage unavailable"))
        elif free < DISK_CRITICAL_BYTES:
            problems.append(("critical", f"disk almost full: {free} bytes free"))
        elif free < DISK_WARN_BYTES or (total and free / total < DISK_WARN_RATIO):
            problems.append(("warning", f"disk low: {free} bytes free"))
        if not os.access(self.store.path, os.W_OK):
            problems.append(("critical", "event file is not writable"))
        level = "ok"
        if problems:
            level = "critical" if any(p[0] == "critical" for p in problems) else "warning"
        return {"level": level, "problems": [p[1] for p in problems]}

    async def chain_check(self, client: Any) -> int:
        """Confirm up to CHAIN_BATCH settled purchases on chain (not yet confirmed or refuted)."""
        if not self.gm.chain_check or time.time() - self.last_chain_run < CHAIN_INTERVAL_S:
            return 0
        self.last_chain_run = time.time()
        done = 0
        for p in [p for p in self.purchases() if p["status"] == "settled"]:
            if done >= CHAIN_BATCH:
                break
            if p["chain"] or not p["tx_hash"] or p["network"] not in self.gm.rpcs:
                continue
            outcome, detail = await self._verify(client, p)
            done += 1
            if outcome == "chain_unavailable":
                continue  # try again next run; nothing is recorded for a transient failure
            self.store.record(
                "reconciliation",
                provenance="reconcile",
                purchase_id=p["purchase_id"],
                ledger_key=p["ledger_key"],
                tx_hash=p["tx_hash"],
                network=p["network"],
                outcome=outcome,
                code=f"chain:{outcome}",
                dedup_key=f"chain:{p['purchase_id']}",
                detail=detail,
            )
        return done

    async def _verify(self, client: Any, p: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        try:
            resp = await client.post(
                self.gm.rpcs[p["network"]],
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "eth_getTransactionReceipt",
                    "params": [p["tx_hash"]],
                },  # fmt: skip
                timeout=8,
            )
            receipt = resp.json().get("result")
        except Exception as exc:  # noqa: BLE001
            return "chain_unavailable", {"error": type(exc).__name__}
        if not receipt:
            return "chain_unavailable", {"error": "no_receipt"}
        pay_to = (p["pay_to"] or "").lower()
        transfers = [
            log for log in receipt.get("logs", [])
            if log.get("topics", [None])[0] == TRANSFER and len(log["topics"]) == 3
            and "0x" + log["topics"][2][-40:] == pay_to
            and int(log.get("data") or "0x0", 16) == (p["amount_atomic"] or -1)
        ]  # fmt: skip
        checks = {
            "status_success": receipt.get("status") == "0x1",
            "transfer_to_pay_to_for_amount": bool(transfers),
            "payer_matches": bool(
                transfers and "0x" + transfers[0]["topics"][1][-40:] == (p["payer"] or "")
            ),
        }
        if p["rail"] == "x402" and p["ledger_key"] and ":" in p["ledger_key"]:
            payer, nonce = p["ledger_key"].split(":", 1)
            checks["authorization_nonce_matches"] = any(
                log.get("topics", [None])[0] == AUTHORIZATION_USED
                and "0x" + log["topics"][1][-40:] == payer
                and log["topics"][2].lower() == nonce.lower()
                for log in receipt.get("logs", [])
                if len(log.get("topics", [])) == 3
            )
        detail = {"block": receipt.get("blockNumber"), "checks": checks}
        return ("chain_confirmed" if all(checks.values()) else "chain_mismatch"), detail

    def investor_export(self) -> dict[str, Any]:
        s = self.summary()
        rows = []
        for p in self.purchases():
            if p["status"] != "settled":
                continue
            rows.append(
                {
                    "settled_at_utc": iso(p["settled_at"]),
                    "product": p["product"],
                    "rail": p["rail"],
                    "network": p["network"],
                    "amount_usd": usd(p["amount_atomic"]),
                    "transaction": p["tx_hash"],
                    "explorer": p["explorer"],
                    "settlement_evidence": "confirmed on chain by God Mode"
                    if p["tx_verified"]
                    else "recorded by the payment service; chain check pending",
                    "delivery_evidence": "the service records a sale only after delivering it",
                    "buyer": {
                        "independent": "independent (operator-confirmed)",
                        "affiliated": "affiliated (not customer revenue)",
                        "test": "test (not customer revenue)",
                    }.get(p["classification"] or "", "independence not confirmed"),
                    "record": "reconstructed from the ledger"
                    if p["provenance"] == "ledger_backfill"
                    else "recorded live",
                }
            )
        return {
            "generated_at_utc": iso(time.time()),
            "what_this_shows": "Settled, delivered purchases of Inferrail services with the "
            "public transaction for each. It does not show demand, retention or product-market "
            "fit.",
            "totals": {
                "settled_purchases": s["money"]["settled_purchases"],
                "settled_revenue_usd": s["money"]["settled_revenue_usd"],
                "independent_buyers_confirmed": s["buyers"]["independent_confirmed"],
                "buyers_not_confirmed_independent": s["buyers"]["unconfirmed"],
                "repeat_buyers": s["buyers"]["repeat_buyers"],
            },
            "purchases": rows,
            "integrity": {
                "event_history_head": s["freshness"]["head_hash"],
                "chain_of_events_verified": s["reconciliation"]["chain_verified"]["ok"],
            },
        }


# -- authentication ------------------------------------------------------------------------------


class Auth:
    def __init__(self, gm: GodModeSettings, store: Any):
        self.gm, self.store = gm, store
        self.db = pk.AuthStore(Path(store.path).with_name(pk.DB_NAME))
        self.key = bytes.fromhex(self.db.meta("key"))
        self.passkeys: Any = None
        if gm.login_secret is None or self.retired():
            self.disable_legacy()  # also repairs whichever file lost its record
        if gm.origin is not None:
            try:
                self.passkeys = pk.Passkeys(gm.origin, self.db)
            except Exception:
                if gm.login_secret is None:
                    raise  # no other way in: leave God Mode unmounted rather than half-open
                log.exception("passkey sign-in is off: WebAuthn setup failed")

    def _sign(self, payload: bytes) -> str:
        return hmac.new(self.key, payload, hashlib.sha256).hexdigest()

    def legacy_ends_at(self) -> float | None:
        proven = self.db.meta("backup_proven_at")
        return float(proven) + LEGACY_GRACE_S if proven else None

    def backup_proven(self) -> bool:
        """At least two registered passkeys have each signed in."""
        return sum(c["last_used_at"] is not None for c in self.db.credentials()) >= 2

    def signed_in(self) -> None:
        """After a passkey sign-in: start the old secret's last days once a backup is proven."""
        if self.backup_proven():
            self.db.set_meta_once("backup_proven_at", str(time.time()))

    def retired(self) -> bool:
        marked = "SELECT 1 FROM access_log WHERE kind='secret_disabled' LIMIT 1"
        return bool(self.db.meta("legacy_disabled") or self.store.rows(marked))

    def disable_legacy(self) -> None:
        """For good, in both files: neither alone can bring the old secret back."""
        if not self.store.rows("SELECT 1 FROM access_log WHERE kind='secret_disabled' LIMIT 1"):
            self.store.log_access("secret_disabled", True, None)
        self.store.rows(RETIRE_SECRET)
        self.db.set_meta_once("legacy_disabled", str(time.time()))

    def legacy_open(self) -> bool:
        """Whether the old access secret still works. Checked on every request it opened."""
        if not self.gm.login_secret or self.retired():
            return False
        ends = self.legacy_ends_at()
        if ends is not None and time.time() >= ends and self.backup_proven():
            self.disable_legacy()
            self.db.audit("secret_disabled", True, "host", "automatic")
            return False
        return True

    def notice(self) -> str:
        """What is left of the move to passkeys, shown on every page until it is done."""
        if self.legacy_open():
            if self.passkeys is None:
                return ""
            if not self.backup_proven():
                return ("The old access secret still works. Sign in once with each of two "
                        "different passkeys, then turn it off in Security.")  # fmt: skip
            return "The old access secret still works. Turn it off in Security."
        if self.gm.secret_set or self.gm.login_secret:
            return ("The old access secret is off, but GODMODE_LOGIN_SECRET is still set on the "
                    "host. Delete it: until then, restoring an old copy of the disk could "
                    "bring it back.")  # fmt: skip
        return ""

    def session(self, request: Request, touch: bool = True) -> Any:
        """The live session behind this request's cookie, or None."""
        s = self.db.session(request.cookies.get(COOKIE, ""))
        if s is None:
            return None
        now, legacy = time.time(), s.credential_id is None
        life = self.gm.legacy_session_s if legacy else self.gm.session_s
        if (
            now >= s.created_at + life
            or now >= s.last_seen_at + self.gm.idle_s
            or (legacy and not self.legacy_open())
        ):
            self.db.end_session(s)
            return None
        if touch and now - s.last_seen_at > 30:
            self.db.touch_session(s)
        return s

    def fresh(self, s: Any) -> bool:
        """Signed in with a passkey in the last few minutes."""
        return s.credential_id is not None and time.time() - s.created_at < FRESH_S

    def source(self, request: Request) -> str:
        """A keyed hash of the client address (never stored raw). Prefers the edge's
        CF-Connecting-IP, then the last X-Forwarded-For hop (added by the proxy, unlike the
        first, which the client controls)."""
        hops = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",")]
        raw = (
            request.headers.get("cf-connecting-ip", "").strip()
            or next((h for h in reversed(hops) if h), "")
            or (request.client.host if request.client else "unknown")
        )
        return self._sign(f"source|{raw}".encode())[:16]

    def throttled(self, source: str) -> bool:
        """Too many recent failures from this source: further failures wait and get 429."""
        since = time.time() - SOURCE_WINDOW_S
        failures = self.store.access_failures_since(since, source)
        return failures + self.db.failures_since(since, source) >= FAILS_PER_SOURCE

    def check_secret(self, given: str) -> bool:
        return self.legacy_open() and hmac.compare_digest(
            hashlib.sha256(given.encode()).digest(),
            hashlib.sha256((self.gm.login_secret or "").encode()).digest(),
        )


def same_origin(request: Request) -> bool:
    """The form came from this host. Compared by host, not scheme: behind the TLS-terminating
    proxy the app may see http while the browser sent https."""
    origin = request.headers.get("origin")
    if origin is None or origin == "null":
        return origin is None  # same-origin posts may omit it; the CSRF token still applies
    return urlsplit(origin).netloc == request.headers.get("host", request.url.netloc)


# -- pages ---------------------------------------------------------------------------------------


def _page(title: str, body: str, seq: int | None = None, csrf: str | None = None) -> str:
    nav = ""
    if csrf is not None:
        nav = (
            f'<nav class="nav"><a href="{PREFIX}/">Overview</a>'
            f'<a href="{PREFIX}/transactions">Transactions</a>'
            f'<a href="{PREFIX}/reconciliation">Reconciliation</a>'
            f'<a href="{PREFIX}/export">Investor export</a>'
            f'<a href="{PREFIX}/security">Security</a>'
            f'<form method="post" action="{PREFIX}/logout">'
            f'<input type="hidden" name="csrf" value="{csrf}">'
            '<button type="submit" class="link">Sign out</button></form></nav>'
        )
    seq_attr = f' data-seq="{seq}"' if seq is not None else ""
    body = body.replace("<table>", '<div class="tw"><table>').replace("</table>", "</table></div>")
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="robots" content="noindex, nofollow">'
        f"<title>{html.escape(title)} · God Mode</title>"
        f'<link rel="stylesheet" href="{PREFIX}/static/app.css"></head>'
        f'<body{seq_attr}><header class="top"><div class="brand">Inferrail <span>God Mode</span>'
        f"</div>{nav}</header><main>{body}</main>"
        f'<script src="{PREFIX}/static/app.js"></script>'
        f'<script src="{PREFIX}/static/passkeys.js"></script></body></html>'
    )


def _e(value: Any) -> str:
    return html.escape("—" if value in (None, "") else str(value))


def _tiles(items: list[tuple[str, Any, str]]) -> str:
    return '<div class="tiles">' + "".join(
        f'<div class="tile"><div class="label">{_e(k)}</div><div class="value">{_e(v)}</div>'
        f'<div class="note">{html.escape(str(n)) if n else ""}</div></div>'
        for k, v, n in items
    ) + "</div>"  # fmt: skip


def _status(p: dict[str, Any]) -> str:
    return f'<span class="badge {p["status"]}">{_e(STATUS_LABELS[p["status"]])}</span>'


def _class_badge(c: str | None) -> str:
    if c is None:
        return "—"
    return f'<span class="badge cls-{c}">{_e(c)}</span>'


def overview_html(s: dict[str, Any], purchases: list[dict[str, Any]], csrf: str) -> str:
    m, b, i, d, f = s["money"], s["buyers"], s["intent"], s["demand"], s["freshness"]
    rec = s["reconciliation"]
    warn = (
        '<p class="callout">Settled purchases show that the payment and delivery path works. '
        "They are not, by themselves, evidence of repeatable demand or retention.</p>"
    )
    gaps = f["gaps_recorded"]
    health = []
    if f["lost_since_last_write"] or gaps["n"]:
        health.append(
            f"Telemetry gap: {f['lost_since_last_write'] + int(gaps['lost'] or 0)} event(s) not "
            "recorded because of a storage error. The payment ledger is unaffected."
        )
    if not rec["chain_verified"]["ok"]:
        health.append(
            f"Event history failed verification at seq {rec['chain_verified']['first_bad_seq']}."
        )
    health += [f"Reconciliation: {x['kind'].replace('_', ' ')}" for x in rec["issues"]]
    recorder = f["recorder"]
    health += [f"Recorder {recorder['level']}: {p}" for p in recorder["problems"]]
    health_html = "".join(f'<p class="alert">{_e(h)}</p>' for h in health)
    recent = (
        "".join(_row(p) for p in purchases[:10])
        or '<tr><td colspan="7">No purchases yet.</td></tr>'
    )
    history = "".join(
        f"<tr><td>{_e(h['day'])}</td><td>${usd(h.get('revenue_atomic', 0))}</td>"
        f"<td>{h.get('settled', 0)}</td><td>{h.get('purchases', 0)}</td>"
        f"<td>{h.get('price_checks', 0)}</td></tr>"
        for h in reversed(s["history"][-30:])
    )  # fmt: skip
    breakdown = "".join(
        f"<tr><td>{_e(k)}</td><td>${_e(v)}</td></tr>"
        for k, v in {**m["by_product_usd"], **m["by_rail_usd"]}.items()
    )
    body = (
        f"<h1>Commercial activity</h1>{warn}{health_html}"
        "<h2>Money</h2>"
        + _tiles([
            ("Settled revenue", f"${m['settled_revenue_usd']}", "sum of settled purchases"),
            ("Settled purchases", m["settled_purchases"], "each one settled on chain"),
            ("Delivered paid requests", m["delivered_paid_requests"], "settled and delivered"),
            ("Confirmed on chain", rec["chain_confirmed"], f"chain check {f['chain_check']}"),
        ])
        + "<h2>Buyers</h2>"
        + _tiles([
            ("Paying wallets", b["paying_wallets"], "a wallet is not a customer"),
            ("Independent buyers", b["independent_confirmed"], "operator-confirmed"),
            ("Independence unconfirmed", b["unconfirmed"], "not counted as customers"),
            ("Repeat buyers", b["repeat_buyers"], "2+ settled purchases"),
        ])
        + "<h2>Purchase attempts</h2>"
        + _tiles([
            ("Payment attempts", i["payment_attempts"], f"{i['retries']} retries"),
            ("Rejected", i["rejected"], f"{i['duplicate_payments']} duplicate payments"),
            ("Delivery failures", i["delivery_failures"], "not charged"),
            ("Settlement failures", i["settlement_failures"] + i["settlement_unknown"],
             f"{i['settlement_unknown']} unknown"),
            ("Recoveries", i["recoveries"], "paid result returned again, no charge"),
        ])
        + "<h2>Demand</h2>"
        + _tiles([("Price checks (402)", d["price_checks_since_recorder"],
                   "since the recorder started; not purchases")])
        + "<section><h2>Recent purchases</h2>"
        '<table><thead><tr><th>Time</th><th>Product</th><th>Rail</th><th>Amount</th>'
        f"<th>Status</th><th>Buyer</th><th>Tx</th></tr></thead><tbody>{recent}</tbody></table>"
        f'<p><a href="{PREFIX}/transactions">All transactions →</a></p></section>'
        '<div class="grid2">'
        "<section><h2>Revenue by product and rail</h2><table><tbody>"
        f"{breakdown or '<tr><td>No revenue yet.</td></tr>'}</tbody></table>"
        "</section><section><h2>Activity by day</h2><table><thead><tr><th>Day</th><th>Revenue</th>"
        "<th>Settled</th>"
        f"<th>Purchases</th><th>Price checks</th></tr></thead><tbody>{history}</tbody></table>"
        "</section></div>"
        "<h2>Freshness and integrity</h2>"
        + _tiles([
            ("Last event", iso(f["last_event_at"]), f"seq {f['head_seq']}"),
            ("History head", short(f["head_hash"], 8), "copy off-host to pin history"),
            ("History verified", "yes" if rec["chain_verified"]["ok"] else "NO",
             f"{rec['chain_verified']['checked']} events"),
            ("Disk free", _bytes(f["storage"].get("disk_free_bytes")),
             f"of {_bytes(f['storage'].get('disk_total_bytes'))} at {f['storage'].get('path')}"),
            ("Recorder", f["recorder"]["level"], f"{f['lost_since_last_write']} unrecorded now"),
            ("Release", f["release"], "RENDER_GIT_COMMIT"),
        ])
        + "<h3>Before the recorder (aggregate counts from the ledger)</h3>"
        + '<p class="muted">These counts carry no purchase identity, so they cannot be linked to '
        "individual purchases.</p>"
        + "<table><tbody>"
        + "".join(f"<tr><td>{_e(k)}</td><td>{v}</td></tr>" for k, v in sorted(d["legacy_funnel"].items()))  # noqa: E501
        + "</tbody></table>"
        + _prepaid_html(s.get("prepaid") or {})
        + "<h2>Definitions</h2><dl>"
        + "".join(f"<dt>{_e(k)}</dt><dd>{_e(v)}</dd>" for k, v in DEFINITIONS)
        + "</dl>"
    )  # fmt: skip
    return _page("Overview", body, f["head_seq"], csrf)


DEFINITIONS = (
    (
        "Settled revenue",
        "Sum of the amounts of purchases with a settled event (the transfer settled; "
        "for x402 the facilitator reported success, for MPP the transfer was confirmed). "
        "Attempts, retries, recoveries and failed settlements never add to it.",
    ),
    (
        "Settled purchases",
        "Distinct purchases (one payment: x402 payer and nonce, or one MPP "
        "credential) with a settled event. A purchase can settle once.",
    ),
    ("Delivered paid requests", "Settled purchases whose result was delivered."),
    (
        "Confirmed on chain",
        "Settled purchases whose transaction receipt shows success and a transfer "
        "of the amount from the payer to the receiving wallet (x402: also the nonce).",
    ),
    (
        "Paying wallets",
        "Distinct payer addresses with a settled purchase. A wallet is not a customer.",
    ),
    (
        "Independent buyers",
        "Paying wallets the operator classified as independent "
        "(GODMODE_PAYER_CLASSES). Never inferred from an unfamiliar address.",
    ),
    ("Repeat buyers", "Paying wallets with two or more settled purchases."),
    (
        "Payment attempts",
        "Requests that reached the service carrying a payment; a retry of the same "
        "payment is counted again and marked as a retry.",
    ),
    (
        "Rejected",
        "Payments refused before delivery (invalid, unfunded, wrong route, not accepted).",
    ),
    ("Delivery failures", "Paid requests the service couldn't deliver; nothing was charged."),
    (
        "Settlement failures",
        "Delivered requests whose transfer did not settle (or whose outcome is unknown).",
    ),
    ("Recoveries", "A paid result returned again to its payer without a second charge."),
    ("Price checks", "Unpaid HTTP 402 answers, counted per hour; they are not purchases."),
    (
        "Recorder",
        "ok, warning or critical: unrecorded events, recorded gaps, disk below 100 MB or "
        "10% free (critical below 25 MB), or an unwritable event file.",
    ),
)


def _prepaid_html(p: dict[str, Any]) -> str:
    """The prepaid conversion section: counts only, no wallet or workspace identities."""
    if not p:
        return ""
    paths = "".join(f"<tr><td>{_e(k)}</td><td>{v}</td></tr>" for k, v in p["client_paths"].items())
    families = "".join(
        f"<tr><td>{_e(k)}</td><td>{v}</td></tr>"
        for k, v in p.get("bundle_price_checks_by_client", {}).items()
    )
    return (
        "<h2>Prepaid conversion</h2>"
        + _tiles([
            ("Bundle price checks", p["bundle_price_checks"], "unsigned 402s: not purchases"),
            ("Bundle purchases signed", p["bundle_purchases_signed"], "reached the handler"),
            ("Bundles settled", p["bundle_purchases_settled"],
             f"{p['bundle_purchasers']} purchasers, {p['bundle_purchasers_independent']} "
             "confirmed independent"),
            ("Duplicate purchases refused", p["duplicate_purchases_refused"], "nothing charged"),
            ("First prepaid read", p["workspaces_with_a_prepaid_read"], "paying workspaces"),
            ("Repeat prepaid use", p["workspaces_with_repeat_prepaid_use"], "on 2+ days"),
            ("Reads from credits", p["prepaid_reads_by_key"] + p["prepaid_reads_by_wallet_sign_in"],
             f"{p['prepaid_reads_by_wallet_sign_in']} by wallet sign-in"),
            ("Credits recovered", p["credits_recovered_by_wallet"], "wallet sign-in for a key"),
        ])
        + f'<p class="muted">Hosted ledger: {_e(p["hosted_ledger"])}. {_e(p["client_paths_note"])}'
        + "</p><table><thead><tr><th>Client path</th><th>Paid requests</th></tr></thead><tbody>"
        + (paths or "<tr><td>None reported yet.</td><td></td></tr>")
        + "</tbody></table>"
        + "<table><thead><tr><th>Bundle price checks by client family</th><th>Checks</th></tr>"
        + "</thead><tbody>"
        + (families or "<tr><td>None counted yet.</td><td></td></tr>")
        + "</tbody></table>"
    )  # fmt: skip


def _bytes(n: int | None) -> str:
    if n is None:
        return "—"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024  # type: ignore[assignment]
    return str(n)


# What each refusal code means, for the operator (the codes come from the x402 SDK, the MPP rail
# and our own checks; anything unlisted is shown as recorded). Never shown to buyers.
_REASON_TEXT = (
    ("invalid_exact_evm_insufficient_balance", "the paying wallet doesn't hold enough USDC"),
    ("invalid_exact_evm_payload_authorization_valid_before", "the authorization had expired"),
    ("invalid_exact_evm_payload_authorization_valid_after", "the authorization isn't valid yet"),
    ("invalid_exact_evm_payload_signature", "the signature doesn't verify"),
    ("invalid_exact_evm_failed_to_verify_signature", "the signature couldn't be checked"),
    ("invalid_exact_evm_payload_undeployed_smart_wallet", "a smart wallet not deployed yet"),
    ("invalid_exact_evm_payload_recipient_mismatch", "paid another address than ours"),
    ("invalid_exact_evm_payload_authorization_value_mismatch", "signed a different amount"),
    ("invalid_exact_evm_nonce_already_used", "this authorization was already spent"),
    ("network_mismatch", "signed for another network"),
    ("unsupported_scheme", "a payment scheme we don't offer"),
    ("invalid_exact_evm_transaction_simulation_failed", "the transfer would fail on chain"),
    ("unknown", "refused without a reason (no error in the PAYMENT-REQUIRED header)"),
)


def fold_reason(rail: str, text: str) -> str:
    """The code as the payment code records it (service._reason: folded to [a-z0-9_], capped)."""
    folded = "".join(ch if ch.isascii() and ch.isalnum() else "_" for ch in text.lower())
    return f"{rail}:{'_'.join(filter(None, folded.split('_')))[:48] or 'unknown'}"


REASONS = {fold_reason("x402", code): text for code, text in _REASON_TEXT}
FAILED = ("rejected", "settlement_failed", "delivery_failed", "duplicate")


def short_addr(addr: str | None) -> str:
    return f"{addr[:6]}…{addr[-4:]}" if addr and len(addr) > 12 else (addr or "—")


def rejection_breakdown(purchases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Failed purchases by reason: how many, from how many wallets, how many of those wallets
    tried more than once, and how many of them ever paid (a lost sale versus noise)."""
    paid = {(p["payer"] or "").lower() for p in purchases if p["status"] == "settled"}
    groups: dict[str, list[dict[str, Any]]] = {}
    for p in purchases:
        if p["status"] in FAILED:
            for code in p["codes"] or ["(no code recorded)"]:
                groups.setdefault(code, []).append(p)
    out = []
    for code, ps in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        wallets: dict[str, int] = {}
        for p in ps:
            if p["payer"]:
                wallets[p["payer"].lower()] = wallets.get(p["payer"].lower(), 0) + 1
        out.append({
            "code": code, "meaning": REASONS.get(code, ""), "purchases": len(ps),
            "wallets": len(wallets), "repeat_wallets": sum(1 for n in wallets.values() if n > 1),
            "wallets_that_paid": sum(1 for w in wallets if w in paid),
            "first": min(p["first_at"] for p in ps), "last": max(p["first_at"] for p in ps),
            "clients": sorted({p["client"] for p in ps if p.get("client")}),
            "routes": sorted({p["route"] for p in ps if p.get("route")}),
        })  # fmt: skip
    return out


def _breakdown_html(purchases: list[dict[str, Any]]) -> str:
    rows = rejection_breakdown(purchases)
    if not rows:
        return ""
    body = "".join(
        f"<tr><td><a href=\"{PREFIX}/transactions?reason={_e(r['code'])}\">{_e(r['code'])}</a>"
        f"<div class=\"muted\">{_e(r['meaning'])}</div></td><td>{r['purchases']}</td>"
        f"<td>{r['wallets']}</td><td>{r['repeat_wallets']}</td><td>{r['wallets_that_paid']}</td>"
        f"<td>{_e(', '.join(r['clients']) or '—')}</td><td>{_e(', '.join(r['routes']) or '—')}</td>"
        f"<td>{_e(iso(r['first']))} → {_e(iso(r['last']))}</td></tr>"
        for r in rows
    )  # fmt: skip
    return (
        "<h2>Why purchases failed</h2><p class=\"muted\">Each failed purchase by the reason "
        "recorded with it. \"Paid since\" counts wallets that also have a settled purchase: a "
        "refusal from a wallet that never pays is unlikely to be a lost sale.</p>"
        "<table><thead><tr><th>Reason</th><th>Purchases</th><th>Wallets</th><th>Retried</th>"
        "<th>Paid since</th><th>Clients</th><th>Routes</th><th>When</th></tr></thead>"
        f"<tbody>{body}</tbody></table>"
    )


def _row(p: dict[str, Any]) -> str:
    tx = (
        f'<a href="{_e(p["explorer"])}" rel="noreferrer noopener" target="_blank">'
        f"{_e(short(p['tx_hash']))}</a>"
        if p["explorer"]
        else _e(short(p["tx_hash"]))
    )
    return (
        f'<tr><td><a href="{PREFIX}/transactions/{_e(p["purchase_id"])}">{_e(iso(p["settled_at"] or p["first_at"]))}</a></td>'  # noqa: E501
        f"<td>{_e(p['product'])}</td><td>{_e(p['rail'])} · {_e(p['network'])}</td>"
        f"<td>${_e(usd(p['amount_atomic']))}</td><td>{_status(p)}</td>"
        f"<td>{_class_badge(p['classification'])} {_e(short_addr(p['payer']))}</td>"
        f"<td>{_why(p)}</td><td>{tx}</td></tr>"
    )  # fmt: skip


def _why(p: dict[str, Any]) -> str:
    """For a purchase that didn't settle: its recorded reason, the client family and the route
    when it isn't the single-page read."""
    if p["status"] == "settled":
        return "—"
    parts = [_e(", ".join(p["codes"]) or "no code recorded")]
    if p.get("client"):
        parts.append(f"client {_e(p['client'])}")
    if p.get("route") and not str(p["route"]).endswith("/v1/page"):
        parts.append(_e(p["route"]))
    return " · ".join(parts)


FILTERS = (
    "status", "rail", "network", "product", "wallet", "q", "from", "to", "reason", "request",
    "lifecycle",
)  # fmt: skip


def filter_purchases(purchases: list[dict[str, Any]], f: dict[str, str]) -> list[dict[str, Any]]:
    out = purchases
    if f.get("status"):
        out = [p for p in out if p["status"] == f["status"]]
    for key in ("rail", "network", "product"):
        if f.get(key):
            out = [p for p in out if (p[key] or "") == f[key]]
    if f.get("wallet"):
        out = [p for p in out if (p["payer"] or "").startswith(f["wallet"].lower())]
    if f.get("reason"):
        out = [p for p in out if any(f["reason"] in c for c in p["codes"])]
    if f.get("q"):
        q = f["q"].lower()
        out = [
            p for p in out
            if q in (p["tx_hash"] or "").lower() or q in (p["ledger_key"] or "").lower()
            or q in p["purchase_id"]
        ]  # fmt: skip
    if f.get("request"):
        key = request_key_of(f["request"])
        out = [p for p in out if key in p["request_keys"]]
    if f.get("lifecycle") == "retried":
        out = [p for p in out if p["retries"]]
    elif f.get("lifecycle") == "recovered":
        out = [p for p in out if p["recoveries"]]
    if f.get("from"):
        out = [p for p in out if iso(p["first_at"])[:10] >= f["from"]]
    if f.get("to"):
        out = [p for p in out if iso(p["first_at"])[:10] <= f["to"]]
    return out


def transactions_html(
    purchases: list[dict[str, Any]], f: dict[str, str], seq: int, csrf: str
) -> str:
    rows = filter_purchases(purchases, f)

    def select(name: str, values: list[str], labels: dict[str, str] | None = None) -> str:
        opts = "".join(
            f'<option value="{_e(v)}"{" selected" if f.get(name) == v else ""}>'
            f"{_e((labels or {}).get(v, v))}</option>"
            for v in values
        )
        return f'<label>{name.title()}<select name="{name}"><option value="">Any</option>{opts}</select></label>'  # noqa: E501

    distinct = lambda k: sorted({p[k] for p in purchases if p[k]})  # noqa: E731
    form = (
        f'<form class="filters" method="get" action="{PREFIX}/transactions">'
        + select("status", list(STATUS_LABELS), STATUS_LABELS)
        + select("rail", distinct("rail"))
        + select("network", distinct("network"))
        + select("product", distinct("product"))
        + f'<label>Wallet<input name="wallet" value="{_e(f.get("wallet", ""))}" placeholder="0x…"></label>'  # noqa: E501
        + f'<label>Hash or id<input name="q" value="{_e(f.get("q", ""))}"></label>'
        + f'<label>Reason<input name="reason" value="{_e(f.get("reason", ""))}" placeholder="x402:…"></label>'  # noqa: E501
        + f'<label>Request id<input name="request" value="{_e(f.get("request", ""))}"></label>'  # noqa: E501
        + select("lifecycle", ["retried", "recovered"])
        + f'<label>From<input type="date" name="from" value="{_e(f.get("from", ""))}"></label>'
        + f'<label>To<input type="date" name="to" value="{_e(f.get("to", ""))}"></label>'
        + f'<button type="submit">Filter</button><a class="link" href="{PREFIX}/transactions">Clear</a>'  # noqa: E501
        + "</form>"
    )  # fmt: skip
    body = (
        f"<h1>Transactions</h1>{_breakdown_html(purchases)}{form}<p class=\"muted\">{len(rows)} "
        f"of {len(purchases)} purchase "
        "lifecycles. A retry of the same payment stays in its purchase.</p>"
        "<table><thead><tr><th>Time</th><th>Product</th><th>Rail</th><th>Amount</th><th>Status</th>"
        "<th>Buyer</th><th>Why</th><th>Tx</th></tr></thead><tbody>"
        + ("".join(_row(p) for p in rows) or '<tr><td colspan="8">Nothing matches.</td></tr>')
        + "</tbody></table>"
    )  # fmt: skip
    return _page("Transactions", body, seq, csrf)


def detail_html(p: dict[str, Any], timeline: list[dict[str, Any]], seq: int, csrf: str) -> str:
    chain = p["chain"] or {}
    checks = json.loads(chain["detail"]).get("checks", {}) if chain.get("detail") else {}
    tx_note = ""
    if p["tx_from_hint"] and not p["tx_verified"]:
        tx_note = " (operator hint, not yet confirmed on chain)"

    def dl(items: list[tuple[str, Any]]) -> str:
        return "<dl>" + "".join(f"<dt>{_e(k)}</dt><dd>{v}</dd>" for k, v in items) + "</dl>"

    tx = (
        f'<a href="{_e(p["explorer"])}" rel="noreferrer noopener" target="_blank">{_e(p["tx_hash"])}</a>'  # noqa: E501
        if p["explorer"] else _e(p["tx_hash"])
    )  # fmt: skip
    events = "".join(
        f'<li class="ev {e["type"]}"><div class="when">{_e(iso(e["at"]))}</div>'
        f'<div class="what"><strong>{_e(e["type"].replace("_", " "))}</strong>'
        f"{' · ' + _e(e['code']) if e['code'] else ''}"
        f"{' · attempt ' + _e(e['attempt']) if e['attempt'] else ''}"
        f'<div class="muted">source {_e(e["source"])} · {_e(e["provenance"])} · seq {e["seq"]}'
        f"{' · observed ' + _e(iso(e['observed_at'])) if e['provenance'] != 'live' else ''}</div>"
        + (f'<div class="muted">{_e(e["detail"])}</div>' if e["detail"] else "")
        + "</div></li>"
        for e in timeline
    )  # fmt: skip
    body = (
        f'<p><a href="{PREFIX}/transactions">← Transactions</a></p><h1>Purchase {_e(short(p["purchase_id"], 6))}</h1>'  # noqa: E501
        f"<p>{_status(p)} {_class_badge(p['classification'])}</p>"
        '<div class="grid2"><section><h2>Identity</h2>'
        + dl([("Purchase id", _e(p["purchase_id"])), ("Ledger key", _e(p["ledger_key"])),
              ("Product", _e(p["product"])), ("Endpoint", _e(p["route"])),
              ("Payer", _e(p["payer"])), ("Receiving wallet", _e(p["pay_to"]))])
        + "<h2>Payment</h2>"
        + dl([("Rail · network", f"{_e(p['rail'])} · {_e(p['network'])}"),
              ("Amount", f"${_e(usd(p['amount_atomic']))} ({_e(p['amount_atomic'])} atomic "
               f"{_e(p['asset'] or 'USD stablecoin')})"),
              ("Transaction", tx + _e(tx_note) if p["tx_hash"] else "—"),
              ("Settled at", _e(iso(p["settled_at"]))),
              ("On-chain check", _e(chain.get("outcome", "not checked"))
               + "".join(f"<br><span class=\"muted\">{_e(k)}: {_e(v)}</span>" for k, v in checks.items()))])  # noqa: E501
        + "</section><section><h2>Delivery and lifecycle</h2>"
        + dl([("Delivered", "yes" if p["delivered"] else "no"), ("Attempts", p["attempts"]),
              ("Retries", p["retries"]), ("Recoveries", p["recoveries"]),
              ("Reasons", _e(", ".join(p["codes"]) or "—")),
              ("Request id (hashed)", _e(", ".join(p["request_keys"]) or "—")),
              ("Record", "reconstructed from the ledger (earlier attempts unknown)"
               if p["provenance"] == "ledger_backfill" else "recorded live"),
              ("Buyer classification", _e(p["classification"] or "—")
               + ('<br><span class="muted">operator setting; never inferred from a new wallet</span>'  # noqa: E501
                  if p["classification"] else ""))])
        + f"</section></div><h2>Timeline</h2><ol class=\"timeline\">{events}</ol>"
    )  # fmt: skip
    return _page("Purchase", body, seq, csrf)


def reconciliation_html(s: dict[str, Any], seq: int, csrf: str) -> str:
    r = s["reconciliation"]
    issues = "".join(f"<li>{_e(json.dumps(x))}</li>" for x in r["issues"]) or "<li>None found.</li>"
    body = (
        "<h1>Reconciliation</h1>"
        + _tiles([
            ("Ledger settled sales", r["ledger_settled"], "web_read.sqlite3"),
            ("Recorded settled purchases", r["event_settled"], "commerce events"),
            ("Confirmed on chain", r["chain_confirmed"], f"chain check {s['freshness']['chain_check']}"),  # noqa: E501
            ("Event history", "verified" if r["chain_verified"]["ok"] else "FAILED",
             f"{r['chain_verified']['checked']} events"),
        ])
        + f"<h2>Discrepancies</h2><ul>{issues}</ul>"
        "<p class=\"muted\">Corrections are added as new annotation events; recorded events are "
        "never edited or deleted.</p>"
    )  # fmt: skip
    return _page("Reconciliation", body, seq, csrf)


def export_html(x: dict[str, Any], seq: int, csrf: str) -> str:
    rows = "".join(
        f"<tr><td>{_e(r['settled_at_utc'])}</td><td>{_e(r['product'])}</td><td>{_e(r['rail'])} · "
        f"{_e(r['network'])}</td><td>${_e(r['amount_usd'])}</td><td>"
        + (f'<a href="{_e(r["explorer"])}" rel="noreferrer noopener" target="_blank">{_e(short(r["transaction"]))}</a>'  # noqa: E501
           if r["explorer"] else _e(short(r["transaction"])))
        + f"</td><td>{_e(r['settlement_evidence'])}</td><td>{_e(r['buyer'])}</td><td>{_e(r['record'])}</td></tr>"  # noqa: E501
        for r in x["purchases"]
    )  # fmt: skip
    t = x["totals"]
    body = (
        "<h1>Investor evidence</h1>"
        f'<p class="callout">{_e(x["what_this_shows"])}</p>'
        + _tiles([
            ("Settled purchases", t["settled_purchases"], ""),
            ("Settled revenue", f"${t['settled_revenue_usd']}", ""),
            ("Independent buyers", t["independent_buyers_confirmed"], "operator-confirmed"),
            ("Not confirmed independent", t["buyers_not_confirmed_independent"], ""),
            ("Repeat buyers", t["repeat_buyers"], ""),
        ])
        + "<table><thead><tr><th>Settled</th><th>Product</th><th>Rail</th><th>Amount</th>"
        "<th>Transaction</th><th>Settlement evidence</th><th>Buyer</th><th>Record</th></tr></thead>"
        f"<tbody>{rows or '<tr><td colspan=8>No settled purchases.</td></tr>'}</tbody></table>"
        f'<p class="muted">Event history head {_e(x["integrity"]["event_history_head"])}; '
        f'verified: {_e(x["integrity"]["chain_of_events_verified"])}. '
        f'<a href="{PREFIX}/export.json">Download JSON</a> (no wallet addresses, internal codes or telemetry).</p>'  # noqa: E501
    )  # fmt: skip
    return _page("Investor export", body, seq, csrf)


MESSAGE = '<p id="pk-message" role="status" hidden></p>'


def login_html(token: str, message: str = "", passkeys: bool = False, secret: bool = True) -> str:
    form = (
        f'<form method="post" action="{PREFIX}/login"><label>Access secret'
        '<input type="password" name="secret" autocomplete="current-password" required>'
        f'</label><input type="hidden" name="csrf" value="{_e(token)}">'
        '<button type="submit">Sign in</button></form>'
    )
    if passkeys and secret:
        form = f"<details><summary>Use the old access secret</summary>{form}</details>"
    body = (
        '<section class="login"><h1>Sign in</h1>'
        + (f'<p class="alert">{_e(message)}</p>' if message else "")
        + ('<button type="button" id="pk-sign-in">Sign in with passkey</button>' + MESSAGE
           if passkeys else "")
        + (form if secret else "")
        + "</section>"
    )  # fmt: skip
    return _page("Sign in", body)


def enroll_html() -> str:
    """Public and inert: without a live one-time code the server refuses to register anything."""
    return _page(
        "Add a passkey",
        '<section class="login"><h1>Add a passkey</h1><p class="muted">Your device will ask for '
        "your fingerprint, face or screen lock.</p><label>Name this passkey"
        f'<input id="pk-label" maxlength="{pk.LABEL_MAX}"></label>'
        f'<button type="button" id="pk-enroll">Create passkey</button>{MESSAGE}</section>',
    )


AUDIT_LABELS = {
    "passkey_login": "Passkey sign-in",
    "secret_login": "Sign-in with the old access secret",
    "passkey_add": "Passkey added",
    "passkey_rename": "Passkey renamed",
    "passkey_remove": "Passkey removed",
    "enroll_link": "One-time link created on the host",
    "reset": "All passkeys removed on the host",
    "secret_disabled": "Old access secret turned off",
    "sessions_ended": "Signed out everywhere",
}


def security_html(auth: Auth, session: Any) -> str:
    creds = auth.db.credentials()
    rows = "".join(
        f"<tr><td>{_e(c['label'])}</td>"
        f"<td>{'Synced' if c['synced'] else 'This device only'}</td>"
        f"<td>{iso(c['created_at'])}</td><td>{iso(c['last_used_at'])}</td>"
        f'<td><button type="button" class="link" data-rename="{_e(c["id"])}" '
        f'data-label="{_e(c["label"])}">Rename</button>'
        + (f' <button type="button" class="link" data-remove="{_e(c["id"])}" '
           f'data-label="{_e(c["label"])}">Remove</button>' if len(creds) > 1 else "")
        + "</td></tr>"
        for c in creds
    )  # fmt: skip
    if session.credential_id is None:
        manage = (
            '<p class="callout">You signed in with the old access secret, which can\'t manage '
            "passkeys. Sign in with a passkey, or create a one-time link on the host.</p>"
        )
    else:
        manage = (
            '<div class="filters"><label>Name for a new passkey'
            f'<input id="pk-label" maxlength="{pk.LABEL_MAX}"></label>'
            '<button type="button" id="pk-add">Add a passkey</button></div>'
        )
    if len(creds) < 2:
        manage += (
            '<p class="callout">Add a backup that doesn\'t depend on the same account: a passkey '
            "synced to your Mac and iPhone is one passkey, not two.</p>"
        )
    if auth.legacy_open():
        ends = auth.legacy_ends_at()
        legacy = f"<p>Still works{f' until {iso(ends)}' if ends else ''}.</p>" + (
            '<button type="button" id="disable-secret">Turn off the old access secret</button>'
            if session.credential_id is not None and auth.backup_proven()
            else "<p>It can be turned off once two different passkeys have each signed in.</p>"
        )  # fmt: skip
    else:
        legacy = "<p>Off. Only passkeys work.</p>"
    audit = "".join(
        f"<tr><td>{iso(a['at'])}</td><td>{_e(AUDIT_LABELS.get(a['kind'], a['kind']))}</td>"
        f"<td>{'OK' if a['ok'] else 'Refused'}</td><td>{_e(a['detail'] or '')}</td></tr>"
        for a in auth.db.recent_audit()
    )
    body = (
        f'<div id="security" data-csrf="{_e(session.csrf)}"><h1>Security</h1>{MESSAGE}'
        "<h2>Passkeys</h2><table><tr><th>Name</th><th>Kind</th><th>Added</th><th>Last used</th>"
        f"<th></th></tr>{rows}</table>{manage}"
        f"<h2>Old access secret</h2>{legacy}"
        "<h2>Sessions</h2><p>A session ends after 8 hours, or 1 hour without use.</p>"
        '<button type="button" id="end-sessions">Sign out everywhere</button>'
        "<h2>Recent activity</h2><table><tr><th>When</th><th>What</th><th>Result</th>"
        f"<th>Detail</th></tr>{audit}</table></div>"
    )
    return _page("Security", body, None, session.csrf)


STATIC_DIR = Path(__file__).resolve().parent / "godmode_static"


# -- the app -------------------------------------------------------------------------------------


def create_app(
    store: Any, ledger_path: Path, read_settings: Any, gm: GodModeSettings, *, http: Any = None,
    hosted_ledger_path: Path | None = None,
) -> Starlette:
    evidence = Evidence(store, ledger_path, read_settings, gm, hosted_ledger_path)
    auth = Auth(gm, store)
    static = {
        "app.css": ((STATIC_DIR / "app.css").read_text(), "text/css"),
        "app.js": ((STATIC_DIR / "app.js").read_text(), "text/javascript"),
        "passkeys.js": ((STATIC_DIR / "passkeys.js").read_text(), "text/javascript"),
    }

    def secure(response: Response) -> Response:
        for k, v in SECURITY_HEADERS.items():
            response.headers[k] = v
        return response

    def private(content: str, status: int = 200) -> Response:
        """A signed-in page, with what is left of the move to passkeys on top."""
        notice = auth.notice()
        if notice:
            content = content.replace("<main>", f'<main><p class="alert">{_e(notice)}</p>', 1)
        return page(content, status)

    def page(content: str, status: int = 200) -> Response:
        return secure(Response(content, status_code=status, media_type="text/html"))

    def require(request: Request, api: bool = False, touch: bool = True) -> Any:
        session = auth.session(request, touch)
        if session is None:
            if api:
                return secure(JSONResponse({"error": "authentication required"}, status_code=401))
            return secure(RedirectResponse(f"{PREFIX}/login", status_code=303))
        return session

    async def prepare() -> None:
        try:
            evidence.backfill()
            evidence.prepare_error = None
        except Exception as exc:  # noqa: BLE001 - show the page with what is recorded
            evidence.prepare_error = type(exc).__name__
        if gm.chain_check:
            import httpx

            client = http or httpx.AsyncClient()
            try:
                await evidence.chain_check(client)
            finally:
                if http is None:
                    await client.aclose()

    def login_page(message: str = "", status: int = 200) -> Response:
        token = secrets.token_urlsafe(24)
        usable = auth.passkeys is not None and bool(auth.db.credentials())
        legacy = auth.legacy_open()
        if not usable and not legacy:
            message = message or "No passkey is registered. Create a one-time link on the host."
        response = page(login_html(token, message, usable, legacy), status)
        response.set_cookie(CSRF_COOKIE, token, httponly=True, secure=True, samesite="strict",
                            path=PREFIX, max_age=900)  # fmt: skip
        return response

    def start_session(request: Request, response: Response, credential_id: str | None,
                      csrf: str | None = None) -> None:  # fmt: skip
        """A new random token at every sign-in; whatever session the browser had is ended."""
        auth.db.purge_sessions(time.time() - gm.session_s)
        token = auth.db.new_session(credential_id, auth.session(request), csrf)
        life = gm.legacy_session_s if credential_id is None else gm.session_s
        response.set_cookie(COOKIE, token, httponly=True, secure=True, samesite="strict",
                            path=PREFIX, max_age=life)  # fmt: skip

    async def login_form(request: Request) -> Response:
        if auth.session(request) is not None:
            return secure(RedirectResponse(f"{PREFIX}/", status_code=303))
        return login_page()

    async def login(request: Request) -> Response:
        """The old access secret, while it lasts."""
        source = auth.source(request)
        throttled = auth.throttled(source)
        form = await request.form()
        token = str(form.get("csrf") or "")
        cookie = request.cookies.get(CSRF_COOKIE, "")
        csrf_ok = bool(token) and hmac.compare_digest(token, cookie) and same_origin(request)
        if not csrf_ok or not auth.check_secret(str(form.get("secret") or "")):
            store.log_access("login", False, source)
            if throttled:  # slow repeated failures down; the right secret still works
                await asyncio.sleep(THROTTLE_DELAY_S)
                return login_page("Too many failed attempts. Slow down.", 429)
            return login_page("Sign-in failed.", 401)
        store.log_access("login", True, source)
        auth.db.audit("secret_login", True, source)
        response = secure(RedirectResponse(f"{PREFIX}/", status_code=303))
        response.delete_cookie(CSRF_COOKIE, path=PREFIX)
        start_session(request, response, None)
        return response

    # -- passkeys (JSON, same origin only) --

    def refuse(status: int, error: str, message: str) -> Response:
        return secure(JSONResponse({"error": error, "message": message}, status_code=status))

    async def body_of(request: Request) -> dict[str, Any] | Response:
        """The JSON body of a request our own page sent, or the refusal."""
        if auth.passkeys is None or request.headers.get("origin") != gm.origin:
            return refuse(403, "wrong_origin", f"Passkeys work only at {gm.origin}{PREFIX}/.")
        raw = b""
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_JSON:
                return refuse(413, "too_large", "Request too large.")
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return refuse(400, "invalid_json", "Invalid request.")
        return data

    async def failed(kind: str, source: str, why: str, message: str) -> Response:
        slow = auth.throttled(source)
        auth.db.audit(kind, False, source, why)
        if slow:
            await asyncio.sleep(THROTTLE_DELAY_S)
        return refuse(429 if slow else 401, "refused", message)

    def ceremony(
        kind: str, made: tuple[dict[str, Any], dict[str, Any]], source: str, grant: str | None
    ) -> Response:
        options, state = made
        token = auth.db.begin(kind, state, source, grant)
        if token is None:
            return refuse(429, "slow_down", "Too many unfinished attempts. Wait 5 minutes.")
        response = secure(JSONResponse({"publicKey": options}))
        response.set_cookie(CEREMONY_COOKIE, token, httponly=True, secure=True, samesite="strict",
                            path=PREFIX, max_age=pk.CEREMONY_S)  # fmt: skip
        return response

    async def passkey_login_options(request: Request) -> Response:
        data = await body_of(request)
        if isinstance(data, Response):
            return data
        return ceremony("login", auth.passkeys.authentication(), auth.source(request), None)

    async def passkey_login_verify(request: Request) -> Response:
        data = await body_of(request)
        if isinstance(data, Response):
            return data
        source = auth.source(request)
        try:
            state = auth.db.finish("login", request.cookies.get(CEREMONY_COOKIE, ""), None)
            cid = auth.passkeys.authenticate(state, data.get("credential"))
        except pk.Refused as exc:
            return await failed("passkey_login", source, str(exc), "Sign-in failed. Try again.")
        auth.signed_in()
        auth.db.audit("passkey_login", True, source, auth.db.credential(cid)["label"])
        csrf = secrets.token_urlsafe(24)
        response = secure(JSONResponse({"csrf": csrf}))
        start_session(request, response, cid, csrf)
        response.delete_cookie(CEREMONY_COOKIE, path=PREFIX, secure=True)
        return response

    def allowed(request: Request, need_fresh: bool = True) -> Any:
        """The session allowed to change sign-in settings, or the refusal."""
        s = auth.session(request)
        if s is None:
            return refuse(401, "signed_out", "Your session ended. Sign in again.")
        if not hmac.compare_digest(request.headers.get("x-csrf", ""), s.csrf):
            return refuse(403, "bad_csrf", "Reload the page and try again.")
        if need_fresh and not auth.fresh(s):
            return refuse(403, "fresh_sign_in_required", "Sign in with a passkey to continue.")
        return s

    def enroller(request: Request, data: dict[str, Any]) -> Any:
        """Who may register a passkey: a live one-time code, else a fresh passkey session.
        Returns what the challenge is bound to, or the refusal."""
        code = str(data.get("code") or "")
        if code:
            return pk.digest(code) if auth.db.enroll_code_ok(code) else None
        s = allowed(request)
        return s if isinstance(s, Response) else s.id_hash

    async def passkey_add_options(request: Request) -> Response:
        data = await body_of(request)
        if isinstance(data, Response):
            return data
        source, grant = auth.source(request), enroller(request, data)
        if isinstance(grant, Response):
            return grant
        if grant is None:
            return await failed("passkey_add", source, "unknown or expired link",
                                "This link was already used or has expired.")  # fmt: skip
        return ceremony("register", auth.passkeys.registration(), source, grant)

    async def passkey_add_verify(request: Request) -> Response:
        data = await body_of(request)
        if isinstance(data, Response):
            return data
        source, grant = auth.source(request), enroller(request, data)
        if isinstance(grant, Response):
            return grant
        code, label = str(data.get("code") or ""), pk.clean_label(data.get("label"))

        def spend() -> bool:
            return not code or auth.db.use_enroll_code(code)

        try:
            if grant is None:
                raise pk.Refused("unknown or expired link")
            state = auth.db.finish("register", request.cookies.get(CEREMONY_COOKIE, ""), grant)
            cid = auth.passkeys.register(state, data.get("credential"), label, spend)
        except pk.Refused as exc:
            return await failed("passkey_add", source, str(exc), "The passkey was not added.")
        auth.db.audit("passkey_add", True, source, label)
        response = secure(JSONResponse({"ok": True}))
        response.delete_cookie(CEREMONY_COOKIE, path=PREFIX, secure=True)
        if code:  # the ceremony just verified this person on this device
            start_session(request, response, cid)
        return response

    async def passkey_rename(request: Request) -> Response:
        data = await body_of(request)
        s = data if isinstance(data, Response) else allowed(request)
        if isinstance(data, Response) or isinstance(s, Response):
            return s
        label = pk.clean_label(data.get("label"))
        if not auth.db.rename_credential(str(data.get("id") or ""), label):
            return refuse(404, "not_found", "No such passkey.")
        auth.db.audit("passkey_rename", True, auth.source(request), label)
        return secure(JSONResponse({"ok": True}))

    async def passkey_remove(request: Request) -> Response:
        data = await body_of(request)
        s = data if isinstance(data, Response) else allowed(request)
        if isinstance(data, Response) or isinstance(s, Response):
            return s
        cid = str(data.get("id") or "")
        found = auth.db.credential(cid)
        if found is None:
            return refuse(404, "not_found", "No such passkey.")
        if not auth.db.remove_credential(cid):
            return refuse(409, "last_passkey", "Add another passkey before removing the last one.")
        auth.db.audit("passkey_remove", True, auth.source(request), found["label"])
        return secure(JSONResponse({"ok": True}))

    async def end_all_sessions(request: Request) -> Response:
        data = await body_of(request)
        s = data if isinstance(data, Response) else allowed(request, need_fresh=False)
        if isinstance(s, Response):
            return s
        auth.db.end_all_sessions()
        auth.db.audit("sessions_ended", True, auth.source(request))
        return secure(JSONResponse({"ok": True}))

    async def disable_legacy(request: Request) -> Response:
        data = await body_of(request)
        s = data if isinstance(data, Response) else allowed(request)
        if isinstance(s, Response):
            return s
        if not auth.backup_proven():
            return refuse(409, "no_backup", "First sign in once with each of two passkeys.")
        auth.disable_legacy()
        auth.db.audit("secret_disabled", True, auth.source(request))
        return secure(JSONResponse({"ok": True}))

    async def enroll_page(request: Request) -> Response:
        return page(enroll_html())

    async def security_page(request: Request) -> Response:
        session = require(request)
        if isinstance(session, Response):
            return session
        return private(security_html(auth, session))

    async def logout(request: Request) -> Response:
        session = require(request)
        if isinstance(session, Response):
            return session
        form = await request.form()
        if not same_origin(request) or not hmac.compare_digest(
            str(form.get("csrf") or ""), session.csrf
        ):
            return page(_page("Error", "<p>Request refused.</p>"), 403)
        store.log_access("logout", True, auth.source(request))
        response = secure(RedirectResponse(f"{PREFIX}/login", status_code=303))
        auth.db.end_session(session)
        response.delete_cookie(COOKIE, path=PREFIX, secure=True)
        return response

    async def overview(request: Request) -> Response:
        session = require(request)
        if isinstance(session, Response):
            return session
        await prepare()
        s = evidence.summary()
        return private(overview_html(s, evidence.purchases(), session.csrf))

    async def transactions(request: Request) -> Response:
        session = require(request)
        if isinstance(session, Response):
            return session
        await prepare()
        f = {k: request.query_params.get(k, "").strip()[:80] for k in FILTERS}
        seq = store.head()["seq"]
        return private(transactions_html(evidence.purchases(), f, seq, session.csrf))

    async def detail(request: Request) -> Response:
        session = require(request)
        if isinstance(session, Response):
            return session
        pid = request.path_params["pid"]
        found = next((p for p in evidence.purchases() if p["purchase_id"] == pid), None)
        if found is None:
            return page(
                _page("Not found", "<p>No such purchase.</p>", None, session.csrf), 404
            )
        seq = store.head()["seq"]
        return private(detail_html(found, evidence.timeline(pid), seq, session.csrf))

    async def reconciliation(request: Request) -> Response:
        session = require(request)
        if isinstance(session, Response):
            return session
        await prepare()
        return private(
            reconciliation_html(evidence.summary(), store.head()["seq"], session.csrf)
        )

    async def export_page(request: Request) -> Response:
        session = require(request)
        if isinstance(session, Response):
            return session
        await prepare()
        store.log_access("export_view", True, auth.source(request))
        return private(
            export_html(evidence.investor_export(), store.head()["seq"], session.csrf)
        )

    async def export_json(request: Request) -> Response:
        session = require(request, api=True)
        if isinstance(session, Response):
            return session
        await prepare()
        store.log_access("export_download", True, auth.source(request))
        response = secure(JSONResponse(evidence.investor_export()))
        response.headers["content-disposition"] = 'attachment; filename="inferrail-evidence.json"'
        return response

    async def api_health(request: Request) -> Response:
        """Operator health for post-deploy checks: no wallets, amounts or transactions."""
        session = require(request, api=True)
        if isinstance(session, Response):
            return session
        await prepare()
        s = evidence.summary()
        f = s["freshness"]
        return secure(JSONResponse({
            "release": f["release"], "recorder": f["recorder"], "storage": f["storage"],
            "head_seq": f["head_seq"], "chain_check": f["chain_check"],
            "history_verified": s["reconciliation"]["chain_verified"],
            "reconciliation_issues": len(s["reconciliation"]["issues"]),
            "backfill_error": evidence.prepare_error,
        }))  # fmt: skip

    async def api_summary(request: Request) -> Response:
        session = require(request, api=True, touch=False)  # an open tab's polling isn't use
        if isinstance(session, Response):
            return session
        head = store.head()
        return secure(JSONResponse({"head_seq": head["seq"], "last_event_at": head["at"]}))

    async def archive(request: Request) -> Response:
        if not gm.archive_token:
            return secure(JSONResponse({"detail": "Not Found"}, status_code=404))
        source = auth.source(request)
        if auth.throttled(source):
            return secure(JSONResponse({"error": "throttled"}, status_code=429))
        given = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(
            hashlib.sha256(given.encode()).digest(),
            hashlib.sha256(gm.archive_token.encode()).digest(),
        ):
            store.log_access("login", False, source)  # counts toward the same throttle
            return secure(JSONResponse({"error": "token required"}, status_code=401))
        try:
            after = max(int(request.query_params.get("after", "0")), 0)
            limit = min(max(int(request.query_params.get("limit", "1000")), 1), 5000)
        except ValueError:
            return secure(JSONResponse({"error": "invalid parameters"}, status_code=422))
        rows = store.rows("SELECT * FROM events WHERE seq > ? ORDER BY seq LIMIT ?", (after, limit))
        store.log_access("archive", True, source)
        return secure(JSONResponse({
            "head": store.head(), "events": rows,
            "next_after": rows[-1]["seq"] if rows else after,
        }))  # fmt: skip

    async def asset(request: Request) -> Response:
        name = request.path_params["name"]
        if name not in static:
            return secure(PlainTextResponse("Not Found", status_code=404))
        content, media = static[name]
        return secure(Response(content, media_type=media))

    async def not_found(request: Request) -> Response:
        return secure(PlainTextResponse("Not Found", status_code=404))

    async def missing(request: Request, exc: Exception) -> Response:
        return await not_found(request)

    app = Starlette(
        routes=[
            Route("/", overview),
            Route("/login", login_form, methods=["GET"]),
            Route("/login", login, methods=["POST"]),
            Route("/login/options", passkey_login_options, methods=["POST"]),
            Route("/login/verify", passkey_login_verify, methods=["POST"]),
            Route("/logout", logout, methods=["POST"]),
            Route("/enroll", enroll_page),
            Route("/security", security_page),
            Route("/passkeys/options", passkey_add_options, methods=["POST"]),
            Route("/passkeys/verify", passkey_add_verify, methods=["POST"]),
            Route("/passkeys/rename", passkey_rename, methods=["POST"]),
            Route("/passkeys/remove", passkey_remove, methods=["POST"]),
            Route("/sessions/end-all", end_all_sessions, methods=["POST"]),
            Route("/legacy/disable", disable_legacy, methods=["POST"]),
            Route("/transactions", transactions),
            Route("/transactions/{pid:str}", detail),
            Route("/reconciliation", reconciliation),
            Route("/export", export_page),
            Route("/export.json", export_json),
            Route("/api/summary", api_summary),
            Route("/api/health", api_health),
            Route("/api/archive", archive),
            Route("/static/{name:str}", asset),
        ],
        exception_handlers={404: missing, 405: missing},
    )
    app.state.evidence = evidence
    return app
