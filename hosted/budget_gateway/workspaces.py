"""Workspaces, governed-run metering and the credit ledger for Inferrail Hosted.

One SQLite file holds every workspace's *billing* state. Each workspace's receipts and budgets
live in their own files (see `service.py`).

**What is billed.** A *governed run* is a distinct work id in a UTC month. It becomes billable
only when at least one of its calls is answered by the provider. While its first calls are in
flight, the run *holds* one unit (a free-allowance slot, or one prepaid credit past the
allowance), so concurrent new runs can't overspend. If every call of the run fails or is refused
by its own budget before the provider answers, the hold is released and the run costs nothing.
Later calls in a billed run cost nothing more.

**Financial states (auditable; each has a test):**

| Table | State | Meaning |
|---|---|---|
| `governed_runs` | `held` | A unit reserved by in-flight calls (`inflight` > 0) |
| `governed_runs` | `billed` | At least one answered call. Permanent for the month |
| `pending_purchases` | `pending` | x402 payment seen by the handler, not yet confirmed |
| `pending_purchases` | `settled` / `failed` | Decided by the settle hook or by the chain |
| `credit_grants` | — | Credits from one confirmed payment. `UNIQUE(source, ref)`: never twice |
| `credit_reversals` | — | Refunded credits for one grant. Monotonic: a replay is a no-op |
| `credit_disputes` | — | Card disputes. Open or lost ones withhold the disputed credits |
| `refund_proofs` | — | A verified on-chain refund transfer. One tx backs one refund |
| `usage_events` | — | Payload-free daily counters: refusals, payment challenges |
| `credit_spends` | `held` / `billed` | Credits for a Web Read result: held, billed on delivery |

Balance = grants − reversals − (held + billed runs that needed a credit)
− (held + billed spends). A refund can make the
balance negative. Paid runs are then refused until it is topped up, so a customer can never
spend credits they don't have.

Workspace API keys are stored only as SHA-256 hashes. Provider keys never reach this module.
"""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

KEY_PREFIX = "irw_"

SCHEMA = """
CREATE TABLE IF NOT EXISTS workspaces (
  workspace_id TEXT PRIMARY KEY,
  key_hash TEXT NOT NULL UNIQUE,
  created_at INTEGER NOT NULL,
  disabled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS governed_runs (
  workspace_id TEXT NOT NULL,
  month TEXT NOT NULL,
  work_id TEXT NOT NULL,
  first_seen INTEGER NOT NULL,
  paid INTEGER NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('held', 'billed')),
  inflight INTEGER NOT NULL,
  PRIMARY KEY (workspace_id, month, work_id)
);
CREATE TABLE IF NOT EXISTS credit_grants (
  source TEXT NOT NULL,
  ref TEXT NOT NULL,
  workspace_id TEXT NOT NULL,
  runs INTEGER NOT NULL CHECK (runs > 0),
  amount_usd_cents INTEGER NOT NULL,
  external_id TEXT,
  granted_at INTEGER NOT NULL,
  PRIMARY KEY (source, ref)
);
CREATE INDEX IF NOT EXISTS credit_grants_external ON credit_grants(source, external_id);
CREATE TABLE IF NOT EXISTS credit_reversals (
  source TEXT NOT NULL,
  ref TEXT NOT NULL,
  workspace_id TEXT NOT NULL,
  runs INTEGER NOT NULL CHECK (runs >= 0),
  amount_usd_cents INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (source, ref)
);
CREATE TABLE IF NOT EXISTS credit_disputes (
  dispute_id TEXT PRIMARY KEY,
  source TEXT NOT NULL,
  external_id TEXT NOT NULL,
  amount_usd_cents INTEGER NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('open', 'lost', 'won', 'clear')),
  event_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS credit_disputes_external ON credit_disputes(source, external_id);
CREATE TABLE IF NOT EXISTS wallet_workspaces (
  address TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL UNIQUE,
  created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS siwx_nonces (
  nonce TEXT PRIMARY KEY,
  used_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS purchase_bonuses (
  source TEXT NOT NULL,
  ref TEXT NOT NULL,
  runs INTEGER NOT NULL CHECK (runs > 0),
  PRIMARY KEY (source, ref)
);
CREATE TABLE IF NOT EXISTS pending_purchases (
  source TEXT NOT NULL,
  ref TEXT NOT NULL,
  workspace_id TEXT NOT NULL,
  runs INTEGER NOT NULL,
  amount_usd_cents INTEGER NOT NULL,
  authorizer TEXT NOT NULL,
  nonce TEXT NOT NULL,
  valid_before INTEGER NOT NULL,
  created_at INTEGER NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('pending', 'settled', 'failed')),
  PRIMARY KEY (source, ref)
);
CREATE TABLE IF NOT EXISTS refund_proofs (
  tx_hash TEXT PRIMARY KEY,
  source TEXT NOT NULL,
  ref TEXT NOT NULL,
  amount_usd_cents INTEGER NOT NULL CHECK (amount_usd_cents > 0),
  verified_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS usage_events (
  workspace_id TEXT NOT NULL,
  day TEXT NOT NULL,
  kind TEXT NOT NULL,
  count INTEGER NOT NULL,
  PRIMARY KEY (workspace_id, day, kind)
);
CREATE TABLE IF NOT EXISTS credit_spends (
  ref TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL,
  units INTEGER NOT NULL CHECK (units > 0),
  state TEXT NOT NULL CHECK (state IN ('held', 'billed')),
  at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS credit_spends_workspace ON credit_spends(workspace_id);
"""


def month_of(ts: float) -> str:
    return time.strftime("%Y-%m", time.gmtime(ts))


def hash_key(api_key: str) -> str:
    return hashlib.sha256(api_key.encode()).hexdigest()


@dataclass(frozen=True)
class Admission:
    admitted: bool
    month: str
    paid: bool
    month_runs: int
    credits_remaining: int


@dataclass(frozen=True)
class Usage:
    month: str
    month_runs: int
    billed_runs: int
    free_runs_per_month: int
    free_runs_remaining: int
    credits_remaining: int


class WorkspaceLedger:
    def __init__(self, path: Path, *, free_runs_per_month: int) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(
            str(path), isolation_level=None, check_same_thread=False, timeout=30
        )
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.executescript(SCHEMA)
        self._lock = threading.RLock()
        self.free_runs_per_month = free_runs_per_month

    def _tx(self) -> _Tx:
        return _Tx(self)

    # -- workspaces ---------------------------------------------------------------------------

    def create_workspace(self) -> tuple[str, str]:
        """Return (workspace_id, api_key). The key is shown once and stored only as a hash."""
        workspace_id = "ws_" + secrets.token_hex(10)
        api_key = KEY_PREFIX + secrets.token_urlsafe(32)
        with self._lock:
            self._db.execute(
                "INSERT INTO workspaces VALUES (?,?,?,0)",
                (workspace_id, hash_key(api_key), int(time.time())),
            )
        return workspace_id, api_key

    def _read(self, sql: str, params: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
        """Reads share the writers' lock: one sqlite3 connection must never be used by two
        threads at once."""
        with self._lock:
            return list(self._db.execute(sql, params).fetchall())

    def authenticate(self, api_key: str) -> str | None:
        if not api_key.startswith(KEY_PREFIX):
            return None
        rows = self._read(
            "SELECT workspace_id FROM workspaces WHERE key_hash=? AND disabled=0",
            (hash_key(api_key),),
        )
        return str(rows[0][0]) if rows else None

    # -- wallet-bound workspaces (keyless credit purchases) -----------------------------------

    def wallet_workspace(self, address: str) -> str | None:
        """The workspace a wallet bought credits into without a key, if any. Only workspaces
        created that way are bound: credits a wallet paid into someone's keyed workspace never
        make that workspace the wallet's."""
        rows = self._read(
            "SELECT workspace_id FROM wallet_workspaces WHERE address=?", (address.lower(),)
        )
        return str(rows[0][0]) if rows else None

    def wallet_workspace_for_purchase(self, address: str) -> tuple[str, str | None]:
        """(workspace, key to hand over or None) for a keyless purchase by `address`, whose
        signature the facilitator has verified. Atomic get-or-create. A key is issued when the
        workspace is new, or when it has no credits and no purchase still pending (its only
        purchases failed, so no answer ever showed a working key). Otherwise the key isn't
        changed here, so a key already handed over (or about to be, by a purchase still
        settling) keeps working: the owner recovers a lost one by signing in with the
        wallet."""
        addr = address.lower()
        with self._tx():
            row = self._db.execute(
                "SELECT workspace_id FROM wallet_workspaces WHERE address=?", (addr,)
            ).fetchone()
            if row is None:
                workspace_id = "ws_" + secrets.token_hex(10)
                api_key = KEY_PREFIX + secrets.token_urlsafe(32)
                now = int(time.time())
                self._db.execute(
                    "INSERT INTO workspaces VALUES (?,?,?,0)",
                    (workspace_id, hash_key(api_key), now),
                )
                self._db.execute(
                    "INSERT INTO wallet_workspaces VALUES (?,?,?)", (addr, workspace_id, now)
                )
                return workspace_id, api_key
            workspace_id = str(row[0])
            keyed = self._db.execute(
                "SELECT 1 FROM credit_grants WHERE workspace_id=? UNION ALL "
                "SELECT 1 FROM pending_purchases WHERE workspace_id=? AND state='pending' LIMIT 1",
                (workspace_id, workspace_id),
            ).fetchone()
            if keyed:
                return workspace_id, None
            api_key = KEY_PREFIX + secrets.token_urlsafe(32)
            self._db.execute(
                "UPDATE workspaces SET key_hash=? WHERE workspace_id=?",
                (hash_key(api_key), workspace_id),
            )
            return workspace_id, api_key

    def count_wallet_workspaces(self) -> int:
        return int(self._read("SELECT COUNT(*) FROM wallet_workspaces")[0][0])  # type: ignore[call-overload]

    def rotate_key(self, workspace_id: str) -> str:
        """A new key for the workspace; the old one stops working. Shown once."""
        api_key = KEY_PREFIX + secrets.token_urlsafe(32)
        with self._tx():
            self._db.execute(
                "UPDATE workspaces SET key_hash=? WHERE workspace_id=?",
                (hash_key(api_key), workspace_id),
            )
        return api_key

    def use_nonce(self, nonce: str, now: float | None = None) -> bool:
        """Mark a sign-in nonce used. False if it was used before (a replay). Nonces older than
        a day are forgotten: sign-in messages expire long before that."""
        t = int(time.time() if now is None else now)
        with self._tx():
            self._db.execute("DELETE FROM siwx_nonces WHERE used_at < ?", (t - 86_400,))
            cur = self._db.execute("INSERT OR IGNORE INTO siwx_nonces VALUES (?,?)", (nonce, t))
            return cur.rowcount == 1

    def claim_payment(
        self, ref: str, use: str, valid_before: int, *, hand_over: bool = False
    ) -> bool:
        """Decide once what a signed payment is for: `settle` (it is submitted) or `credits:...`
        (it only shows whose credits to use for one request). True when `use` may go ahead: the
        first claim, or the same one again.

        A settled payment's signature is public on the chain, so it must never identify a wallet
        afterwards; and one the buyer was told isn't submitted must never settle. `hand_over`: the
        request holding the claim found no credits to use after all, and may settle instead. Kept
        until the authorization expires."""
        now = int(time.time())
        keep = max(now, min(int(valid_before), now + 10 * 365 * 86_400))
        base = f"pay:{ref}"
        with self._tx():
            self._db.execute("DELETE FROM siwx_nonces WHERE used_at < ?", (now - 86_400,))

            def add(name: str) -> bool:
                sql = "INSERT OR IGNORE INTO siwx_nonces VALUES (?,?)"
                return bool(self._db.execute(sql, (name, keep)).rowcount == 1)

            def has(name: str) -> bool:
                sql = "SELECT 1 FROM siwx_nonces WHERE nonce=?"
                return self._db.execute(sql, (name,)).fetchone() is not None

            if add(base):
                return add(f"{base}:{use}")
            if use == "settle":
                return has(f"{base}:settle") or (hand_over and add(f"{base}:settle"))
            return has(f"{base}:{use}") and not has(f"{base}:settle")

    def count_workspaces(self) -> int:
        return int(self._read("SELECT COUNT(*) FROM workspaces")[0][0])  # type: ignore[call-overload]

    # -- metering -----------------------------------------------------------------------------

    def _credits_remaining(self, workspace_id: str) -> int:
        granted = self._db.execute(
            "SELECT COALESCE(SUM(runs),0) FROM credit_grants WHERE workspace_id=?",
            (workspace_id,),
        ).fetchone()[0]
        reversed_ = self._db.execute(
            "SELECT COALESCE(SUM(runs),0) FROM credit_reversals WHERE workspace_id=?",
            (workspace_id,),
        ).fetchone()[0]
        consumed = self._db.execute(
            "SELECT COUNT(*) FROM governed_runs WHERE workspace_id=? AND paid=1", (workspace_id,)
        ).fetchone()[0]
        spent = self._db.execute(
            "SELECT COALESCE(SUM(units),0) FROM credit_spends WHERE workspace_id=?",
            (workspace_id,),
        ).fetchone()[0]
        disputed = sum(line[3] for line in self._dispute_lines(workspace_id))
        return int(granted - reversed_ - consumed - spent) - disputed

    def _dispute_lines(
        self, workspace_id: str | None = None, states: Collection[str] = ("open", "lost")
    ) -> list[tuple[str, str, str, int, int]]:
        """(source, ref, workspace_id, runs, cents) withheld by card disputes in `states`: the
        disputed share of each purchase and of its bonus, never more than refunds left of it.
        Derived on every read, so a dispute that arrives before its purchase still counts."""
        marks = ",".join("?" * len(states))
        rows = self._db.execute(
            "SELECT g.source, g.ref, g.workspace_id, g.runs, g.amount_usd_cents, "
            "SUM(d.amount_usd_cents) FROM credit_disputes d JOIN credit_grants g "
            "ON g.source=d.source AND g.external_id=d.external_id "
            f"WHERE d.state IN ({marks}) AND (? IS NULL OR g.workspace_id=?) "  # noqa: S608
            "GROUP BY g.source, g.ref",
            (*states, workspace_id, workspace_id),
        ).fetchall()
        out: list[tuple[str, str, str, int, int]] = []
        for source, ref, ws, runs, paid, disputed in rows:
            cents = min(int(disputed), int(paid))
            bonus = self._db.execute(
                "SELECT runs FROM credit_grants WHERE source=? AND ref=?", (f"{source}_bonus", ref)
            ).fetchone()
            lines = [(source, int(runs), cents)]
            if bonus is not None:
                lines.append((f"{source}_bonus", int(bonus[0]), 0))
            for name, granted, line_cents in lines:
                back = self._db.execute(
                    "SELECT runs, amount_usd_cents FROM credit_reversals WHERE source=? AND ref=?",
                    (name, ref),
                ).fetchone() or (0, 0)
                # Rounded up: a partly disputed credit is withheld.
                share = -(-granted * cents // max(int(paid), 1))
                out.append((name, ref, ws, min(share, granted - int(back[0])),
                            min(line_cents, max(int(paid) - int(back[1]), 0))))  # fmt: skip
        return out

    def record_dispute(
        self, source: str, dispute_id: str, external_id: str, cents: int, state: str, at: int
    ) -> bool:
        """Record a card dispute's latest state. While it is open or lost its credits can't be
        spent; when it is won or cleared they return. Replays and late events change nothing: an
        older event never overrides a newer one, and only a decision overrides a decision.
        Returns whether the purchase it concerns is known."""
        with self._tx():
            self._db.execute(
                "INSERT INTO credit_disputes VALUES (?,?,?,?,?,?) ON CONFLICT(dispute_id) "
                "DO UPDATE SET amount_usd_cents=excluded.amount_usd_cents, state=excluded.state, "
                "event_at=excluded.event_at WHERE excluded.event_at>=credit_disputes.event_at "
                "AND (credit_disputes.state NOT IN ('won','lost') "
                "OR excluded.state IN ('won','lost'))",
                (dispute_id, source, external_id, max(cents, 0), state, at),
            )
            return self._db.execute(
                "SELECT 1 FROM credit_grants WHERE source=? AND external_id=?",
                (source, external_id),
            ).fetchone() is not None  # fmt: skip

    # -- credits spent on other services' results (Web Read pages) ---------------------------

    def balance(self, workspace_id: str) -> int:
        with self._lock:
            return self._credits_remaining(workspace_id)

    def has_paid_grant(self, workspace_id: str) -> bool:
        """Whether this workspace ever bought credits (a grant worth more than $0). Free trial
        credits are recorded at $0, so a trial-only workspace answers False."""
        rows = self._read(
            "SELECT 1 FROM credit_grants WHERE workspace_id=? AND amount_usd_cents>0 LIMIT 1",
            (workspace_id,),
        )
        return bool(rows)

    def grants_since(self, source: str, since: int) -> int:
        """How many `source` grants were made at or after `since` (unix seconds). Read from the
        ledger, so a count such as today's trial grants survives a restart or redeploy."""
        rows = self._read(
            "SELECT COUNT(*) FROM credit_grants WHERE source=? AND granted_at>=?", (source, since)
        )
        return int(rows[0][0]) if rows else 0

    def hold_spend(
        self, workspace_id: str, ref: str, units: int, fresh_after_s: float | None = None
    ) -> tuple[str, int]:
        """Reserve `units` credits for one result identified by `ref` (unique per workspace
        and request). With `fresh_after_s`, a delivered spend older than that is a past read,
        not a retry: it is kept (renamed, still counted) and this is a new read. Returns
        (state, balance after):

        - "held": reserved; call `finish_spend` exactly once.
        - "billed": this ref was already delivered and paid; serve it again, charge nothing.
        - "busy": this ref is held by a request still in flight.
        - "insufficient": not enough credits; nothing reserved.

        Prepaid credits only: the Hosted free monthly allowance never pays for these."""
        if units <= 0:
            raise ValueError("units must be positive")
        with self._tx():
            row = self._db.execute(
                "SELECT state, workspace_id, at FROM credit_spends WHERE ref=?", (ref,)
            ).fetchone()
            balance = self._credits_remaining(workspace_id)
            if row is not None:
                if row[1] != workspace_id:  # refs are namespaced by workspace; never cross them
                    raise ValueError("ref belongs to another workspace")
                past = fresh_after_s is not None and row[2] < time.time() - fresh_after_s
                if not (row[0] == "billed" and past):
                    return ("billed" if row[0] == "billed" else "busy"), balance
                self._db.execute(  # the past read keeps its credits; its ref is free again
                    "UPDATE credit_spends SET ref = ref || '@' || at WHERE ref=?", (ref,)
                )
            if balance < units:
                return "insufficient", balance
            self._db.execute(
                "INSERT INTO credit_spends VALUES (?,?,?,'held',?)",
                (ref, workspace_id, units, int(time.time())),
            )
            return "held", balance - units

    def finish_spend(self, ref: str, delivered: bool) -> None:
        """Close a held spend: bill it when the result was delivered, otherwise release it."""
        with self._tx():
            if delivered:
                self._db.execute(
                    "UPDATE credit_spends SET state='billed' WHERE ref=? AND state='held'", (ref,)
                )
            else:
                self._db.execute("DELETE FROM credit_spends WHERE ref=? AND state='held'", (ref,))

    def _month_runs(self, workspace_id: str, month: str) -> int:
        return int(
            self._db.execute(
                "SELECT COUNT(*) FROM governed_runs WHERE workspace_id=? AND month=?",
                (workspace_id, month),
            ).fetchone()[0]
        )

    def hold_run(self, workspace_id: str, work_id: str, now: float | None = None) -> Admission:
        """Admit one call of `work_id`. A new run takes a free slot, or a credit past the free
        allowance. Refuses (admitted=False) when neither is available. Every admitted call must
        be followed by exactly one `finish_call`."""
        now = time.time() if now is None else now
        month = month_of(now)
        with self._tx():
            runs = self._month_runs(workspace_id, month)
            credits = self._credits_remaining(workspace_id)
            known = self._db.execute(
                "SELECT paid FROM governed_runs WHERE workspace_id=? AND month=? AND work_id=?",
                (workspace_id, month, work_id),
            ).fetchone()
            if known:
                self._db.execute(
                    "UPDATE governed_runs SET inflight=inflight+1 "
                    "WHERE workspace_id=? AND month=? AND work_id=?",
                    (workspace_id, month, work_id),
                )
                return Admission(True, month, bool(known[0]), runs, credits)
            paid = runs >= self.free_runs_per_month
            if paid and credits <= 0:
                return Admission(False, month, True, runs, credits)
            self._db.execute(
                "INSERT INTO governed_runs VALUES (?,?,?,?,?,'held',1)",
                (workspace_id, month, work_id, int(now), int(paid)),
            )
            return Admission(True, month, paid, runs + 1, credits - int(paid))

    def finish_call(self, workspace_id: str, month: str, work_id: str, answered: bool) -> None:
        """Close one admitted call. An answered call bills the run. An unanswered last in-flight
        call of a never-billed run releases its hold (free slot or credit returns)."""
        with self._tx():
            if answered:
                self._db.execute(
                    "UPDATE governed_runs SET state='billed', inflight=MAX(inflight-1,0) "
                    "WHERE workspace_id=? AND month=? AND work_id=?",
                    (workspace_id, month, work_id),
                )
                return
            self._db.execute(
                "UPDATE governed_runs SET inflight=MAX(inflight-1,0) "
                "WHERE workspace_id=? AND month=? AND work_id=?",
                (workspace_id, month, work_id),
            )
            self._db.execute(
                "DELETE FROM governed_runs WHERE workspace_id=? AND month=? AND work_id=? "
                "AND state='held' AND inflight=0",
                (workspace_id, month, work_id),
            )

    def release_orphaned_holds(self) -> int:
        """At startup: a held run with no live process behind it (crash mid-call) is released.
        Billed runs are kept. Only safe when no other instance is running (single-instance
        lock)."""
        with self._tx():
            cur = self._db.execute("DELETE FROM governed_runs WHERE state='held'")
            self._db.execute("UPDATE governed_runs SET inflight=0")
            spends = self._db.execute("DELETE FROM credit_spends WHERE state='held'")
            return int(cur.rowcount) + int(spends.rowcount)

    def usage(self, workspace_id: str, now: float | None = None) -> Usage:
        with self._lock:
            month = month_of(time.time() if now is None else now)
            runs = self._month_runs(workspace_id, month)
            billed = int(
                self._db.execute(
                    "SELECT COUNT(*) FROM governed_runs WHERE workspace_id=? AND month=? "
                    "AND state='billed'",
                    (workspace_id, month),
                ).fetchone()[0]
            )
            return Usage(
                month,
                runs,
                billed,
                self.free_runs_per_month,
                max(self.free_runs_per_month - runs, 0),
                self._credits_remaining(workspace_id),
            )

    def count_event(self, workspace_id: str, kind: str, now: float | None = None) -> None:
        """Count one operator-relevant event for the report. Payload-free: a workspace id, a
        UTC day and a kind, never request content."""
        day = time.strftime("%Y-%m-%d", time.gmtime(time.time() if now is None else now))
        with self._tx():
            self._db.execute(
                "INSERT INTO usage_events VALUES (?,?,?,1) "
                "ON CONFLICT(workspace_id, day, kind) DO UPDATE SET count=count+1",
                (workspace_id, day, kind),
            )

    # -- credits ------------------------------------------------------------------------------

    def grant(
        self,
        source: str,
        ref: str,
        workspace_id: str,
        runs: int,
        amount_usd_cents: int,
        external_id: str | None = None,
        *,
        bonus_runs: int = 0,
    ) -> bool:
        """Grant credits for one confirmed payment. False if `(source, ref)` was already granted.
        `bonus_runs` are promotional credits, added in the same transaction as a separate
        `<source>_bonus` line at $0."""
        with self._tx():
            cur = self._db.execute(
                "INSERT OR IGNORE INTO credit_grants VALUES (?,?,?,?,?,?,?)",
                (source, ref, workspace_id, runs, amount_usd_cents, external_id, int(time.time())),
            )
            if cur.rowcount == 1 and bonus_runs > 0:
                self._db.execute(
                    "INSERT OR IGNORE INTO credit_grants VALUES (?,?,?,?,?,?,?)",
                    (f"{source}_bonus", ref, workspace_id, bonus_runs, 0, None, int(time.time())),
                )
            return cur.rowcount == 1

    def apply_refund(
        self, source: str, ref: str | None, refunded_cents: int, *, external_id: str | None = None
    ) -> int | None:
        """Reverse credits for a refunded grant, proportionally to the refunded amount, and
        the same share of any bonus credits it came with. The reversal is monotonic (never
        decreases), so replays and out-of-order events are safe.
        Returns the total runs reversed for the grant, or None if no matching grant exists."""
        with self._tx():
            if ref is None:
                row = self._db.execute(
                    "SELECT ref, workspace_id, runs, amount_usd_cents FROM credit_grants "
                    "WHERE source=? AND external_id=?",
                    (source, external_id),
                ).fetchone()
            else:
                row = self._db.execute(
                    "SELECT ref, workspace_id, runs, amount_usd_cents FROM credit_grants "
                    "WHERE source=? AND ref=?",
                    (source, ref),
                ).fetchone()
            if row is None:
                return None
            grant_ref, workspace_id, runs, amount = row
            refunded = min(max(refunded_cents, 0), amount)
            bonus = self._db.execute(
                "SELECT runs FROM credit_grants WHERE source=? AND ref=?",
                (f"{source}_bonus", grant_ref),
            ).fetchone()
            lines = [(source, runs, refunded)]
            if bonus is not None:
                lines.append((f"{source}_bonus", bonus[0], 0))
            for name, granted, cents in lines:
                full = refunded >= amount
                target = granted if full else (granted * refunded) // max(amount, 1)
                self._db.execute(
                    "INSERT INTO credit_reversals VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(source, ref) DO UPDATE SET "
                    "runs=MAX(runs, excluded.runs), "
                    "amount_usd_cents=MAX(amount_usd_cents, excluded.amount_usd_cents), "
                    "updated_at=excluded.updated_at",
                    (name, grant_ref, workspace_id, target, cents, int(time.time())),
                )
            total = self._db.execute(
                "SELECT SUM(runs) FROM credit_reversals WHERE source IN (?,?) AND ref=?",
                (source, f"{source}_bonus", grant_ref),
            ).fetchone()[0]
            return int(total)

    def record_pending(
        self,
        source: str,
        ref: str,
        workspace_id: str,
        runs: int,
        amount_usd_cents: int,
        *,
        authorizer: str,
        nonce: str,
        valid_before: int,
        in_flight: Collection[str] | None = None,
        bonus: int = 0,
    ) -> bool:
        """Record a signed purchase as pending. `bonus` promotional credits (granted at $0 as a
        separate `<source>_bonus` line when the purchase settles, never otherwise) are fixed
        here, with the purchase, so a later configuration change never alters what was sold.

        With `in_flight` (the caller's purchases whose settle call hasn't finished), refuse
        (False, nothing written) while the workspace holds another pending purchase that is
        either unresolved (not in flight: its settle call ended without success) or in flight
        from the same payer (a retry signed while the first is still settling). Either way a
        second payment for the same intent can't happen. Different payers' purchases still in
        flight don't block each other. The check and the write share one transaction."""
        with self._tx():
            if in_flight is not None:
                for other, other_payer in self._db.execute(
                    "SELECT ref, authorizer FROM pending_purchases WHERE workspace_id=? "
                    "AND source=? AND state='pending' AND ref<>?",
                    (workspace_id, source, ref),
                ).fetchall():
                    if other not in in_flight or str(other_payer).lower() == authorizer.lower():
                        return False
            self._db.execute(
                "INSERT OR IGNORE INTO pending_purchases VALUES (?,?,?,?,?,?,?,?,?,'pending')",
                (
                    source,
                    ref,
                    workspace_id,
                    runs,
                    amount_usd_cents,
                    authorizer,
                    nonce,
                    valid_before,
                    int(time.time()),
                ),
            )
            if bonus > 0:
                self._db.execute(
                    "INSERT OR IGNORE INTO purchase_bonuses VALUES (?,?,?)", (source, ref, bonus)
                )
        return True

    def settle_pending(self, source: str, ref: str) -> bool:
        """Turn a pending purchase into credits after confirmed settlement. Idempotent: True only
        for the call that actually granted."""
        with self._tx():
            row = self._db.execute(
                "SELECT workspace_id, runs, amount_usd_cents FROM pending_purchases "
                "WHERE source=? AND ref=?",
                (source, ref),
            ).fetchone()
            if row is None:
                return False
            workspace_id, runs, cents = row
            now = int(time.time())
            cur = self._db.execute(
                "INSERT OR IGNORE INTO credit_grants VALUES (?,?,?,?,?,?,?)",
                (source, ref, workspace_id, runs, cents, None, now),
            )
            bonus = self._db.execute(
                "SELECT runs FROM purchase_bonuses WHERE source=? AND ref=?", (source, ref)
            ).fetchone()
            if bonus is not None:  # promotional credits: a separate line, recorded at $0
                self._db.execute(
                    "INSERT OR IGNORE INTO credit_grants VALUES (?,?,?,?,?,?,?)",
                    (f"{source}_bonus", ref, workspace_id, int(bonus[0]), 0, None, now),
                )
            self._db.execute(
                "UPDATE pending_purchases SET state='settled' WHERE source=? AND ref=?",
                (source, ref),
            )
            return cur.rowcount == 1

    def fail_pending(self, source: str, ref: str) -> None:
        """Mark a pending purchase failed. Never overrides a confirmed settlement."""
        with self._tx():
            self._db.execute(
                "UPDATE pending_purchases SET state='failed' "
                "WHERE source=? AND ref=? AND state='pending'",
                (source, ref),
            )

    def pending(self) -> list[dict[str, object]]:
        with self._lock:
            cols = (
                "source",
                "ref",
                "workspace_id",
                "runs",
                "amount_usd_cents",
                "authorizer",
                "nonce",
                "valid_before",
                "created_at",
            )
            return [
                dict(zip(cols, r, strict=True))
                for r in self._db.execute(
                    f"SELECT {', '.join(cols)} FROM pending_purchases "
                    "WHERE state='pending' ORDER BY created_at"
                )
            ]

    def reconcile_pending(
        self,
        authorization_used: Callable[[str, str], bool | None],
        now: float | None = None,
        grace_seconds: int = 120,
    ) -> dict[str, int]:
        """Resolve pending x402 purchases from chain truth.
        `authorization_used(authorizer, nonce)` returns True (the EIP-3009 authorization was
        used: the payment settled), False (not used), or None (unknown: RPC error).
        - Used → credits granted (idempotent).
        - Not used and past `valid_before` + grace → failed: it can never settle now.
        - Unknown, or not yet expired → left pending."""
        now = time.time() if now is None else now
        out = {"settled": 0, "failed": 0, "unresolved": 0}
        for p in self.pending():
            used = authorization_used(str(p["authorizer"]), str(p["nonce"]))
            if used is True:
                self.settle_pending(str(p["source"]), str(p["ref"]))
                out["settled"] += 1
            elif used is False and now > int(str(p["valid_before"])) + grace_seconds:
                self.fail_pending(str(p["source"]), str(p["ref"]))
                out["failed"] += 1
            else:
                out["unresolved"] += 1
        return out

    def outstanding_liability_cents(self) -> int:
        """What could be owed back: every workspace's unspent prepaid credits, valued at the
        highest price per run that workspace actually paid (so a pack priced above the default
        is never under-counted), plus pending purchases. Rounded up to the cent."""
        with self._lock:
            prices: dict[str, Fraction] = {}
            for ws, cents, runs in self._db.execute(
                "SELECT workspace_id, amount_usd_cents, runs FROM credit_grants"
            ):
                prices[ws] = max(prices.get(ws, Fraction(0)), Fraction(int(cents), int(runs)))
            owed = sum(
                (max(self._credits_remaining(ws), 0) * price for ws, price in prices.items()),
                Fraction(0),
            )
            pending = self._db.execute(
                "SELECT COALESCE(SUM(amount_usd_cents),0) FROM pending_purchases "
                "WHERE state='pending'"
            ).fetchone()[0]
            return -(-owed.numerator // owed.denominator) + int(pending)

    def record_refund_proof(
        self, source: str, ref: str, tx_hash: str, amount_usd_cents: int
    ) -> int | None:
        """Record one verified on-chain refund transfer for grant `(source, ref)` and reverse
        credits for the total verified so far. The caller must have verified the transfer on
        the chain; this only keeps the books. A tx hash backs at most one refund: reusing it
        for another grant raises ValueError, and re-recording the same one is a no-op.
        Returns the total runs reversed, or None if the grant doesn't exist."""
        tx_hash = tx_hash.lower()
        with self._lock:
            if not self._read(
                "SELECT 1 FROM credit_grants WHERE source=? AND ref=?", (source, ref)
            ):
                return None
            with self._tx():
                known = self._db.execute(
                    "SELECT source, ref FROM refund_proofs WHERE tx_hash=?", (tx_hash,)
                ).fetchone()
                if known and tuple(known) != (source, ref):
                    raise ValueError(f"{tx_hash} already backs the refund of {known[1]}")
                if not known:
                    self._db.execute(
                        "INSERT INTO refund_proofs VALUES (?,?,?,?,?)",
                        (tx_hash, source, ref, amount_usd_cents, int(time.time())),
                    )
                total = self._db.execute(
                    "SELECT SUM(amount_usd_cents) FROM refund_proofs WHERE source=? AND ref=?",
                    (source, ref),
                ).fetchone()[0]
            return self.apply_refund(source, ref, int(total))

    def sales_cents_since(self, ts: float) -> int:
        """Confirmed plus pending purchase value since `ts`: the exposure a daily cap bounds."""
        with self._lock:
            granted = self._db.execute(
                "SELECT COALESCE(SUM(amount_usd_cents),0) FROM credit_grants WHERE granted_at>=?",
                (int(ts),),
            ).fetchone()[0]
            pending = self._db.execute(
                "SELECT COALESCE(SUM(amount_usd_cents),0) FROM pending_purchases "
                "WHERE state='pending' AND created_at>=?",
                (int(ts),),
            ).fetchone()[0]
            return int(granted) + int(pending)

    # -- reporting ----------------------------------------------------------------------------

    def statement(self, workspace_id: str) -> dict[str, object]:
        with self._lock:
            grants = [
                {"source": s, "ref": r, "runs": n, "amount_usd_cents": c, "granted_at": t}
                for s, r, n, c, t in self._db.execute(
                    "SELECT source, ref, runs, amount_usd_cents, granted_at FROM credit_grants "
                    "WHERE workspace_id=? ORDER BY granted_at",
                    (workspace_id,),
                )
            ]
            reversals = [
                {"source": s, "ref": r, "runs": n, "amount_usd_cents": c}
                for s, r, n, c in self._db.execute(
                    "SELECT source, ref, runs, amount_usd_cents FROM credit_reversals "
                    "WHERE workspace_id=?",
                    (workspace_id,),
                )
            ]
            disputed = [
                {"source": s, "ref": r, "runs": n, "amount_usd_cents": c}
                for s, r, _ws, n, c in self._dispute_lines(workspace_id)
            ]
            pending = [
                {"source": s, "ref": r, "runs": n, "amount_usd_cents": c}
                for s, r, n, c in self._db.execute(
                    "SELECT source, ref, runs, amount_usd_cents FROM pending_purchases "
                    "WHERE workspace_id=? AND state='pending'",
                    (workspace_id,),
                )
            ]
            purchases = [
                {
                    "source": s,
                    "payment_ref": r,
                    "runs": n,
                    "amount_usd_cents": c,
                    "state": st,
                    "created_at": t,
                    "valid_before": vb,
                }
                for s, r, n, c, st, t, vb in self._db.execute(
                    "SELECT source, ref, runs, amount_usd_cents, state, created_at, valid_before "
                    "FROM pending_purchases WHERE workspace_id=? "
                    "ORDER BY created_at DESC, ref LIMIT 50",
                    (workspace_id,),
                )
            ]
            return {
                "grants": grants,
                "reversals": reversals,
                # Credits withheld by an open or lost card dispute, when there is one.
                **({"disputed": disputed} if disputed else {}),
                "pending_purchases": pending,
                # Every signed x402 purchase seen, newest first: pending (wait), settled
                # (credited), failed (not charged; safe to pay again).
                "purchases": purchases,
                "credits_remaining": self._credits_remaining(workspace_id),
            }

    def revenue(self) -> dict[str, int]:
        """Confirmed-paid cents by source, net of refunds and lost disputes. Operator metric."""
        with self._lock:
            gross = dict(
                self._db.execute(
                    "SELECT source, SUM(amount_usd_cents) FROM credit_grants "
                    "WHERE source != 'trial' GROUP BY source"
                ).fetchall()
            )
            refunds = dict(
                self._db.execute(
                    "SELECT source, SUM(amount_usd_cents) FROM credit_reversals GROUP BY source"
                ).fetchall()
            )
            for source, _ref, _ws, _runs, cents in self._dispute_lines(states=("lost",)):
                refunds[source] = int(refunds.get(source, 0)) + cents
            return {k: int(v) - int(refunds.get(k, 0)) for k, v in gross.items()}


class _Tx:
    """`BEGIN IMMEDIATE` under the process lock: one writer at a time, all-or-nothing."""

    def __init__(self, ledger: WorkspaceLedger) -> None:
        self._l = ledger

    def __enter__(self) -> None:
        self._l._lock.acquire()
        try:
            self._l._db.execute("BEGIN IMMEDIATE")
        except BaseException:
            self._l._lock.release()
            raise

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        try:
            self._l._db.execute("ROLLBACK" if exc_type else "COMMIT")
        finally:
            self._l._lock.release()
