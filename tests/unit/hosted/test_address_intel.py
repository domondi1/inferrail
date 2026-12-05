"""Machine Economy Intelligence: the free Open Machine Economy Index and the paid address profile.

Proves: a snapshot is only installed with a valid, fresh HMAC signature and passing checks; a
published snapshot id is never replaced by different content (history is append-only) and older
snapshots stay retrievable; the index and its snapshots are free and CORS-readable; an address
with no observed activity is answered free before any offer; an observed address gets the offer,
then the profile (per-chain template merged, deterministic hash, receipt) and settles once; the
path form /v1/address/0x... is the same product; a retry never pays twice; the sales ledger
never holds the address; free usage is counted without addresses or IPs; and the mounting rules.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import sqlite3
import sys
import time
import types
import zlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.routing import Mount

pytest.importorskip("x402")
pytest.importorskip("eth_account")

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _x402_fake_facilitator import (  # noqa: E402
    FakeFacilitator,
    decode_payment_required,
    sign_payment,
)
from eth_account import Account  # noqa: E402
from test_web_read import svc  # noqa: E402
from test_web_search import ROOT, _load  # noqa: E402

intel = _load("machine_intel_service", ROOT / "hosted" / "machine_intel" / "service.py")
cohost = _load("budget_gateway_cohost_intel", ROOT / "hosted" / "budget_gateway" / "cohost.py")
PAY_TO = "0x" + "7" * 40
SECRET = b"i" * 32
UPLOAD = b"u" * 32
BUYER = "0x1234567890abcdef1234567890abcdef12345678"
SELLER = "0x" + "ab" * 20
NOBODY = "0x" + "cd" * 20


def _profile(addr: str, chain: str, actor: str, gross: float) -> dict:
    role = "seller" if actor == "payment_recipient" else "buyer"
    block = {"purchases": 10, "gross_usd": gross, "moderate_usd": gross, "conservative_usd": gross}
    return {"address": addr, "chain": chain,
            "classification": {"actor_type": actor, "confidence": "high",
                               "basis": ["test"]},
            "roles": [role], "buyer": block if role == "buyer" else None,
            "seller": block if role == "seller" else None, "patterns": [],
            "observable_reliability": {}}  # fmt: skip


RECENT = time.strftime("%Y-%m-%dT00:00:00Z", time.gmtime(time.time() - 8 * 86400))
TEMPLATE = {
    "$schema": intel.PROFILE_SCHEMA_URL, "network": "eip155:8453",
    "evidence": {"rail": "x402 exact (EIP-3009 USDC) on Base"},
    "freshness": {"snapshot_id": "2026-11-30", "observed_through": RECENT},
    "coverage": "test coverage",
    "methodology_version": "1.0.0", "limitations": ["x"], "unknown": ["y"], "observed": True,
}  # fmt: skip


def snapshot(path: Path, sid: str = "2026-11-30", extra: dict | None = None) -> bytes:
    """A gzipped snapshot in the builder's format (build_intel.py write_store)."""
    if path.exists():
        path.unlink()
    db = sqlite3.connect(path)
    db.executescript("CREATE TABLE profiles (chain TEXT, address TEXT, body BLOB, "
                     "PRIMARY KEY (chain, address)) WITHOUT ROWID;"
                     "CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);")  # fmt: skip
    rows = [("base", BUYER, _profile(BUYER, "base", "recurring_payer", 18.7)),
            ("base", SELLER, _profile(SELLER, "base", "payment_recipient", 500.0))]  # fmt: skip
    db.executemany("INSERT INTO profiles VALUES (?, ?, ?)",
                   [(c, a, zlib.compress(json.dumps(p).encode())) for c, a, p in rows])  # fmt: skip
    index = {"snapshot_id": sid, "headline": {"gross_usd_30d": 1000}, **(extra or {})}
    templates = {"base": TEMPLATE}
    db.executemany("INSERT INTO meta VALUES (?, ?)", [
        ("snapshot_id", sid), ("methodology_version", "1.0.0"), ("profiles", "2"),
        ("index", json.dumps(index)), ("templates", json.dumps(templates))])  # fmt: skip
    db.commit()
    db.close()
    return gzip.compress(path.read_bytes())


def _upload(c: TestClient, body: bytes, secret: bytes = UPLOAD, ts: int | None = None):
    t, sig = intel.sign_upload(secret, body, ts)
    return c.post("/intel/ops/v1/snapshot", content=body,
                  headers={"x-intel-timestamp": t, "x-intel-signature": sig})  # fmt: skip


def _client(tmp_path: Path, fac: FakeFacilitator | None = None, paid: bool = True):
    store = intel.Store(tmp_path / "intel")
    usage = intel._Usage(tmp_path / "usage.sqlite3")
    task_app = None
    if paid:
        settings = svc.Settings(pay_to=PAY_TO, resource_url="http://testserver/intel/v1/address",
                                data_dir=tmp_path / "sales", operator_token="op",
                                mount_prefix="/intel", allow_get=True)  # fmt: skip
        task = intel.intel_task(svc, SECRET, store)
        task_app = svc.create_app(settings, facilitator=fac or FakeFacilitator(), task=task)
    app = intel.intel_app(task_app, store, UPLOAD, "/intel", {"index-v1.json": b"{}"}, usage,
                          operator_token="op")  # fmt: skip
    return TestClient(Starlette(routes=[Mount("/intel", app=app)])), store


def _loaded(tmp_path: Path, fac: FakeFacilitator | None = None):
    c, store = _client(tmp_path, fac)
    assert _upload(c, snapshot(tmp_path / "snap.sqlite3")).status_code == 200
    return c, store


def _buy(c: TestClient, body: dict, account=None):
    unpaid = c.post("/intel/v1/address", json=body)
    assert unpaid.status_code == 402, unpaid.text
    signed = sign_payment(decode_payment_required(unpaid), account)
    return c.post("/intel/v1/address", json=body, headers={"PAYMENT-SIGNATURE": signed.header})


# ---- snapshot upload and the free index ----------------------------------------------------


def test_a_signed_snapshot_is_installed_and_the_index_is_free(tmp_path):
    c, store = _client(tmp_path)
    assert c.get("/intel/v1/index").status_code == 503  # nothing uploaded yet
    r = _upload(c, snapshot(tmp_path / "s.sqlite3"))
    assert r.status_code == 200 and r.json()["profiles"] == 2
    assert r.json()["serving"] == "2026-11-30" and store.snapshot_id == "2026-11-30"
    idx = c.get("/intel/v1/index")
    assert idx.status_code == 200 and idx.json()["headline"]["gross_usd_30d"] == 1000
    assert idx.headers["access-control-allow-origin"] == "*"
    assert "payment-required" not in idx.headers
    assert c.get("/intel/v1/index/snapshots").json()["snapshots"][0]["snapshot_id"] == "2026-11-30"
    assert c.get("/intel/v1/index/2026-11-30").json()["snapshot_id"] == "2026-11-30"
    assert c.get("/intel/v1/index/2020-01-01").status_code == 404
    assert c.get("/intel/v1/schema/index-v1.json").status_code == 200


@pytest.mark.parametrize("secret,skew", [(b"w" * 32, 0), (UPLOAD, -3600)])
def test_an_unsigned_or_stale_upload_is_refused(tmp_path, secret, skew):
    c, store = _client(tmp_path)
    r = _upload(c, snapshot(tmp_path / "s.sqlite3"), secret, int(time.time()) + skew)
    assert r.status_code == 401 and store.snapshot_id is None


def test_a_malformed_snapshot_is_refused_and_the_current_one_keeps_serving(tmp_path):
    c, store = _loaded(tmp_path)
    assert _upload(c, b"not gzip").status_code == 422
    assert _upload(c, gzip.compress(b"not sqlite")).status_code == 422
    assert store.snapshot_id == "2026-11-30" and c.get("/intel/v1/index").status_code == 200


def test_history_is_append_only(tmp_path):
    c, store = _loaded(tmp_path)
    changed = snapshot(tmp_path / "s2.sqlite3", extra={"note": "revised"})
    assert _upload(c, changed).status_code == 409  # same id, different content
    same = snapshot(tmp_path / "s3.sqlite3")
    assert _upload(c, same).status_code == 200  # an identical re-upload is idempotent
    newer = snapshot(tmp_path / "s4.sqlite3", sid="2026-12-07")
    assert _upload(c, newer).json()["serving"] == "2026-12-07"
    ids = [s["snapshot_id"] for s in c.get("/intel/v1/index/snapshots").json()["snapshots"]]
    assert ids == ["2026-12-07", "2026-11-30"]
    assert c.get("/intel/v1/index/2026-11-30").json()["snapshot_id"] == "2026-11-30"
    older = snapshot(tmp_path / "s5.sqlite3", sid="2026-11-23")
    assert _upload(c, older).json()["serving"] == "2026-12-07"  # a backfill never takes over


def test_a_lookup_is_a_primary_key_search_not_a_scan(tmp_path):
    snapshot(tmp_path / "s.sqlite3")
    db = sqlite3.connect(tmp_path / "s.sqlite3")
    plan = " ".join(r[-1] for r in db.execute("EXPLAIN QUERY PLAN " + intel.LOOKUP_SQL, (BUYER,)))
    assert "USING PRIMARY KEY" in plan and "SCAN" not in plan


def test_a_restart_serves_the_last_installed_snapshot(tmp_path):
    _loaded(tmp_path)
    assert intel.Store(tmp_path / "intel").snapshot_id == "2026-11-30"


def test_the_upload_route_is_off_without_a_secret(tmp_path):
    store = intel.Store(tmp_path / "intel")
    app = intel.intel_app(None, store, None, "/intel", {}, intel._Usage(tmp_path / "u.sqlite3"))
    c = TestClient(Starlette(routes=[Mount("/intel", app=app)]))
    assert _upload(c, snapshot(tmp_path / "s.sqlite3")).status_code == 404


# ---- the paid profile ------------------------------------------------------------------------


def test_an_unobserved_address_is_answered_free_before_any_offer(tmp_path):
    fac = FakeFacilitator()
    c, _ = _loaded(tmp_path, fac)
    for r in (c.get(f"/intel/v1/address/{NOBODY}"), c.post("/intel/v1/address",
                                                           json={"address": NOBODY})):  # fmt: skip
        assert r.status_code == 404 and r.json()["error"] == "not_observed"
        assert r.json()["charged"] is False and "payment-required" not in r.headers
    assert fac.calls_to("settle") == []


def test_a_chain_that_profiles_do_not_cover_is_refused_and_never_charged(tmp_path):
    fac = FakeFacilitator()
    c, _ = _loaded(tmp_path, fac)
    signed = sign_payment(decode_payment_required(c.post("/intel/v1/address",
                                                         json={"address": SELLER})))  # fmt: skip
    r = c.post("/intel/v1/address", json={"address": SELLER, "chain": "tempo"},
               headers={"PAYMENT-SIGNATURE": signed.header})  # fmt: skip
    assert r.status_code == 422 and fac.calls_to("settle") == []


def test_an_observed_address_gets_the_offer_then_its_profile_and_settles_once(tmp_path):
    fac = FakeFacilitator()
    c, _ = _loaded(tmp_path, fac)
    unpaid = c.post("/intel/v1/address", json={"address": BUYER})
    assert decode_payment_required(unpaid).accepts[0].amount == "2000"  # Settings default price
    r = _buy(c, {"address": BUYER.upper().replace("0X", "0x")})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["address"] == BUYER and body["chain"] == "base"
    assert body["also_observed_on"] == []
    assert body["classification"]["actor_type"] == "recurring_payer"
    assert body["methodology_version"] == "1.0.0" and body["coverage"] == "test coverage"
    assert body["$schema"] == intel.PROFILE_SCHEMA_URL and "not proof" in body["note"]
    assert len(body["results_sha256"]) == 64 and body["receipt"]["price_usd"] == "0.002"
    assert len(fac.calls_to("settle")) == 1


def test_a_store_with_a_chain_the_service_does_not_cover_is_refused(tmp_path):
    raw = gzip.decompress(snapshot(tmp_path / "s.sqlite3"))
    (tmp_path / "t.sqlite3").write_bytes(raw)
    db = sqlite3.connect(tmp_path / "t.sqlite3")
    db.execute("INSERT INTO profiles VALUES ('tempo', ?, x'00')", (BUYER,))
    db.commit()
    db.close()
    with pytest.raises(intel.SnapshotError):
        intel.Store(tmp_path / "i").install(gzip.compress((tmp_path / "t.sqlite3").read_bytes()))


def test_the_path_form_is_the_same_product(tmp_path):
    fac = FakeFacilitator()
    c, _ = _loaded(tmp_path, fac)
    unpaid = c.get(f"/intel/v1/address/{SELLER}")
    assert unpaid.status_code == 402
    signed = sign_payment(decode_payment_required(unpaid))
    r = c.get(f"/intel/v1/address/{SELLER}", headers={"PAYMENT-SIGNATURE": signed.header})
    assert r.status_code == 200 and r.json()["classification"]["actor_type"] == "payment_recipient"
    assert len(fac.calls_to("settle")) == 1


def test_a_retry_returns_the_paid_profile_without_a_second_charge(tmp_path):
    fac = FakeFacilitator()
    c, _ = _loaded(tmp_path, fac)
    buyer = Account.create()
    body = {"address": SELLER, "request_id": "job-7"}
    first, again = _buy(c, body, buyer), _buy(c, body, buyer)
    assert first.status_code == again.status_code == 200
    assert first.json()["results_sha256"] == again.json()["results_sha256"]
    assert len(fac.calls_to("settle")) == 1


def test_an_invalid_address_is_never_charged(tmp_path):
    fac = FakeFacilitator()
    c, _ = _loaded(tmp_path, fac)
    unpaid = c.post("/intel/v1/address", json={"address": BUYER})
    signed = sign_payment(decode_payment_required(unpaid))
    for bad in ("0x123", "0x" + "0" * 40, "not-an-address" + "x" * 28):
        r = c.post("/intel/v1/address", json={"address": bad},
                   headers={"PAYMENT-SIGNATURE": signed.header})  # fmt: skip
        assert r.status_code in (402, 422)
    assert fac.calls_to("settle") == []


def test_before_any_snapshot_the_offer_is_made_but_a_paid_request_is_not_charged(tmp_path):
    fac = FakeFacilitator()
    c, _ = _client(tmp_path, fac)
    unpaid = c.post("/intel/v1/address", json={"address": BUYER})
    assert unpaid.status_code == 402  # validators and the pre-deploy check see the offer
    signed = sign_payment(decode_payment_required(unpaid))
    r = c.post("/intel/v1/address", json={"address": BUYER},
               headers={"PAYMENT-SIGNATURE": signed.header})  # fmt: skip
    assert r.status_code == 503 and r.json()["charged"] is False
    assert fac.calls_to("settle") == []


def test_the_sales_ledger_holds_no_address(tmp_path):
    c, _ = _loaded(tmp_path)
    _buy(c, {"address": SELLER})
    db = sqlite3.connect(tmp_path / "sales" / "web_read.sqlite3")
    rows = db.execute("SELECT url, final_url FROM reads").fetchall()
    assert rows and all(r == (None, None) for r in rows)


def test_free_usage_is_counted_without_addresses(tmp_path):
    c, _ = _loaded(tmp_path)
    c.get("/intel/v1/index", headers={"user-agent": "python-httpx/0.27"})
    c.get("/intel/v1/index", headers={"user-agent": "Mozilla/5.0 Chrome/120"})
    c.get(f"/intel/v1/address/{NOBODY}")
    assert c.get("/intel/ops/v1/usage").status_code == 401
    rows = c.get("/intel/ops/v1/usage", headers={"authorization": "Bearer op"}).json()["usage"]
    seen = {(r["route"], r["client"]) for r in rows}
    assert ("index", "programmatic") in seen and ("index", "browser") in seen
    assert NOBODY not in json.dumps(rows)


def test_paid_route_outcomes_are_counted_by_status_without_addresses(tmp_path):
    c, _ = _loaded(tmp_path)
    ua = {"user-agent": "python-httpx/0.27"}
    assert c.post("/intel/v1/address", json={"address": NOBODY}, headers=ua).status_code == 404
    assert c.post("/intel/v1/address", json={"address": BUYER}, headers=ua).status_code == 402
    assert _buy(c, {"address": BUYER}).status_code == 200
    c.get(f"/intel/v1/address/{NOBODY}", headers=ua)  # the path form is the same route
    c.get("/intel/v1/index", headers=ua)
    rows = c.get("/intel/ops/v1/usage", headers={"authorization": "Bearer op"}).json()["usage"]
    n = {(r["route"], r["client"]): r["n"] for r in rows}
    assert n[("address:404", "programmatic")] == 2
    assert n[("address:402", "programmatic")] == 1
    assert sum(v for (route, _), v in n.items() if route == "address:200") == 1
    assert sum(v for (route, _), v in n.items() if route == "address:402") == 2  # _buy's offer
    assert n[("index", "programmatic")] == 1
    c.post("/intel/v1/address", json={"address": NOBODY}, headers={"user-agent": "inferrail-probe"})
    rows = c.get("/intel/ops/v1/usage", headers={"authorization": "Bearer op"}).json()["usage"]
    assert {(r["route"], r["client"]): r["n"] for r in rows}[("address:404", "internal")] == 1
    text = json.dumps(rows).lower()
    assert NOBODY.lower() not in text and BUYER.lower() not in text


def test_the_guide_explains_price_free_answers_and_the_index(tmp_path):
    c, _ = _loaded(tmp_path)
    text = c.get("/intel/llms.txt").text
    assert "not_observed" in text and "/v1/index" in text and "$0.002" in text


def test_a_short_retry_secret_is_refused(tmp_path):
    with pytest.raises(ValueError):
        intel.intel_task(svc, b"short", intel.Store(tmp_path / "x"))


def test_the_published_request_schema_is_self_contained():
    schema = intel.AddressRequest.model_json_schema()
    assert "$defs" not in json.dumps(schema) and schema["required"] == ["address"]


# ---- mounting --------------------------------------------------------------------------------


def _hosted(tmp_path: Path):
    return types.SimpleNamespace(public_base_url="https://h.test/hosted",
                                 x402_network="eip155:84532", x402_pay_to="0x" + "1" * 40,
                                 data_dir=str(tmp_path / "hosted"))  # fmt: skip


def test_off_without_a_secret_or_a_pay_to(tmp_path):
    assert cohost.intel_from_env(_hosted(tmp_path), env={}) is None


def test_index_only_with_just_the_upload_secret(tmp_path):
    env = {"INTEL_UPLOAD_SECRET": "s" * 32, "INTEL_DATA_DIR": str(tmp_path / "i")}
    app, settings = cohost.intel_from_env(_hosted(tmp_path), env=env)
    assert settings is None and app.state.task is None
    c = TestClient(Starlette(routes=[Mount("/intel", app=app)]))
    assert c.get(f"/intel/v1/address/{BUYER}").status_code == 404


def test_a_short_upload_secret_leaves_it_unmounted(tmp_path):
    env = {"INTEL_UPLOAD_SECRET": "short", "INTEL_DATA_DIR": str(tmp_path / "i")}
    assert cohost.intel_from_env(_hosted(tmp_path), env=env) is None


def test_paid_defaults_mpp_only_get_allowed_and_priced_in_credits(tmp_path):
    env = {"INTEL_PAY_TO": "0x" + "8" * 40, "INTEL_RETRY_SECRET": "r" * 32,
           "INTEL_DATA_DIR": str(tmp_path / "i"), "INTEL_MPP_CHAIN_ID": "42431"}  # fmt: skip
    got = cohost.intel_from_env(_hosted(tmp_path), env=env)
    assert got is not None
    app, settings = got
    assert settings.price_usd == "0.01" and not settings.x402 and settings.allow_get
    assert app.state.task.credits_per_result == 10
    assert settings.resource_url == "https://h.test/intel/v1/address"


def test_x402_needs_its_own_recipient(tmp_path):
    env = {"INTEL_PAY_TO": "0x" + "8" * 40, "INTEL_RETRY_SECRET": "r" * 32, "INTEL_X402": "1",
           "INTEL_X402_PAY_TO": "0x" + "1" * 40, "INTEL_DATA_DIR": str(tmp_path / "i")}  # fmt: skip
    _app, settings = cohost.intel_from_env(_hosted(tmp_path), env=env)
    assert settings is None  # the paid route is refused; the index is not


def test_every_profile_states_its_age_and_an_old_snapshot_is_never_sold(tmp_path, monkeypatch):
    store = intel.Store(tmp_path / "intel")
    store.install(snapshot(tmp_path / "s.sqlite3"))
    task = intel.intel_task(svc, SECRET, store)
    body = intel.AddressRequest(address=BUYER)
    status, got = asyncio.run(task.deliver(body, lambda *_: None))
    assert status == 200 and got["freshness"]["age_days"] == 8
    monkeypatch.setattr(intel, "MAX_AGE_DAYS", 7)
    status, got = asyncio.run(task.deliver(body, lambda *_: None))
    assert (status, got["error"], got["charged"]) == (503, "snapshot_too_old", False)
    assert asyncio.run(task.preflight(body))[0] == 503  # refused before any offer


def test_a_snapshot_of_unknown_age_is_not_sold(tmp_path, monkeypatch):
    monkeypatch.setitem(TEMPLATE, "freshness", {"snapshot_id": "2026-11-30"})
    store = intel.Store(tmp_path / "intel")
    store.install(snapshot(tmp_path / "s.sqlite3"))
    status, got = asyncio.run(
        intel.intel_task(svc, SECRET, store).preflight(intel.AddressRequest(address=BUYER))
    )
    assert (status, got["error"]) == (503, "snapshot_too_old")


def test_the_lag_is_stated_before_payment():
    for text in (intel.DESCRIPTION, intel.MPP_DESCRIPTION, intel.MCP_DESCRIPTION):
        assert "7 to 14 days behind" in text


def test_the_offer_description_is_within_what_the_facilitator_has_settled():
    assert len(intel.DESCRIPTION) <= svc.OFFER_DESCRIPTION_MAX


def test_too_little_evidence_is_answered_free_before_any_offer(tmp_path, monkeypatch):
    real = _profile
    monkeypatch.setitem(globals(), "_profile", lambda a, c, k, g: real(a, c, "unknown", g))
    store = intel.Store(tmp_path / "intel")
    store.install(snapshot(tmp_path / "s.sqlite3"))
    task = intel.intel_task(svc, SECRET, store)
    body = intel.AddressRequest(address=BUYER)
    for status, got in (asyncio.run(task.preflight(body)),
                        asyncio.run(task.deliver(body, lambda *_: None))):  # fmt: skip
        assert (status, got["error"], got["charged"]) == (404, "insufficient_evidence", False)


@pytest.mark.parametrize(
    "wrong",
    [
        {},  # x402 is off by default, so a pay-to alone has no rail to sell on
        {"INTEL_MPP_CHAIN_ID": "4217"},  # Tempo mainnet without its approval
        {"INTEL_MPP_CHAIN_ID": "42431", "INTEL_PRICE_USD": "50"},
        {"INTEL_MPP_CHAIN_ID": "42431", "INTEL_X402": "1", "INTEL_X402_PAY_TO": "0x" + "1" * 40},
    ],
)
def test_a_wrong_payment_setting_leaves_the_free_index_serving(tmp_path, wrong):
    env = {"INTEL_UPLOAD_SECRET": "s" * 32, "INTEL_DATA_DIR": str(tmp_path / "i"),
           "INTEL_PAY_TO": "0x" + "8" * 40, "INTEL_RETRY_SECRET": "r" * 32, **wrong}  # fmt: skip
    app, settings = cohost.intel_from_env(_hosted(tmp_path), env=env)
    c = TestClient(Starlette(routes=[Mount("/intel", app=app)]))
    assert settings is None and c.get("/intel/v1/index/snapshots").status_code == 200
    assert c.post("/intel/v1/address", json={"address": BUYER}).status_code == 404
