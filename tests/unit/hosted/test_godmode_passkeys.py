"""God Mode passkey sign-in: enrollment, WebAuthn checks, sessions, and the old secret's end.

The authenticator is software, but its signatures and the server's checks are real (`fido2`)."""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest

pytest.importorskip("x402")
pytest.importorskip("eth_account")
pytest.importorskip("fido2")

from cryptography.hazmat.primitives import hashes  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from fido2.cose import ES256  # noqa: E402
from fido2.utils import websafe_decode, websafe_encode  # noqa: E402
from fido2.webauthn import (  # noqa: E402
    AttestationObject,
    AttestedCredentialData,
    AuthenticatorData,
    CollectedClientData,
)
from starlette.applications import Starlette  # noqa: E402
from starlette.routing import Mount  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_godmode import ARCHIVE, SECRET, _cohost, _historical_ledger, ce, gmod  # noqa: E402

pk = gmod.pk
ORIGIN = "https://ops.test"
JSON = {"origin": ORIGIN}


class Device:
    """A platform authenticator holding one passkey."""

    def __init__(self, synced: bool = False, counts: bool = False):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cid = secrets.token_bytes(16)
        self.user: bytes = b""
        self.synced, self.counts, self.count = synced, counts, 0

    def _data(self, rp_id: str, verified: bool, credential=None) -> AuthenticatorData:
        f = AuthenticatorData.FLAG
        flags = f.UP | (f.UV if verified else 0) | (f.BE | f.BS if self.synced else 0)
        self.count += int(self.counts)
        return AuthenticatorData.create(
            hashlib.sha256(rp_id.encode()).digest(), flags | (f.AT if credential else 0),
            self.count, credential or b"",
        )  # fmt: skip

    def create(self, o, origin=ORIGIN, verified=True, **client):
        assert o["authenticatorSelection"]["residentKey"] == "required"
        assert o["authenticatorSelection"]["userVerification"] == "required"
        self.user = websafe_decode(o["user"]["id"])
        cred = AttestedCredentialData.create(
            b"\0" * 16, self.cid, ES256.from_cryptography_key(self.key.public_key())
        )
        data = self._data(o["rp"]["id"], verified, cred)
        cd = CollectedClientData.create("webauthn.create", o["challenge"], origin, **client)
        return self._wrap({"clientDataJSON": websafe_encode(cd), "attestationObject":
                           websafe_encode(AttestationObject.create("none", data, {}))})  # fmt: skip

    def get(self, o, origin=ORIGIN, verified=True, rp_id=None, kind="webauthn.get", **client):
        assert o["userVerification"] == "required" and not o.get("allowCredentials")
        data = self._data(rp_id or o["rpId"], verified)
        cd = CollectedClientData.create(kind, o["challenge"], origin, **client)
        sig = self.key.sign(bytes(data) + cd.hash, ec.ECDSA(hashes.SHA256()))
        return self._wrap({"clientDataJSON": websafe_encode(cd),
                           "authenticatorData": websafe_encode(bytes(data)),
                           "signature": websafe_encode(sig),
                           "userHandle": websafe_encode(self.user)})  # fmt: skip

    def _wrap(self, response):
        cid = websafe_encode(self.cid)
        return {"id": cid, "rawId": cid, "type": "public-key", "response": response}


class Ops:
    """A God Mode app plus as many separate browsers as a test needs."""

    def __init__(self, tmp_path: Path, **gm):
        self.dir = tmp_path
        self.ledger = ledger = _historical_ledger(tmp_path)
        store = ce.EventStore(tmp_path / "commerce_events.sqlite3")
        self.settings = gmod.GodModeSettings(**{"login_secret": SECRET, "origin": ORIGIN, **gm})
        app = gmod.create_app(store, tmp_path / "web_read.sqlite3", ledger, self.settings)
        self.app = Starlette(routes=[Mount("/ops", app=app)])
        self.path = tmp_path / pk.DB_NAME

    def browser(self) -> TestClient:
        return TestClient(self.app, base_url=ORIGIN, follow_redirects=False)

    def sql(self, q: str, *args):
        with sqlite3.connect(self.path) as db:
            return db.execute(q, args).fetchall()

    def link(self, capsys, *flags) -> str:
        env = {"READ_DATA_DIR": str(self.dir), "GODMODE_ORIGIN": ORIGIN}
        assert pk.main(["enroll-link", *flags], env) == 0
        url = next(x for x in capsys.readouterr().out.split() if x.startswith("https://"))
        assert url.startswith(f"{ORIGIN}/ops/enroll#")
        return urlsplit(url).fragment


def _post(c, path, body=None, csrf="", **headers):
    return c.post(f"/ops{path}", json=body or {}, headers={**JSON, "x-csrf": csrf, **headers})


def _enroll(c, device, code="", csrf="", label="Mac", **kw):
    r = _post(c, "/passkeys/options", {"code": code}, csrf)
    if r.status_code != 200:
        return r
    cred = device.create(r.json()["publicKey"], **kw)
    return _post(c, "/passkeys/verify", {"code": code, "label": label, "credential": cred}, csrf)


def _sign_in(c, device, **kw):
    o = _post(c, "/login/options")
    assert o.status_code == 200
    return _post(c, "/login/verify", {"credential": device.get(o.json()["publicKey"], **kw)})


def _secret_login(c, secret=SECRET):
    c.get("/ops/login")
    return c.post("/ops/login", data={"secret": secret, "csrf": c.cookies.get("gm_csrf")})


@pytest.fixture
def ops(tmp_path, monkeypatch):
    monkeypatch.setattr(gmod, "THROTTLE_DELAY_S", 0)
    return Ops(tmp_path)


@pytest.fixture
def mac(ops, capsys):
    """An enrolled device."""
    device = Device(synced=True)
    assert _enroll(ops.browser(), device, ops.link(capsys)).status_code == 200
    return device


# -- the everyday path ----------------------------------------------------------------------------


def test_sign_in_with_a_passkey_opens_the_dashboard_and_lasts_across_pages(ops, mac):
    c = ops.browser()
    page = c.get("/ops/login").text
    assert "Sign in with passkey" in page
    r = _sign_in(c, mac)
    assert r.status_code == 200
    cookie = next(h for h in r.headers.get_list("set-cookie") if h.startswith(gmod.COOKIE)).lower()
    for flag in ("httponly", "secure", "samesite=strict", "path=/ops", "max-age=28800"):
        assert flag in cookie
    for path in ("/ops/", "/ops/", "/ops/transactions", "/ops/export", "/ops/security"):
        got = c.get(path)
        assert got.status_code == 200 and got.headers["cache-control"] == "no-store"
    assert c.get("/ops/login").headers["location"] == "/ops/"  # already signed in


def test_session_tokens_and_codes_are_never_stored(ops, mac, capsys):
    c = ops.browser()
    _sign_in(c, mac)
    code = ops.link(capsys)
    raw = ops.path.read_bytes()
    assert c.cookies.get(gmod.COOKIE).encode() not in raw and code.encode() not in raw
    assert ops.path.stat().st_mode & 0o077 == 0


# -- who may add a passkey ------------------------------------------------------------------------


def test_nobody_can_enroll_without_a_live_code_or_a_fresh_passkey_session(ops, capsys):
    c = ops.browser()
    assert _enroll(c, Device()).status_code == 401
    assert _enroll(c, Device(), "guess" * 9).status_code == 401
    assert _secret_login(c).status_code == 303  # the old secret signs in, but can't enroll
    csrf = c.get("/ops/security").text.split('data-csrf="')[1].split('"')[0]
    r = _enroll(c, Device(), csrf=csrf)
    assert r.status_code == 403 and r.json()["error"] == "fresh_sign_in_required"
    assert ops.sql("SELECT COUNT(*) FROM credentials") == [(0,)]


def test_the_enrollment_link_works_once_expires_and_is_replaced(ops, capsys):
    first = ops.link(capsys)
    second = ops.link(capsys)
    assert _enroll(ops.browser(), Device(), first).status_code == 401  # replaced by the newer one
    c = ops.browser()
    assert _enroll(c, Device(), second).status_code == 200
    assert c.get("/ops/").status_code == 200  # enrolling signs this browser in
    assert _enroll(ops.browser(), Device(), second).status_code == 401  # used
    third = ops.link(capsys)
    ops.sql("UPDATE enroll_codes SET expires_at=?", time.time() - 1)
    assert _enroll(ops.browser(), Device(), third).status_code == 401  # expired
    assert ops.sql("SELECT COUNT(*) FROM credentials") == [(1,)]


def test_a_code_spent_mid_ceremony_registers_only_one_passkey(ops, capsys):
    code, a, b = ops.link(capsys), ops.browser(), ops.browser()
    da, db = Device(), Device()
    oa = _post(a, "/passkeys/options", {"code": code}).json()["publicKey"]
    ob = _post(b, "/passkeys/options", {"code": code}).json()["publicKey"]
    ok = _post(a, "/passkeys/verify", {"code": code, "credential": da.create(oa)})
    late = _post(b, "/passkeys/verify", {"code": code, "credential": db.create(ob)})
    assert (ok.status_code, late.status_code) == (200, 401)


@pytest.mark.parametrize("bad", [
    {"origin": "https://evil.test"}, {"origin": "https://sub.ops.test"}, {"verified": False},
    {"cross_origin": True, "top_origin": "https://evil.test"},
])  # fmt: skip
def test_a_bad_registration_is_refused_and_does_not_waste_the_link(ops, capsys, bad):
    code = ops.link(capsys)
    assert _enroll(ops.browser(), Device(), code, **bad).status_code == 401
    assert _enroll(ops.browser(), Device(), code).status_code == 200


def test_a_signed_in_operator_adds_a_backup_and_must_be_fresh(ops, mac, monkeypatch):
    c, backup = ops.browser(), Device()
    csrf = _sign_in(c, mac).json()["csrf"]
    assert _enroll(c, backup, csrf="wrong").status_code == 403
    assert _enroll(c, backup, csrf=csrf, label="  Backup\n\x00key  ").status_code == 200
    assert _sign_in(ops.browser(), backup).status_code == 200
    assert "Backupkey" in c.get("/ops/security").text
    monkeypatch.setattr(gmod, "FRESH_S", 0)
    for path in ("/passkeys/options", "/passkeys/rename", "/passkeys/remove", "/legacy/disable"):
        assert _post(c, path, csrf=csrf).json()["error"] == "fresh_sign_in_required"
    assert c.get("/ops/").status_code == 200  # reading still works


# -- what a sign-in must prove --------------------------------------------------------------------


@pytest.mark.parametrize("bad", [
    {"origin": "https://evil.test"}, {"origin": "http://ops.test"},
    {"origin": "https://sub.ops.test"}, {"rp_id": "evil.test"}, {"verified": False},
    {"kind": "webauthn.create"}, {"cross_origin": True},
])  # fmt: skip
def test_a_wrong_origin_rp_type_or_missing_verification_is_refused(ops, mac, bad):
    c = ops.browser()
    r = _sign_in(c, mac, **bad)
    assert r.status_code == 401 and gmod.COOKIE not in c.cookies
    assert c.get("/ops/").status_code == 303


def test_unknown_passkeys_forged_signatures_and_garbage_are_refused(ops, mac):
    stranger = Device()
    stranger.user = mac.user
    assert _sign_in(ops.browser(), stranger).status_code == 401
    stranger.cid = mac.cid  # claims the real credential id, signs with another key
    assert _sign_in(ops.browser(), stranger).status_code == 401
    other = Device()
    other.key, other.cid, other.user = mac.key, mac.cid, b"someone else"
    assert _sign_in(ops.browser(), other).status_code == 401
    c = ops.browser()
    for junk in (None, {}, [], "x", {"id": "a", "rawId": "a", "response": {}}):
        _post(c, "/login/options")
        assert _post(c, "/login/verify", {"credential": junk}).status_code in (401, 429)
    assert c.post("/ops/login/verify", content=b"[1]", headers=JSON).status_code == 400
    big = c.post("/ops/login/verify", content=b"x" * (gmod.MAX_JSON + 1), headers=JSON)
    assert big.status_code == 413


def test_a_challenge_is_used_once_expires_and_stays_with_its_browser(ops, mac):
    c = ops.browser()
    o = _post(c, "/login/options").json()["publicKey"]
    token, cred = c.cookies.get(gmod.CEREMONY_COOKIE), mac.get(o)
    assert _post(ops.browser(), "/login/verify", {"credential": cred}).status_code == 401
    assert _post(c, "/login/verify", {"credential": cred}).status_code == 200
    replay = ops.browser()
    replay.cookies.set(gmod.CEREMONY_COOKIE, token, domain="ops.test", path="/ops")
    assert _post(replay, "/login/verify", {"credential": cred}).status_code == 401
    # A challenge answered wrongly is spent too.
    o = _post(c, "/login/options").json()["publicKey"]
    assert _post(c, "/login/verify", {"credential": {}}).status_code == 401
    assert _post(c, "/login/verify", {"credential": mac.get(o)}).status_code == 401
    # An answer to another challenge, or to an expired one, is refused.
    ops.sql("DELETE FROM audit")  # not testing the throttle here
    _post(c, "/login/options")
    assert _post(c, "/login/verify", {"credential": mac.get(o)}).status_code == 401
    o = _post(c, "/login/options").json()["publicKey"]
    ops.sql("UPDATE ceremonies SET expires_at=?", time.time() - 1)
    assert _post(c, "/login/verify", {"credential": mac.get(o)}).status_code == 401


def test_a_cloned_authenticator_is_caught_by_its_counter(ops, capsys):
    key = Device(counts=True)
    assert _enroll(ops.browser(), key, ops.link(capsys)).status_code == 200
    assert _sign_in(ops.browser(), key).status_code == 200
    key.count = 0  # a copy made earlier
    assert _sign_in(ops.browser(), key).status_code == 401


def test_requests_from_other_sites_are_refused(ops, mac):
    c = ops.browser()
    csrf = _sign_in(c, mac).json()["csrf"]
    for path in ("/login/options", "/login/verify", "/passkeys/options", "/passkeys/verify",
                 "/passkeys/rename", "/passkeys/remove", "/sessions/end-all",
                 "/legacy/disable"):  # fmt: skip
        assert _post(c, path, csrf=csrf, origin="https://evil.test").status_code == 403
        assert c.post(f"/ops{path}", json={}, headers={"x-csrf": csrf}).status_code == 403
        assert c.get(f"/ops{path}").status_code == 404
        if path.startswith(("/sessions", "/legacy")):
            assert _post(c, path).status_code == 403  # no CSRF token


def test_failures_are_slowed_and_unfinished_sign_ins_capped_without_a_lockout(ops, mac):
    c = ops.browser()
    codes = [_sign_in(c, mac, verified=False).status_code for _ in range(7)]
    assert codes == [401] * 5 + [429] * 2
    assert _sign_in(c, mac).status_code == 200  # the real passkey still works
    opened = [_post(c, "/login/options").status_code for _ in range(pk.CEREMONIES_PER_SOURCE + 1)]
    assert opened[-1] == 429
    elsewhere = {"cf-connecting-ip": "9.9.9.9"}
    assert _post(ops.browser(), "/login/options", **elsewhere).status_code == 200


# -- sessions -------------------------------------------------------------------------------------


def test_every_privileged_route_refuses_a_visitor(ops, mac):
    c = ops.browser()
    for path in ("/ops/", "/ops/transactions", "/ops/transactions/x", "/ops/reconciliation",
                 "/ops/export", "/ops/security"):  # fmt: skip
        r = c.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/ops/login" and not r.content
    for path in ("/ops/export.json", "/ops/api/summary", "/ops/api/health"):
        assert c.get(path).status_code == 401
    for path in ("/passkeys/rename", "/passkeys/remove", "/sessions/end-all", "/legacy/disable"):
        assert _post(c, path).status_code == 401


def test_every_route_is_either_known_public_or_refuses_a_visitor(ops):
    """A route added later without a session check fails here."""
    public = {"/login", "/login/options", "/login/verify", "/enroll", "/static/{name:str}"}
    c = ops.browser()
    seen = 0
    for route in ops.app.routes[0].app.routes:
        if route.path in public:
            continue
        path = "/ops" + route.path.replace("{pid:str}", "x")
        r = c.get(path) if "GET" in route.methods else _post(c, path.removeprefix("/ops"))
        # /api/archive is 404 until its own token is configured
        assert r.status_code in (303, 401) or route.path == "/api/archive", route.path
        seen += 1
    assert seen >= 15


@pytest.mark.parametrize("column, age", [("created_at", 8 * 3600), ("last_seen_at", 3600)])
def test_sessions_end_after_eight_hours_or_an_idle_hour(ops, mac, column, age):
    c = ops.browser()
    ops.sql("DELETE FROM sessions")  # the one enrolling opened
    _sign_in(c, mac)
    ops.sql(f"UPDATE sessions SET {column}={column}-?", age - 60)
    assert c.get("/ops/").status_code == 200
    if column == "last_seen_at":
        ops.sql("UPDATE sessions SET last_seen_at=?", time.time() - 60)
    ops.sql(f"UPDATE sessions SET {column}={column}-?", age)
    assert c.get("/ops/").status_code == 303 and c.get("/ops/api/summary").status_code == 401
    assert ops.sql("SELECT COUNT(*) FROM sessions") == [(0,)]


def test_an_open_tabs_polling_does_not_keep_a_session_alive(ops, mac):
    c = ops.browser()
    _sign_in(c, mac)
    ops.sql("UPDATE sessions SET last_seen_at=last_seen_at-600")
    before = ops.sql("SELECT last_seen_at FROM sessions")
    assert c.get("/ops/api/summary").status_code == 200
    assert ops.sql("SELECT last_seen_at FROM sessions") == before
    c.get("/ops/")
    assert ops.sql("SELECT last_seen_at FROM sessions") > before


def test_signing_in_replaces_the_token_and_a_planted_one_is_worthless(ops, mac):
    c = ops.browser()
    c.cookies.set(gmod.COOKIE, "planted", domain="ops.test", path="/ops")
    _sign_in(c, mac)
    first = [x.value for x in c.cookies.jar if x.name == gmod.COOKIE and x.value != "planted"]
    fixed = ops.browser()
    fixed.cookies.set(gmod.COOKIE, "planted", domain="ops.test", path="/ops")
    assert fixed.get("/ops/").status_code == 303
    b = ops.browser()
    _sign_in(b, mac)
    old = b.cookies.get(gmod.COOKIE)
    _sign_in(b, mac)
    assert b.cookies.get(gmod.COOKIE) not in (old, *first)
    stale = ops.browser()
    stale.cookies.set(gmod.COOKIE, old, domain="ops.test", path="/ops")
    assert stale.get("/ops/").status_code == 303  # rotation ended the previous session


def test_signing_out_ends_the_session_on_the_server(ops, mac):
    c, other = ops.browser(), ops.browser()
    csrf = _sign_in(c, mac).json()["csrf"]
    _sign_in(other, mac)
    copied = c.cookies.get(gmod.COOKIE)
    assert c.post("/ops/logout", data={"csrf": csrf}).status_code == 303
    thief = ops.browser()
    thief.cookies.set(gmod.COOKIE, copied, domain="ops.test", path="/ops")
    assert thief.get("/ops/").status_code == 303
    assert other.get("/ops/").status_code == 200
    c = ops.browser()
    csrf = _sign_in(c, mac).json()["csrf"]
    assert _post(c, "/sessions/end-all", csrf=csrf).status_code == 200
    assert other.get("/ops/").status_code == 303 and c.get("/ops/").status_code == 303


def test_sessions_and_passkeys_survive_a_restart(ops, mac):
    c = ops.browser()
    _sign_in(c, mac)
    again = Ops.__new__(Ops)
    store = ce.EventStore(ops.dir / "commerce_events.sqlite3")
    app = gmod.create_app(store, ops.dir / "web_read.sqlite3", ops.ledger, ops.settings)
    again.app = Starlette(routes=[Mount("/ops", app=app)])
    c2 = again.browser()
    c2.cookies.set(gmod.COOKIE, c.cookies.get(gmod.COOKIE), domain="ops.test", path="/ops")
    assert c2.get("/ops/security").status_code == 200
    assert _sign_in(again.browser(), mac).status_code == 200


# -- managing passkeys ----------------------------------------------------------------------------


def test_removing_a_passkey_ends_its_sessions_and_the_last_one_stays(ops, mac):
    c, phone, pc = ops.browser(), ops.browser(), Device()
    csrf = _sign_in(c, mac).json()["csrf"]
    assert _enroll(c, pc, csrf=csrf, label="<b>PC</b>").status_code == 200
    assert "<b>PC</b>" not in c.get("/ops/security").text  # names are escaped
    assert _sign_in(phone, pc).status_code == 200
    pc_id, mac_id = websafe_encode(pc.cid), websafe_encode(mac.cid)
    assert _post(c, "/passkeys/rename", {"id": pc_id, "label": "Desk"}, csrf).status_code == 200
    assert "Desk" in c.get("/ops/security").text
    assert _post(c, "/passkeys/rename", {"id": "nope", "label": "x"}, csrf).status_code == 404
    assert _post(c, "/passkeys/remove", {"id": pc_id}, csrf).status_code == 200
    assert phone.get("/ops/").status_code == 303  # signed out at once
    assert _sign_in(phone, pc).status_code == 401
    last = _post(c, "/passkeys/remove", {"id": mac_id}, csrf)
    assert last.status_code == 409 and last.json()["error"] == "last_passkey"
    assert _sign_in(ops.browser(), mac).status_code == 200


def test_recovery_from_the_host_adds_a_device_and_reset_removes_the_rest(ops, mac, capsys):
    thief, new = ops.browser(), Device()
    _sign_in(thief, mac)
    c = ops.browser()
    assert _enroll(c, new, ops.link(capsys)).status_code == 200  # lost device: just add one
    assert thief.get("/ops/").status_code == 200
    code = ops.link(capsys, "--reset")  # stolen device: remove everything first
    assert thief.get("/ops/").status_code == 303 and _sign_in(thief, mac).status_code == 401
    last = Device()
    assert _enroll(ops.browser(), last, code).status_code == 200
    assert _sign_in(ops.browser(), last).status_code == 200


def test_the_audit_trail_names_events_without_secrets(ops, mac, capsys):
    c = ops.browser()
    _sign_in(c, mac, verified=False)
    _sign_in(c, mac)
    _secret_login(ops.browser())
    kinds = {(k, ok) for k, ok in ops.sql("SELECT kind, ok FROM audit")}
    assert {("enroll_link", 1), ("passkey_add", 1), ("passkey_login", 0), ("passkey_login", 1),
            ("secret_login", 1)} <= kinds  # fmt: skip
    text = json.dumps(ops.sql("SELECT * FROM audit"))
    assert SECRET not in text and c.cookies.get(gmod.COOKIE) not in text
    assert "Passkey sign-in" in c.get("/ops/security").text


# -- the old secret -------------------------------------------------------------------------------


def _backup(c, device, csrf, ops):
    """Add a second passkey and prove it by signing in."""
    assert _enroll(c, device, csrf=csrf, label="Backup").status_code == 200
    assert _sign_in(ops.browser(), device).status_code == 200


def test_the_old_secret_works_until_turned_off_then_never_again(ops, mac):
    old, c = ops.browser(), ops.browser()
    assert _secret_login(old).status_code == 303 and old.get("/ops/").status_code == 200
    assert "Turn off" not in old.get("/ops/security").text
    csrf = _sign_in(c, mac).json()["csrf"]
    early = _post(c, "/legacy/disable", csrf=csrf)
    assert early.status_code == 409 and early.json()["error"] == "no_backup"
    _backup(c, Device(), csrf, ops)
    assert "Turn off the old access secret" in c.get("/ops/security").text
    assert _post(c, "/legacy/disable", csrf=csrf).status_code == 200
    assert old.get("/ops/").status_code == 303  # its open session ends too
    assert _secret_login(old).status_code == 401
    assert "Access secret" not in c.get("/ops/security").text
    assert 'name="secret"' not in ops.browser().get("/ops/login").text
    assert c.get("/ops/").status_code == 200


def _seven_days_pass(ops):
    ops.sql("UPDATE meta SET value=? WHERE key='backup_proven_at'",
            str(time.time() - gmod.LEGACY_GRACE_S))  # fmt: skip


def test_the_old_secret_ends_by_itself_only_after_a_backup_has_signed_in(ops, mac):
    started = "SELECT COUNT(*) FROM meta WHERE key='backup_proven_at'"
    c, backup = ops.browser(), Device()
    csrf = _sign_in(c, mac).json()["csrf"]
    _sign_in(c, mac)  # the same passkey twice proves nothing more
    csrf = _sign_in(c, mac).json()["csrf"]
    assert _enroll(c, backup, csrf=csrf).status_code == 200
    assert ops.sql(started) == [(0,)]  # registered, but never used: not proven
    assert _sign_in(ops.browser(), backup).status_code == 200
    assert ops.sql(started) == [(1,)]
    assert _secret_login(ops.browser()).status_code == 303
    # The backup is removed before the week is up: no proven way back in, so no cutoff.
    bid = websafe_encode(backup.cid)
    assert _post(c, "/passkeys/remove", {"id": bid}, csrf).status_code == 200
    _seven_days_pass(ops)
    assert _secret_login(ops.browser()).status_code == 303
    _backup(c, Device(), csrf, ops)
    assert _secret_login(ops.browser()).status_code == 401
    assert ("secret_disabled", "automatic") in ops.sql("SELECT kind, detail FROM audit")
    ops.sql("DELETE FROM credentials WHERE label='Backup'")
    assert _secret_login(ops.browser()).status_code == 401  # once off, off for good


@pytest.mark.parametrize("lost", [pk.DB_NAME, "commerce_events.sqlite3"])
@pytest.mark.parametrize("how", ["button", "automatic"])
def test_losing_either_file_does_not_bring_the_old_secret_back(ops, mac, lost, how):
    c = ops.browser()
    csrf = _sign_in(c, mac).json()["csrf"]
    _backup(c, Device(), csrf, ops)
    if how == "button":
        assert _post(c, "/legacy/disable", csrf=csrf).status_code == 200
    else:
        _seven_days_pass(ops)
        assert _secret_login(ops.browser()).status_code == 401
    (ops.dir / lost).unlink()
    store = ce.EventStore(ops.dir / "commerce_events.sqlite3")
    app = gmod.create_app(store, ops.dir / "web_read.sqlite3", ops.ledger, ops.settings)
    c = TestClient(Starlette(routes=[Mount("/ops", app=app)]), base_url=ORIGIN,
                   follow_redirects=False)  # fmt: skip
    assert _secret_login(c).status_code == 401
    assert 'name="secret"' not in c.get("/ops/login").text


def test_an_older_build_refuses_the_retired_secret_too(ops, mac):
    """A rollback restores the old build and its old variables but not the disk. Older builds call
    log_access("login", True, ...) before they open a session."""
    store = ce.EventStore(ops.dir / "commerce_events.sqlite3")
    store.log_access("login", True, "x")  # allowed until the secret is retired
    c = ops.browser()
    csrf = _sign_in(c, mac).json()["csrf"]
    _backup(c, Device(), csrf, ops)
    assert _post(c, "/legacy/disable", csrf=csrf).status_code == 200
    old_build = ce.EventStore(ops.dir / "commerce_events.sqlite3")
    with pytest.raises(sqlite3.IntegrityError, match="retired"):
        old_build.log_access("login", True, "x")
    old_build.log_access("login", False, "x")  # everything else is still recorded
    old_build.log_access("export_view", True, "x")
    assert old_build.append("delivered", purchase_id="p1")  # payment events are untouched


def test_every_page_says_what_is_left_until_the_variable_is_deleted(tmp_path, capsys):
    ops, mac, c = Ops(tmp_path, secret_set=True), Device(), None
    assert _enroll(ops.browser(), mac, ops.link(capsys)).status_code == 200
    c = ops.browser()
    csrf = _sign_in(c, mac).json()["csrf"]
    assert "Sign in once with each of two" in c.get("/ops/").text
    _backup(c, Device(), csrf, ops)
    assert "Turn it off in Security" in c.get("/ops/transactions").text
    _post(c, "/legacy/disable", csrf=csrf)
    for path in ("/ops/", "/ops/reconciliation", "/ops/export", "/ops/security"):
        assert "GODMODE_LOGIN_SECRET is still set" in c.get(path).text
    assert "GODMODE_LOGIN_SECRET" not in ops.browser().get("/ops/login").text  # visitors: no hint
    env = {"GODMODE_PASSKEYS": "1", "GODMODE_ORIGIN": ORIGIN}
    done = gmod.GodModeSettings.from_env(env)
    assert not done.secret_set and gmod.GodModeSettings.from_env(
        {**env, "GODMODE_LOGIN_SECRET": SECRET}).secret_set  # fmt: skip
    app = gmod.create_app(ce.EventStore(tmp_path / "commerce_events.sqlite3"),
                          tmp_path / "web_read.sqlite3", ops.ledger, done)  # fmt: skip
    after = TestClient(Starlette(routes=[Mount("/ops", app=app)]), base_url=ORIGIN)
    after.cookies.set(gmod.COOKIE, c.cookies.get(gmod.COOKIE), domain="ops.test", path="/ops")
    page = after.get("/ops/")
    assert page.status_code == 200 and "old access secret" not in page.text


def test_old_secret_sessions_last_an_hour(ops):
    c = ops.browser()
    _secret_login(c)
    ops.sql("UPDATE sessions SET created_at=created_at-3601")
    assert c.get("/ops/").status_code == 303


def test_the_archive_token_is_untouched_by_the_move(tmp_path, capsys):
    ops = Ops(tmp_path, archive_token=ARCHIVE, login_secret=None)
    hdr = {"Authorization": f"Bearer {ARCHIVE}"}
    assert ops.browser().get("/ops/api/archive", headers=hdr).status_code == 200
    assert _secret_login(ops.browser(), "").status_code == 401  # no secret: "" is not one
    assert "one-time link" in ops.browser().get("/ops/login").text


# -- configuration --------------------------------------------------------------------------------


def test_settings_for_the_move_and_after_it():
    env = {"GODMODE_LOGIN_SECRET": SECRET, "RENDER_EXTERNAL_URL": "https://Svc.example.com/"}
    g = gmod.GodModeSettings.from_env(env)
    assert g.login_secret == SECRET and g.origin == "https://svc.example.com"
    g = gmod.GodModeSettings.from_env({**env, "GODMODE_PASSKEYS": "1"})
    assert g.login_secret is None and g.origin  # passkeys only: the secret is ignored
    with pytest.raises(RuntimeError):
        gmod.GodModeSettings.from_env({"GODMODE_PASSKEYS": "1"})
    for bad in ("http://ops.test", "ops.test", "https://ops.test/path"):
        with pytest.raises(RuntimeError):
            gmod.GodModeSettings.from_env({**env, "GODMODE_ORIGIN": bad})


def test_without_the_library_the_old_secret_still_works_but_passkeys_only_fails_closed(
    tmp_path, monkeypatch
):
    monkeypatch.setitem(sys.modules, "fido2.server", None)
    with pytest.raises(ImportError):
        Ops(tmp_path / "a", login_secret=None)
    ops = Ops(tmp_path / "b")
    assert _secret_login(ops.browser()).status_code == 303
    assert _post(ops.browser(), "/login/options").status_code == 403


def test_the_production_origin_mounts_with_passkeys_only(tmp_path):
    from types import SimpleNamespace

    settings = _historical_ledger(tmp_path)
    store = ce.EventStore(tmp_path / "commerce_events.sqlite3")
    state = SimpleNamespace(commerce_events=store, ledger_path=tmp_path / "web_read.sqlite3")
    web_read = (SimpleNamespace(state=state), settings)
    mount = _cohost().godmode_from_env
    assert mount(web_read, {"GODMODE_PASSKEYS": "1", "GODMODE_ORIGIN": ORIGIN}) is not None
    assert mount(web_read, {"GODMODE_PASSKEYS": "1"}) is None  # no origin: not half-open


def test_the_host_command_finds_the_services_file_or_says_why(tmp_path, capsys):
    env = {"BG_DATA_DIR": str(tmp_path / "hosted"), "RENDER_EXTERNAL_URL": ORIGIN}
    assert pk.db_path(env) == tmp_path / "web-read" / pk.DB_NAME
    assert pk.main(["enroll-link"], env) == 1  # never creates a stray file
    assert "does not exist" in capsys.readouterr().err and not pk.db_path(env).exists()
    assert pk.main(["enroll-link"], {"READ_DATA_DIR": str(tmp_path)}) == 1
