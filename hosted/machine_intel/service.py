"""Inferrail Machine Economy Intelligence: the Open Machine Economy Index (free) and address
economic profiles (paid).

Free, no payment, no key:
    GET /v1/index                      the latest index snapshot (JSON, CC BY 4.0)
    GET /v1/index/snapshots            every published snapshot id, newest first
    GET /v1/index/{snapshot_id}        one snapshot, unchanged since it was published
    GET /v1/schema/{name}.json         the JSON schemas of the index and of a profile

Paid per delivered profile (a Web Read task: x402 and MPP offers, prepaid credits, recovery of a
paid result without a second charge):
    GET  /v1/address/{address}[?chain=base]
    GET  /v1/address?address=0x...&chain=...
    POST /v1/address {"address": "0x...", "chain": "base", "request_id": "..."}

A profile describes one Base address as seen in call-sized x402 payments in the snapshot's 30-day
window: its role, gross and filtered activity, counterparties, persistence, concentration, and the
measurable patterns its payments match, each with its size, threshold and an ordinary explanation
it doesn't rule out. Profiles cover Base only. Paying for one works on either rail (x402 on Base,
MPP on Tempo). Addresses with no observed activity, or fewer than 3 payments, are answered free,
before any offer.

Freshness: the chain data behind a snapshot is published about 7 days late, and snapshots are
refreshed weekly, so a profile is normally 7 to 14 days behind. Every profile says how old it is,
and past MAX_AGE_DAYS nothing is sold.

Data: profiles and the index are built offline from public chain data, then uploaded as one SQLite
snapshot (POST /ops/v1/snapshot, HMAC-signed with INTEL_UPLOAD_SECRET). Serving a profile is one
indexed read: no supplier call, no per-request collection. Snapshots are append-only: a published
snapshot id can't be replaced by different content, so history is never silently rewritten. The
service never records which address was asked about outside the paid result's recovery window.
"""

from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import zlib
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

PROFILE_SCHEMA_URL = "https://tryinferrail.com/machine-economy/schema/address-profile-v2.json"
INDEX_SCHEMA_URL = "https://tryinferrail.com/machine-economy/schema/index-v3.json"
SITE_URL = "https://tryinferrail.com/machine-economy/"
METHODOLOGY_URL = "https://tryinferrail.com/machine-economy/methodology/"
# What profiles cover. Payment rails are a separate matter: x402 on Base and MPP on Tempo both work.
# Another chain is added here and in LOOKUP_SQL; a store that holds one not listed is refused.
CHAINS = ("base",)
MAX_UPLOAD_BYTES = 120 * 2**20  # a gzipped snapshot; the current one is about 30 MB
UPLOAD_SKEW_S = 600
MAX_AGE_DAYS = 21  # older than this, a profile is refused, uncharged
KEEP_STORES = 2  # profile stores kept on disk (current + previous); every index is kept
# Both key columns are constrained, so a lookup is a primary-key search, never a table scan.
LOOKUP_SQL = "SELECT chain, body FROM profiles WHERE chain IN ('base') AND address = ?"
_ADDR = re.compile(r"^0x[0-9a-f]{40}$")
_SNAPSHOT = re.compile(r"^\d{4}-\d{2}-\d{2}(?:\.\d{1,3})?$")
# Paid routes whose outcome (the response status) is counted: `address:402` is an offer,
# `address:404` a free answer, 401/422 refusals, `address:200` a delivered response. A 200 is not
# revenue: it includes recoveries of an already paid result and prepaid-credit answers.
# Settlements, revenue and MCP tool calls are in the paid task's ledger (/v1/operator/stats).
# Status and client class only; never the address.
_COUNTED = {"/v1/address": "address", "/credits/v1/address": "address_credits"}
_PATH_FORM = re.compile(r"^(?P<prefix>.*)/v1/address/(?P<addr>0x[0-9a-fA-F]{40})/?$")

DESCRIPTION = (
    "Historical payment profile of a Base address from x402 machine payments: role, gross and "
    "filtered activity, counterparties, repeat buying, concentration and measured transaction "
    "patterns, with evidence. Not real time: data runs 7 to 14 days behind. Unobserved addresses "
    "are free. Not a credit, security or sanctions verdict."
)
MPP_DESCRIPTION = (
    "Historical x402 payment profile of one Base address. Charged only when a profile "
    "is delivered; unobserved addresses are free. Data runs 7 to 14 days behind."
)
SUMMARY = "Historical profile of a Base address in x402 machine payments"
TAGS = ["wallet intelligence", "address profile", "x402 analytics", "on-chain analytics",
        "machine economy"]  # fmt: skip
MCP_TOOL = "address_intelligence"
MCP_DESCRIPTION = (
    "Historical profile of a Base address in x402 machine payments: who it pays or is paid by in "
    "number and size, gross and filtered totals, repeat and concentrated activity, and measured "
    "transaction patterns with thresholds and limits. The data runs 7 to 14 days behind, so it "
    "can't show what an address did this week. Paid per delivered profile over x402; an address "
    "with no observed activity, or fewer than 3 payments, costs nothing."
)
NOTE = (
    "Measured patterns in public on-chain payments. A matched pattern is not proof of common "
    "ownership, intent or misconduct, and can have an ordinary explanation. Settlements show that "
    "money moved, not that a service was delivered or was good. Not a credit, security, sanctions "
    "or legitimacy assessment. No attempt is made to identify the people behind an address."
)
NOT_OBSERVED = (
    "No call-sized machine payment by or to this address was observed in the snapshot window "
    "on the covered rails. That is not evidence of anything else about the address."
)

ACTOR_TYPES = ["payment_recipient", "recipient_and_payer", "recurring_payer", "occasional_payer",
               "many_seller_payer", "listed_facilitator", "unknown"]  # fmt: skip


def normalize_address(raw: str) -> str:
    a = raw.strip().lower()
    if not _ADDR.match(a):
        raise ValueError("give a 0x-prefixed 40-hex-character EVM address")
    if a == "0x" + "0" * 40:
        raise ValueError("the zero address is not profiled")
    return a


class AddressRequest(BaseModel):
    address: str = Field(
        ..., min_length=42, max_length=42,
        description="A 0x EVM address on Base, any letter case",
    )  # fmt: skip
    chain: Literal["base"] | None = Field(
        None, description="base (x402, eip155:8453), the only covered chain. Optional."
    )
    request_id: str | None = Field(
        None,
        max_length=128,
        description="Your id, echoed back. Retrying with the same address, chain and request_id "
        "within the recovery window returns the paid profile without a second charge.",
    )

    @field_validator("address")
    @classmethod
    def _address(cls, v: str) -> str:
        return normalize_address(v)


_PATTERN = {
    "type": "object",
    "properties": {
        "pattern": {"type": "string"},
        "side": {"type": "string", "enum": ["buyer", "seller"]},
        "counterparties_matched": {"type": "integer"},
        "usd_matched": {"type": "number"},
        "share_of_this_side": {"type": "number"},
        "rule": {"type": "string"},
        "could_also_be": {"type": "string"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
    },
    "required": ["pattern", "side", "share_of_this_side", "rule", "could_also_be", "confidence"],
}
OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "address": {"type": "string"},
        "chain": {"type": "string", "enum": list(CHAINS)},
        "network": {"type": "string"},
        "observed": {"type": "boolean"},
        "also_observed_on": {"type": "array", "items": {"type": "string"}},
        "classification": {
            "type": "object",
            "properties": {
                "actor_type": {"type": "string", "enum": ACTOR_TYPES},
                "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                "basis": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["actor_type", "confidence", "basis"],
        },
        "roles": {"type": "array", "items": {"type": "string"}},
        "buyer": {"type": ["object", "null"]},
        "seller": {"type": ["object", "null"]},
        "patterns": {"type": "array", "items": _PATTERN},
        "observable_reliability": {"type": "object"},
        "evidence": {"type": "object"},
        "freshness": {"type": "object"},
        "coverage": {"type": "string"},
        "methodology_version": {"type": "string"},
        "limitations": {"type": "array", "items": {"type": "string"}},
        "unknown": {"type": "array", "items": {"type": "string"}},
        "note": {"type": "string"},
        "results_sha256": {"type": "string"},
        "receipt": {"type": "object"},
    },
    "required": ["address", "chain", "observed", "classification", "roles", "patterns", "evidence",
                 "freshness", "methodology_version", "results_sha256"],  # fmt: skip
}


def _sha256(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


class SnapshotError(ValueError):
    """An uploaded snapshot was refused; the current one keeps serving."""


class Store:
    """The current profile snapshot (read-only SQLite) and every published index.

    Layout under `root`: stores/<id>.sqlite3 (the last KEEP_STORES), index/<id>.json (all, never
    replaced) and CURRENT (the id being served). Readers take a fresh connection per lookup
    under a lock-free swap of the path, so an upload never blocks or breaks a paid read."""

    def __init__(self, root: Path) -> None:
        self.root = root
        (root / "stores").mkdir(parents=True, exist_ok=True)
        (root / "index").mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._current: tuple[str, Path, dict[str, Any]] | None = None
        cur = root / "CURRENT"
        if cur.exists():
            sid = cur.read_text().strip()
            path = root / "stores" / f"{sid}.sqlite3"
            if _SNAPSHOT.match(sid) and path.exists():
                self._current = (sid, path, self._templates(path))

    @staticmethod
    def _templates(path: Path) -> dict[str, Any]:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            row = db.execute("SELECT v FROM meta WHERE k = 'templates'").fetchone()
        finally:
            db.close()
        return dict(json.loads(row[0])) if row else {}

    @property
    def snapshot_id(self) -> str | None:
        return self._current[0] if self._current else None

    def ready(self) -> bool:
        return self._current is not None

    def lookup(self, address: str) -> dict[str, dict[str, Any]]:
        """{chain: full profile} for every chain where `address` is profiled."""
        cur = self._current
        if cur is None:
            return {}
        _, path, templates = cur
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            rows = db.execute(LOOKUP_SQL, (address,)).fetchall()
        finally:
            db.close()
        return {ch: {**templates.get(ch, {}), **json.loads(zlib.decompress(body))}
                for ch, body in rows}  # fmt: skip

    def age_days(self, now: float | None = None) -> float | None:
        """Days between the end of the observed window and now; None when it can't be told."""
        if self._current is None:
            return None
        ages = []
        for shared in self._current[2].values():
            through = (shared.get("freshness") or {}).get("observed_through")
            try:
                end = datetime.fromisoformat(str(through)).timestamp()
            except ValueError:
                return None
            ages.append(((time.time() if now is None else now) - end) / 86400)
        return max(ages) if ages else None

    def index_ids(self) -> list[str]:
        return sorted((p.stem for p in (self.root / "index").glob("*.json")), reverse=True)

    def index(self, snapshot_id: str | None = None) -> bytes | None:
        sid = snapshot_id or self.snapshot_id
        if sid is None or not _SNAPSHOT.match(sid):
            return None
        p = self.root / "index" / f"{sid}.json"
        return p.read_bytes() if p.exists() else None

    def install(self, gz: bytes) -> dict[str, Any]:
        """install_file for a snapshot already in memory (the publisher's tests, small files)."""
        with tempfile.NamedTemporaryFile(dir=self.root, suffix=".gz", delete=False) as f:
            f.write(gz)
        try:
            return self.install_file(Path(f.name))
        finally:
            Path(f.name).unlink(missing_ok=True)

    def install_file(self, gz_path: Path) -> dict[str, Any]:
        """Validate and publish an uploaded snapshot (gzip of the builder's SQLite file). It is
        decompressed in chunks straight to disk, so installing never holds the file in memory."""
        with tempfile.NamedTemporaryFile(dir=self.root / "stores", suffix=".part",
                                         delete=False) as f:  # fmt: skip
            tmp = Path(f.name)
            try:
                with gzip.open(gz_path, "rb") as src:
                    shutil.copyfileobj(src, f, 1 << 20)
            except (OSError, EOFError) as exc:
                f.close()
                tmp.unlink(missing_ok=True)
                raise SnapshotError("not_gzip") from exc
        try:
            db = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
            try:
                meta = dict(db.execute("SELECT k, v FROM meta").fetchall())
                count = db.execute("SELECT count(*) FROM profiles").fetchone()[0]
                bad = db.execute(
                    "SELECT count(*) FROM profiles WHERE chain NOT IN ('base') "
                    "OR length(address) != 42"
                ).fetchone()[0]
                check = db.execute("PRAGMA quick_check").fetchone()[0]
            finally:
                db.close()
        except sqlite3.Error as exc:
            tmp.unlink(missing_ok=True)
            raise SnapshotError("not_a_snapshot") from exc
        try:
            sid = meta.get("snapshot_id", "")
            if not _SNAPSHOT.match(sid):
                raise SnapshotError("bad_snapshot_id")
            if check != "ok" or bad or count < 1:
                raise SnapshotError("snapshot_failed_checks")
            index = json.loads(meta["index"])
            templates = json.loads(meta["templates"])
            if index.get("snapshot_id") != sid or not set(templates) <= set(CHAINS):
                raise SnapshotError("snapshot_inconsistent")
            body = (json.dumps(index, indent=1) + "\n").encode()
        except (KeyError, ValueError, TypeError) as exc:
            tmp.unlink(missing_ok=True)
            if isinstance(exc, SnapshotError):
                raise
            raise SnapshotError("snapshot_inconsistent") from exc
        except SnapshotError:
            tmp.unlink(missing_ok=True)
            raise
        idx = self.root / "index" / f"{sid}.json"
        with self._lock:
            if idx.exists() and idx.read_bytes() != body:
                tmp.unlink(missing_ok=True)
                raise SnapshotError("snapshot_id_already_published")  # history is append-only
            final = self.root / "stores" / f"{sid}.sqlite3"
            os.replace(tmp, final)
            if not idx.exists():
                idx.write_bytes(body)
            newest = max(self.index_ids()) if self.index_ids() else sid
            if self._current is None or sid >= newest:
                (self.root / "CURRENT.part").write_text(sid)
                os.replace(self.root / "CURRENT.part", self.root / "CURRENT")
                self._current = (sid, final, templates)
            stores = sorted((self.root / "stores").glob("*.sqlite3"), reverse=True)
            for old in stores[KEEP_STORES:]:
                if self._current and old != self._current[1]:
                    old.unlink(missing_ok=True)
        return {"snapshot_id": sid, "profiles": count, "serving": self.snapshot_id,
                "index_sha256": hashlib.sha256(body).hexdigest()}


def verify_upload(secret: bytes, timestamp: str, signature: str, body: bytes,
                  now: float | None = None) -> bool:  # fmt: skip
    """HMAC-SHA256(secret, "<unix ts>.<sha256(body) hex>"), within UPLOAD_SKEW_S of now."""
    return verify_digest(secret, timestamp, signature, hashlib.sha256(body).hexdigest(), now)


def verify_digest(secret: bytes, timestamp: str, signature: str, digest: str,
                  now: float | None = None) -> bool:  # fmt: skip
    """verify_upload, given the body's sha256 hex digest (the body itself may be on disk)."""
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return False
    if abs((now or time.time()) - ts) > UPLOAD_SKEW_S:
        return False
    expected = hmac.new(secret, f"{ts}.{digest}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature or "")


def sign_upload(secret: bytes, body: bytes, ts: int | None = None) -> tuple[str, str]:
    """(timestamp, signature) headers for an upload; used by the publisher and the tests."""
    t = int(time.time() if ts is None else ts)
    digest = hashlib.sha256(body).hexdigest()
    return str(t), hmac.new(secret, f"{t}.{digest}".encode(), hashlib.sha256).hexdigest()


def choose(profiles: dict[str, dict[str, Any]], chain: str | None) -> dict[str, Any] | None:
    """The profile to sell: the requested chain's, else the chain with the most activity."""
    if chain is not None:
        return profiles.get(chain)
    if not profiles:
        return None

    def activity(p: dict[str, Any]) -> float:
        return sum(float((p.get(r) or {}).get("gross_usd") or 0) for r in ("buyer", "seller"))

    return max(profiles.values(), key=lambda p: (activity(p), p.get("chain") == "base"))


def intel_task(service: Any, secret: bytes, store: Store) -> Any:
    """The address-profile task for `service.create_app` (`service` is the loaded Web Read
    module). `secret` keys the retry identity."""
    if len(secret) < 16:
        raise ValueError("intel_retry_secret_too_short")

    def idem(body: AddressRequest) -> str:
        message = json.dumps([body.address, body.chain or "", body.request_id or ""]).encode()
        return hmac.new(secret, message, hashlib.sha256).hexdigest()

    def refusal(body: AddressRequest) -> tuple[int, dict[str, Any]] | None:
        if not store.ready():
            return 503, {"error": "intelligence_unavailable", "charged": False,
                         "detail": "no snapshot is loaded yet; try later"}  # fmt: skip
        age = store.age_days()
        if age is None or age > MAX_AGE_DAYS:  # unknown age counts as too old
            return 503, {
                "error": "snapshot_too_old", "charged": False,
                "age_days": None if age is None else round(age, 1),
                "max_age_days": MAX_AGE_DAYS, "snapshot_id": store.snapshot_id,
            }  # fmt: skip
        found = store.lookup(body.address)
        chosen = choose(found, body.chain)
        if chosen is not None and chosen["classification"]["actor_type"] == "unknown":
            return 404, {
                "error": "insufficient_evidence", "charged": False, "address": body.address,
                "chain": chosen["chain"], "observed": True, "snapshot_id": store.snapshot_id,
                "detail": "fewer than 3 counted payments: too little to profile. Not a warning.",
                "data_age_days": round(age, 1),
            }  # fmt: skip
        if chosen is None:
            return 404, {
                "error": "not_observed", "charged": False, "address": body.address,
                "chain": body.chain, "also_observed_on": sorted(found),
                "observed": False, "detail": NOT_OBSERVED, "snapshot_id": store.snapshot_id,
                "coverage": SITE_URL, "data_age_days": round(age, 1),
            }  # fmt: skip
        return None

    async def preflight(body: AddressRequest) -> tuple[int, dict[str, Any]] | None:
        # Before any snapshot is loaded the offer is still made (catalog validators and the
        # pre-deploy check must see a 402); a paid request then gets an uncharged 503.
        return refusal(body) if store.ready() else None

    async def deliver(
        body: AddressRequest, event: Callable[[str, str], None]
    ) -> tuple[int, dict[str, Any]]:
        refused = refusal(body)  # a paid request bypasses the preflight: check again, uncharged
        if refused is not None:
            event("refused", str(refused[1]["error"]))
            return refused
        found = store.lookup(body.address)
        p = choose(found, body.chain)
        assert p is not None
        p = {**p, "also_observed_on": sorted(set(found) - {p["chain"]}), "note": NOTE}
        age = store.age_days()
        p["freshness"] = {**p["freshness"], "age_days": None if age is None else int(age),
                          "expected_lag": "7 to 14 days"}  # fmt: skip
        p["results_sha256"] = _sha256({k: v for k, v in p.items() if k != "note"})
        return 200, p

    def example(price_usd: str) -> dict[str, Any]:
        row: dict[str, Any] = {
            "address": "0x1234567890abcdef1234567890abcdef12345678", "chain": "base",
            "network": "eip155:8453", "observed": True, "also_observed_on": [],
            "classification": {"actor_type": "recurring_payer", "confidence": "high",
                               "basis": ["illustrative example: at least half its spend went to "
                                         "sellers it paid on 3+ days over 7+ days"]},
            "roles": ["buyer"],
            "buyer": {"payments": 400, "gross_usd": 12.5, "moderate_usd": 12.5,
                      "conservative_usd": 12.5, "counterparties": 8, "active_days": 15,
                      "top_counterparty_share": 0.6,
                      "counterparty_categories": [{"category": "10_or_more_payers",
                                                   "sellers": 8, "usd": 12.5}]},
            "seller": None, "patterns": [],
            "observable_reliability": {"status": "unknown"},
            "evidence": {"rail": "x402 on Base",
                         "window": {"start": "2026-10-31T00:00:00Z",
                                    "end": "2026-11-30T00:00:00Z"}},
            "freshness": {"snapshot_id": "2026-11-30",
                          "observed_through": "2026-11-30T00:00:00Z", "age_days": 9,
                          "expected_lag": "7 to 14 days"},
            "methodology_version": "3.0.0",
        }  # fmt: skip
        return {**row, "note": NOTE, "results_sha256": _sha256(row),
                "receipt": {"payment_ref": "0xpayer:0xnonce", "price_usd": price_usd}}  # fmt: skip

    def guide(settings: Any) -> str:
        base = settings.resource_url
        return (
            "# Inferrail Machine Economy Intelligence\n\n"
            f"> {DESCRIPTION}\n\n"
            "## Free: the Open Machine Economy Index\n"
            f"GET {base.rsplit('/v1/', 1)[0]}/v1/index returns the latest aggregate index of "
            "observable machine-payment activity (x402 on Base, MPP on Tempo): gross, moderately "
            "and conservatively filtered USD, scenarios, rails, participants, a daily series and "
            "limitations. Historical: data runs 7 to 14 days behind. Snapshots: "
            f"{base.rsplit('/v1/', 1)[0]}/v1/index/snapshots. Methodology: {METHODOLOGY_URL}\n\n"
            "## Paid: one address's economic profile\n"
            f"GET {base}/0x... (or GET {base}?address=0x...&chain=base, or POST {base} with "
            '{"address": "0x...", "chain": "base", "request_id": "..."}).\n'
            f"Price: ${settings.price_usd} per delivered profile. The first response is HTTP 402.\n"
            "An address with no observed machine-payment activity (not_observed) or fewer than 3 "
            "payments (insufficient_evidence) gets HTTP 404 before any offer: nothing to pay.\n"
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
            + "HTTP 200 = profile delivered and paid. classification.actor_type is one of "
            + ", ".join(ACTOR_TYPES)
            + "; confidence is high, medium or low, with its basis. unknown means too few "
            "payments, not a warning; it is answered free. patterns[] lists each measured "
            "transaction pattern with its size, rule and an ordinary explanation it does not rule "
            "out. 404 not_observed, 404 insufficient_evidence, 422 invalid address and 503 (no "
            "snapshot loaded, or older than "
            f"{MAX_AGE_DAYS} days) are not charged.\n"
            f"{NOTE}\n"
            f"Lost the response? Send the same request and request_id again within "
            f"{settings.recovery_s // 60} minutes from the same wallet: no second charge.\n"
            + (
                f"Also an MCP tool: {base.rsplit('/v1/', 1)[0]}/mcp/ (MCP streamable HTTP) has "
                f"the tool {MCP_TOOL}(address, chain?, request_id?). Call it unpaid to get the "
                'x402 PaymentRequired; pay by repeating the call with _meta["x402/payment"].\n'
                if getattr(settings, "mcp", False)
                else ""
            )
        )

    return service.Task(
        result_noun="address profile",
        credits_ref="address-intel",
        path="/v1/address",
        request_model=AddressRequest,
        service_name="Inferrail Address Intelligence",
        listing_name="x402 wallet economic profile",
        description=DESCRIPTION,
        mpp_description=MPP_DESCRIPTION,
        tags=["wallet-intelligence", "address-profile", "x402-analytics", "onchain"],
        input_example={"address": "0x1234567890abcdef1234567890abcdef12345678", "chain": "base"},
        output_example=example,
        output_schema=OUTPUT_SCHEMA,
        idem=idem,
        deliver=deliver,
        ledger_fields=lambda row: (None, None, len(json.dumps(row).encode()), 0,
                                   row["results_sha256"]),  # fmt: skip
        guide=guide,
        preflight=preflight,
        credits_per_result=None,  # set from the price by the host (cohost.intel_from_env)
        mcp_tool=MCP_TOOL,
        mcp_title="Inferrail Address Intelligence",
        mcp_server_name="inferrail-address-intelligence",
        mcp_description=MCP_DESCRIPTION,
    )


class _Usage:
    """Counts of requests by route, client class and UTC day. No IPs, no addresses, no
    payloads: enough to see whether machines use the free index, and how paid-route requests end
    (offer, free answer, refusal or delivery)."""

    def __init__(self, path: Path) -> None:
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute("CREATE TABLE IF NOT EXISTS usage (day TEXT, route TEXT, client TEXT, "
                         "n INTEGER, PRIMARY KEY (day, route, client))")  # fmt: skip
        self._lock = threading.Lock()

    def count(self, route: str, client: str) -> None:
        day = time.strftime("%Y-%m-%d", time.gmtime())
        try:
            with self._lock:
                self._db.execute(
                    "INSERT INTO usage VALUES (?, ?, ?, 1) ON CONFLICT(day, route, client) "
                    "DO UPDATE SET n = n + 1", (day, route, client))  # fmt: skip
        except sqlite3.Error:
            pass  # counting never fails a request

    def rows(self, days: int = 30) -> list[dict[str, Any]]:
        since = time.strftime("%Y-%m-%d", time.gmtime(time.time() - days * 86400))
        with self._lock:
            got = self._db.execute(
                "SELECT day, route, client, n FROM usage WHERE day >= ? "
                "ORDER BY day, route, client",
                (since,),
            ).fetchall()
        return [{"day": d, "route": r, "client": c, "n": n} for d, r, c, n in got]


def client_class(user_agent: str | None) -> str:
    ua = (user_agent or "").lower()
    if not ua:
        return "none"
    if "inferrail-probe" in ua:
        return "internal"  # our own checks (client packages like langchain-inferrail differ)
    if any(k in ua for k in ("googlebot", "bingbot", "gptbot", "claudebot", "perplexitybot",
                             "ccbot", "bytespider", "applebot", "duckduckbot", "crawler",
                             "spider", "bot/")):  # fmt: skip
        return "crawler"
    if any(k in ua for k in ("mozilla/", "safari", "chrome/")):
        return "browser"
    if any(k in ua for k in ("python", "httpx", "aiohttp", "node", "axios", "undici", "curl",
                             "wget", "go-http", "okhttp", "java/", "x402", "mcp", "agent",
                             "claude", "openai", "langchain")):  # fmt: skip
        return "programmatic"
    return "other"


def intel_app(task_app: Any | None, store: Store, upload_secret: bytes | None,
              mount_prefix: str, schemas: dict[str, bytes], usage: _Usage,
              operator_token: str | None = None) -> Any:  # fmt: skip
    """The ASGI app mounted at `mount_prefix`: free index routes and the snapshot upload, then the
    paid task app (None: index only). The path form /v1/address/0x... is rewritten to the query
    form the payment gate prices, so both spellings are one product."""
    from starlette.responses import JSONResponse, Response

    def cors(resp: Any) -> Any:
        resp.headers["access-control-allow-origin"] = "*"
        resp.headers["cache-control"] = "public, max-age=300"
        return resp

    def json_bytes(body: bytes, status: int = 200) -> Any:
        return cors(Response(body, status_code=status, media_type="application/json"))

    async def body_to_file(receive: Any, limit: int) -> tuple[Path, str] | None:
        """The request body streamed to a temporary file under the store, and its sha256; None
        (file removed) past `limit` bytes. An upload is never held in memory."""
        digest = hashlib.sha256()
        size = 0
        with tempfile.NamedTemporaryFile(dir=store.root, suffix=".upload", delete=False) as f:
            path = Path(f.name)
            while True:
                msg = await receive()
                chunk = msg.get("body", b"")
                size += len(chunk)
                if size > limit:
                    f.close()
                    path.unlink(missing_ok=True)
                    return None
                digest.update(chunk)
                f.write(chunk)
                if not msg.get("more_body"):
                    return path, digest.hexdigest()

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            if task_app is not None:
                await task_app(scope, receive, send)
            return
        path: str = scope["path"]
        rel = path[len(mount_prefix):] if path.startswith(mount_prefix) else path
        method = scope["method"]
        headers = {k.decode().lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        client = client_class(headers.get("user-agent"))
        resp: Any = None
        if method in ("GET", "HEAD") and rel in ("/v1/index", "/v1/index/"):
            usage.count("index", client)
            body = store.index()
            resp = json_bytes(body) if body else cors(JSONResponse(
                {"error": "no_snapshot_yet", "site": SITE_URL}, status_code=503))  # fmt: skip
        elif method in ("GET", "HEAD") and rel == "/v1/index/snapshots":
            usage.count("snapshots", client)
            ids = store.index_ids()
            base = f"{mount_prefix}/v1/index/"
            resp = cors(JSONResponse({"latest": store.snapshot_id, "snapshots": [
                {"snapshot_id": i, "path": base + i} for i in ids]}))  # fmt: skip
        elif method in ("GET", "HEAD") and rel.startswith("/v1/index/"):
            usage.count("snapshot", client)
            body = store.index(rel.removeprefix("/v1/index/").removesuffix(".json"))
            resp = json_bytes(body) if body else cors(JSONResponse(
                {"error": "unknown_snapshot"}, status_code=404))  # fmt: skip
        elif method in ("GET", "HEAD") and rel.startswith("/v1/schema/"):
            name = rel.removeprefix("/v1/schema/")
            resp = json_bytes(schemas[name]) if name in schemas else JSONResponse(
                {"error": "unknown_schema"}, status_code=404)  # fmt: skip
        elif method == "GET" and rel == "/ops/v1/usage":
            auth = headers.get("authorization", "")
            if not operator_token or not hmac.compare_digest(auth, f"Bearer {operator_token}"):
                resp = JSONResponse({"error": "unauthorized"}, status_code=401)
            else:
                resp = JSONResponse({"usage": usage.rows(), "snapshot_id": store.snapshot_id})
        elif rel == "/ops/v1/snapshot":
            if method != "POST" or upload_secret is None:
                resp = JSONResponse({"error": "not_found"}, status_code=404)
            else:
                ts = headers.get("x-intel-timestamp", "")
                sig = headers.get("x-intel-signature", "")
                # A stale or missing timestamp is refused before the body is read at all.
                fresh = ts.isdigit() and abs(time.time() - int(ts)) <= UPLOAD_SKEW_S
                got = await body_to_file(receive, MAX_UPLOAD_BYTES) if fresh else None
                if not fresh:
                    resp = JSONResponse({"error": "unauthorized"}, status_code=401)
                elif got is None:
                    resp = JSONResponse({"error": "too_large"}, status_code=413)
                else:
                    upload, digest = got
                    try:
                        if not verify_digest(upload_secret, ts, sig, digest):
                            resp = JSONResponse({"error": "unauthorized"}, status_code=401)
                        else:
                            import anyio

                            # Off the event loop: paid requests keep being served meanwhile.
                            info = await anyio.to_thread.run_sync(store.install_file, upload)
                            resp = JSONResponse(info)
                    except SnapshotError as exc:
                        code = str(exc)
                        status = 409 if code == "snapshot_id_already_published" else 422
                        resp = JSONResponse({"error": code}, status_code=status)
                    finally:
                        upload.unlink(missing_ok=True)
        if resp is not None:
            await resp(scope, receive, send)
            return
        if task_app is None:
            await JSONResponse({"error": "not_found", "index": f"{mount_prefix}/v1/index"},
                               status_code=404)(scope, receive, send)  # fmt: skip
            return
        m = _PATH_FORM.match(path)
        if m and method in ("GET", "HEAD"):
            usage.count("address_path_form", client)
            qs = scope.get("query_string", b"").decode("latin-1")
            query = f"address={m['addr'].lower()}" + (f"&{qs}" if qs else "")
            new_path = f"{m['prefix']}/v1/address"
            scope = {**scope, "path": new_path, "raw_path": new_path.encode(),
                     "query_string": query.encode()}  # fmt: skip
        sp: str = scope["path"]
        counted = _COUNTED.get(sp[len(mount_prefix):] if sp.startswith(mount_prefix) else sp)
        if counted is None:
            await task_app(scope, receive, send)
            return
        status = 0

        async def watch(message: Any) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await task_app(scope, receive, watch)
        finally:
            usage.count(f"{counted}:{status or 'error'}", client)

    from types import SimpleNamespace

    # The host and the pre-deploy check read the paid task (and its MCP server) from app.state.
    app.state = task_app.state if task_app is not None else SimpleNamespace(task=None, mcp=None)  # type: ignore[attr-defined]
    return app
