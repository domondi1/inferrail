"""Passkey sign-in for God Mode (godmode.py): storage, WebAuthn checks and the enrollment command.

One operator, so there are no accounts, usernames or registration. A passkey can be added in only
two ways: from a session that signed in with a passkey in the last few minutes, or with a one-time
link created by someone who can already run commands on the host:

    python3 hosted/web_read/godmode_passkeys.py enroll-link           # first passkey, or recovery
    python3 hosted/web_read/godmode_passkeys.py enroll-link --reset   # also removes every passkey
                                                                      # and session (stolen device)

The link works once, for 15 minutes, and only its hash is stored. The code sits in the URL
fragment, which browsers never send, so it can't reach an access log.

The WebAuthn cryptography is Yubico's `fido2`. This module's own top-level imports are standard
library only, so the command above runs with any Python on the host.

Everything lives in `godmode_auth.sqlite3`, next to the commerce event file: public keys, hashes of
session tokens and codes, and an audit trail. No biometric data exists here: the device checks the
fingerprint or face itself and sends only a signature.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

DB_NAME = "godmode_auth.sqlite3"
CEREMONY_S, ENROLL_S = 300, 900
CEREMONIES_PER_SOURCE = 20  # unfinished sign-ins one source may hold open
FAILED_AUDIT_S = 90 * 86400  # failed attempts are kept this long; successes are kept
ALGORITHMS = (-7, -8, -257)  # ES256, Ed25519, RS256 (Windows Hello)
LABEL_MAX = 40

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS credentials (
  id TEXT PRIMARY KEY, data BLOB NOT NULL, label TEXT NOT NULL, sign_count INTEGER NOT NULL,
  synced INTEGER NOT NULL, created_at REAL NOT NULL, last_used_at REAL);
CREATE TABLE IF NOT EXISTS ceremonies (
  id_hash TEXT PRIMARY KEY, kind TEXT NOT NULL, state TEXT NOT NULL, grant_hash TEXT,
  source TEXT NOT NULL, expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (
  id_hash TEXT PRIMARY KEY, credential_id TEXT, csrf TEXT NOT NULL,
  created_at REAL NOT NULL, last_seen_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS enroll_codes (hash TEXT PRIMARY KEY, expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS audit (
  at REAL NOT NULL, kind TEXT NOT NULL, ok INTEGER NOT NULL, source TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS audit_at ON audit (at);
"""


class Refused(Exception):
    """A sign-in or registration that must not succeed. The reason is for the audit trail only."""


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def clean_label(value: Any) -> str:
    text = "".join(c for c in str(value or "") if c.isprintable()).strip()
    return text[:LABEL_MAX] or "Passkey"


def parse_origin(raw: str) -> str:
    """`https://host[:port]`, exactly as browsers report it. http is allowed for localhost only."""
    parts = urlsplit(raw.strip().rstrip("/"))
    local = parts.scheme == "http" and parts.hostname == "localhost"
    if not parts.hostname or not (parts.scheme == "https" or local) or parts.path or parts.query:
        raise RuntimeError("God Mode's origin must look like https://host")
    return f"{parts.scheme}://{parts.netloc.lower()}"


def origin_from_env(env: Any) -> str | None:
    raw = env.get("GODMODE_ORIGIN") or env.get("RENDER_EXTERNAL_URL")
    return parse_origin(raw) if raw else None


@dataclass(frozen=True)
class Session:
    id_hash: str
    credential_id: str | None  # None: signed in with the old access secret
    csrf: str
    created_at: float
    last_seen_at: float


class AuthStore:
    """The sign-in file. Thread-safe. Any storage error raises, so access fails closed."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=5)
        self._db.row_factory = sqlite3.Row
        os.chmod(path, 0o600)
        self._db.executescript(_SCHEMA)
        for key in ("key", "user_handle"):
            self._run("INSERT OR IGNORE INTO meta VALUES (?,?)", key, secrets.token_hex(32))

    def _run(self, sql: str, *args: Any) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    # -- settings and audit --------------------------------------------------------------------

    def meta(self, key: str) -> str | None:
        got = self._run("SELECT value FROM meta WHERE key=?", key)
        return got[0][0] if got else None

    def set_meta_once(self, key: str, value: str) -> None:
        self._run("INSERT OR IGNORE INTO meta VALUES (?,?)", key, value)

    def audit(self, kind: str, ok: bool, source: str | None, detail: str = "") -> None:
        self._run("INSERT INTO audit VALUES (?,?,?,?,?)", time.time(), kind, int(ok), source,
                  detail[:120])  # fmt: skip

    def recent_audit(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._run("SELECT * FROM audit ORDER BY at DESC, rowid DESC LIMIT ?", limit)
        return [dict(r) for r in rows]

    def failures_since(self, since: float, source: str) -> int:
        return int(self._run("SELECT COUNT(*) FROM audit WHERE ok=0 AND at>=? AND source=?",
                             since, source)[0][0])  # fmt: skip

    # -- ceremonies: one unpredictable challenge, bound to one browser, used once ---------------

    def begin(self, kind: str, state: dict[str, Any], source: str, grant: str | None) -> str | None:
        """Store a challenge; returns the browser's ceremony token, or None when this source
        already holds too many."""
        now = time.time()
        with self._lock:
            self._run("DELETE FROM ceremonies WHERE expires_at<=?", now)
            self._run("DELETE FROM audit WHERE ok=0 AND at<?", now - FAILED_AUDIT_S)
            held = self._run("SELECT COUNT(*) FROM ceremonies WHERE source=?", source)[0][0]
            if held >= CEREMONIES_PER_SOURCE:
                return None
            token = secrets.token_urlsafe(32)
            self._run("INSERT INTO ceremonies VALUES (?,?,?,?,?,?)", digest(token), kind,
                      json.dumps(state), grant, source, now + CEREMONY_S)  # fmt: skip
            return token

    def finish(self, kind: str, token: str, grant: str | None) -> dict[str, Any]:
        """Take the challenge out of the store: a second use finds nothing, whatever the outcome."""
        got = self._run("DELETE FROM ceremonies WHERE id_hash=? RETURNING *", digest(token))
        if not got or got[0]["kind"] != kind or got[0]["expires_at"] <= time.time():
            raise Refused("unknown or expired challenge")
        if got[0]["grant_hash"] != grant:
            raise Refused("challenge issued to someone else")
        state: dict[str, Any] = json.loads(got[0]["state"])
        return state

    # -- one-time enrollment codes --------------------------------------------------------------

    def new_enroll_code(self) -> str:
        code = secrets.token_urlsafe(32)
        with self._lock:
            self._run("DELETE FROM enroll_codes")  # only the newest link works
            self._run("INSERT INTO enroll_codes VALUES (?,?)", digest(code), time.time() + ENROLL_S)
        return code

    def enroll_code_ok(self, code: str) -> bool:
        return bool(self._run("SELECT 1 FROM enroll_codes WHERE hash=? AND expires_at>?",
                              digest(code), time.time()))  # fmt: skip

    def use_enroll_code(self, code: str) -> bool:
        return bool(self._run("DELETE FROM enroll_codes WHERE hash=? AND expires_at>? RETURNING 1",
                              digest(code), time.time()))  # fmt: skip

    # -- passkeys -------------------------------------------------------------------------------

    def credentials(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._run("SELECT * FROM credentials ORDER BY created_at")]

    def credential(self, cid: str) -> dict[str, Any] | None:
        got = self._run("SELECT * FROM credentials WHERE id=?", cid)
        return dict(got[0]) if got else None

    def add_credential(
        self, cid: str, data: bytes, label: str, sign_count: int, synced: bool
    ) -> None:
        try:
            self._run("INSERT INTO credentials VALUES (?,?,?,?,?,?,NULL)", cid, data, label,
                      sign_count, int(synced), time.time())  # fmt: skip
        except sqlite3.IntegrityError:
            raise Refused("already registered") from None

    def used_credential(self, cid: str, sign_count: int, synced: bool) -> None:
        """Record a sign-in. The counter must advance (synced passkeys always report 0)."""
        if not self._run(
            "UPDATE credentials SET sign_count=?, synced=?, last_used_at=? WHERE id=? "
            "AND (sign_count<? OR (sign_count=0 AND ?=0)) RETURNING 1",
            sign_count, int(synced), time.time(), cid, sign_count, sign_count,
        ):  # fmt: skip
            raise Refused("signature counter went backwards")

    def rename_credential(self, cid: str, label: str) -> bool:
        return bool(self._run("UPDATE credentials SET label=? WHERE id=? RETURNING 1", label, cid))

    def remove_credential(self, cid: str) -> bool:
        """Remove a passkey and end its sessions. The last one can't be removed."""
        with self._lock:
            gone = self._run("DELETE FROM credentials WHERE id=? AND "
                             "(SELECT COUNT(*) FROM credentials)>1 RETURNING 1", cid)  # fmt: skip
            if gone:
                self._run("DELETE FROM sessions WHERE credential_id=?", cid)
            return bool(gone)

    # -- sessions: random tokens, stored as hashes ----------------------------------------------

    def new_session(self, credential_id: str | None, replaces: Session | None = None,
                    csrf: str | None = None) -> str:  # fmt: skip
        token, now = secrets.token_urlsafe(32), time.time()
        with self._lock:
            if replaces is not None:
                self.end_session(replaces)
            self._run("INSERT INTO sessions VALUES (?,?,?,?,?)", digest(token), credential_id,
                      csrf or secrets.token_urlsafe(24), now, now)  # fmt: skip
        return token

    def session(self, token: str) -> Session | None:
        got = self._run("SELECT * FROM sessions WHERE id_hash=?", digest(token)) if token else []
        return Session(**dict(got[0])) if got else None

    def touch_session(self, s: Session) -> None:
        self._run("UPDATE sessions SET last_seen_at=? WHERE id_hash=?", time.time(), s.id_hash)

    def end_session(self, s: Session) -> None:
        self._run("DELETE FROM sessions WHERE id_hash=?", s.id_hash)

    def end_all_sessions(self) -> None:
        self._run("DELETE FROM sessions")

    def purge_sessions(self, created_before: float) -> None:
        self._run("DELETE FROM sessions WHERE created_at<?", created_before)

    def reset(self) -> None:
        with self._lock:
            for table in ("credentials", "sessions", "ceremonies", "enroll_codes"):
                self._run(f"DELETE FROM {table}")


class Passkeys:
    """The WebAuthn relying party: exact origin, user verification always required."""

    def __init__(self, origin: str, store: AuthStore) -> None:
        import logging

        from fido2.server import Fido2Server, reject_cross_origin
        from fido2.webauthn import PublicKeyCredentialRpEntity

        logging.getLogger("fido2").setLevel(logging.WARNING)
        self.origin, self.store = origin, store
        rp = PublicKeyCredentialRpEntity(id=str(urlsplit(origin).hostname), name="Inferrail")
        self.server = Fido2Server(
            rp, attestation="none", verify_origin=lambda o: o == origin,
            allowed_algorithms=ALGORITHMS, verify_top_origin=reject_cross_origin,
            timeout=CEREMONY_S * 1000,
        )  # fmt: skip

    def _known(self) -> list[Any]:
        from fido2.webauthn import AttestedCredentialData

        return [AttestedCredentialData(c["data"]) for c in self.store.credentials()]

    def _user(self) -> bytes:
        return bytes.fromhex(self.store.meta("user_handle") or "")

    def registration(self) -> tuple[dict[str, Any], dict[str, Any]]:
        options, state = self.server.register_begin(
            {"id": self._user(), "name": "God Mode", "displayName": "Inferrail God Mode"},
            credentials=self._known(),
            resident_key_requirement="required",
            user_verification="required",
        )
        return dict(options)["publicKey"], state

    def register(self, state: dict[str, Any], response: Any, label: str,
                 spend: Callable[[], bool]) -> str:  # fmt: skip
        """Verify and store a new passkey. `spend` uses up the one-time code, after the response
        is known to be good, so a cancelled or failed prompt doesn't waste the link."""
        from fido2.utils import websafe_encode

        try:
            data = self.server.register_complete(state, response)
            assert data.credential_data is not None
        except Exception as exc:  # noqa: BLE001 - malformed or refused: never registers
            raise Refused(f"registration: {type(exc).__name__}") from exc
        if not spend():
            raise Refused("link already used")
        cid = websafe_encode(data.credential_data.credential_id)
        self.store.add_credential(cid, bytes(data.credential_data), label, data.counter,
                                  bool(data.flags & data.FLAG.BS))  # fmt: skip
        return cid

    def authentication(self) -> tuple[dict[str, Any], dict[str, Any]]:
        options, state = self.server.authenticate_begin(user_verification="required")
        return dict(options)["publicKey"], state

    def authenticate(self, state: dict[str, Any], response: Any) -> str:
        """The id of the passkey that signed this challenge, else Refused."""
        from fido2.utils import websafe_encode
        from fido2.webauthn import AuthenticationResponse

        try:
            parsed = AuthenticationResponse.from_dict(response)
            used = self.server.authenticate_complete(state, self._known(), parsed)
            handle, data = parsed.response.user_handle, parsed.response.authenticator_data
        except Exception as exc:  # noqa: BLE001 - malformed or refused: never signs in
            raise Refused(f"assertion: {type(exc).__name__}") from exc
        if handle != self._user():
            raise Refused("assertion: other user")
        cid = websafe_encode(used.credential_id)
        self.store.used_credential(cid, data.counter, bool(data.flags & data.FLAG.BS))
        return cid


# -- the host command ----------------------------------------------------------------------------


def db_path(env: Any) -> Path:
    """Where the running service keeps the file (same defaults as budget_gateway/cohost.py)."""
    if env.get("READ_DATA_DIR"):
        return Path(env["READ_DATA_DIR"]) / DB_NAME
    if env.get("BG_DATA_DIR"):
        return Path(env["BG_DATA_DIR"]).parent / "web-read" / DB_NAME
    raise RuntimeError("READ_DATA_DIR or BG_DATA_DIR must be set, as they are for the service")


def main(argv: list[str] | None = None, env: Any = None) -> int:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(description="God Mode passkey enrollment")
    parser.add_argument("command", choices=["enroll-link"])
    parser.add_argument("--reset", action="store_true",
                        help="first remove every passkey and end every session")  # fmt: skip
    args = parser.parse_args(argv)
    try:
        origin, path = origin_from_env(env), db_path(env)
        if origin is None:
            raise RuntimeError("GODMODE_ORIGIN is not set")
        if not path.exists():
            raise RuntimeError(f"{path} does not exist: is God Mode running on this host?")
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    store = AuthStore(path)
    if args.reset:
        store.reset()
        store.audit("reset", True, "host")
        print("Every passkey was removed and every session ended.")
    code = store.new_enroll_code()
    store.audit("enroll_link", True, "host")
    print(f"Open this link on the device you want to add. It works once, for "
          f"{ENROLL_S // 60} minutes. Don't share it.\n\n{origin}/ops/enroll#{code}\n")  # fmt: skip
    return 0


if __name__ == "__main__":
    sys.exit(main())
