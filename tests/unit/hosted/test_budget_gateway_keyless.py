"""Keyless prepaid bundle (BG_X402_BUNDLE_KEYLESS=1) and key recovery by wallet sign-in.

A machine with an authorized wallet buys the bundle without creating an account first. The
credits go to a workspace bound to the wallet that signed the payment, and the answer carries
its key. A lost answer is never a loss: the same wallet signs in (Sign-In-With-X, no payment) and
gets a new key. What must hold:
- off by default, and then nothing changes;
- a key that is sent must be valid (401, never a silent keyless purchase);
- one workspace per wallet, credited exactly once per payment;
- only a wallet's own keyless workspace can be recovered by that wallet: paying into someone
  else's keyed workspace never gives the payer its key;
- a sign-in is single-use, fresh, for this origin and this resource, and signed by the wallet;
- the recovery route can't take money: it offers no payment at all.
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("x402")
pytest.importorskip("eth_account")

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _x402_fake_facilitator import (  # noqa: E402
    BASE_SEPOLIA,
    FakeFacilitator,
    SignedPayment,
    decode_payment_required,
    nonce_of,
    settle_failure,
)
from eth_account import Account  # noqa: E402
from x402.client import x402ClientSync  # noqa: E402
from x402.extensions.sign_in_with_x import create_siwx_payload, encode_siwx_header  # noqa: E402
from x402.http.utils import (  # noqa: E402
    decode_payment_signature_header,
    encode_payment_signature_header,
)
from x402.mechanisms.evm.exact import ExactEvmScheme  # noqa: E402

HOSTED = Path(__file__).resolve().parents[3] / "hosted" / "budget_gateway"
PAY_TO = "0x" + "9" * 40
BASE_URL = "https://hosted.test/hosted"
KEYLESS = {
    "BG_X402_BUNDLE_PRICE_USD": "2.00",
    "BG_X402_BUNDLE_CREDITS": "2000",
    "BG_X402_BUNDLE_KEYLESS": "1",
    "BG_PUBLIC_BASE_URL": BASE_URL,
}
BUNDLE, KEY = "/v1/credits/x402/bundle", "/v1/wallet/key"


def _load(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, HOSTED / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def mods():
    for name in ("workspaces", "stripe_checkout", "chain_check", "report"):
        _load(name, f"{name}.py")
    return _load("budget_gateway_service", "service.py")


def _app(mods, tmp_path, fac, **env):
    settings = mods.Settings.from_env(
        {"BG_DATA_DIR": str(tmp_path / "data"), "BG_X402_PAY_TO": PAY_TO, **KEYLESS, **env}
    )
    app = mods.create_app(settings, facilitator=fac)
    return app, TestClient(app, raise_server_exceptions=False)


def _signed(c, account, headers=None) -> SignedPayment:
    unpaid = c.post(BUNDLE, headers=headers or {})
    assert unpaid.status_code == 402
    buyer = x402ClientSync()
    buyer.register(BASE_SEPOLIA, ExactEvmScheme(signer=account))
    buyer.set_spend_controls({"max_amount_per_payment": "$2"})  # an authorized $2 buyer
    header = encode_payment_signature_header(
        buyer.create_payment_payload(decode_payment_required(unpaid))
    )
    decoded = decode_payment_signature_header(header)
    return SignedPayment(header=header, payer=account.address, nonce=nonce_of(decoded),
                         payload=decoded)  # fmt: skip


def _buy(c, account, headers=None):
    signed = _signed(c, account, headers)
    return c.post(BUNDLE, headers={**(headers or {}), "PAYMENT-SIGNATURE": signed.header})


def _credits(c, key):
    r = c.get("/v1/workspace", headers={"Authorization": f"Bearer {key}"})
    return r.json()["credits_remaining"] if r.status_code == 200 else None


def _challenge(c):
    r = c.post(KEY)
    assert r.status_code == 402 and r.json()["charged"] is False
    required = json.loads(base64.b64decode(r.headers["PAYMENT-REQUIRED"]))
    return required


def _sign_in(c, account, *, mutate=None, url=BASE_URL + KEY):
    """What AgentCash does on a 402 that carries sign-in-with-x: sign the challenge with the
    wallet for the advertised EVM chain and retry with SIGN-IN-WITH-X."""
    ext = _challenge(c)["extensions"]["sign-in-with-x"]
    chain = ext["supportedChains"][0]
    info = {**ext["info"], "chainId": chain["chainId"], "type": chain["type"]}
    if mutate:
        info = mutate(info)
    payload = asyncio.run(create_siwx_payload(info, account, url))
    return encode_siwx_header(payload)


# -- buying without a key -------------------------------------------------------------------
def test_off_by_default_a_keyless_payment_is_refused_and_not_charged(mods, tmp_path):
    fac = FakeFacilitator()
    _, c = _app(mods, tmp_path, fac, BG_X402_BUNDLE_KEYLESS="")
    assert _buy(c, Account.create()).status_code == 401
    assert fac.calls_to("settle") == []
    assert c.post(KEY).status_code == 404  # no recovery route either


def test_a_wallet_buys_without_a_key_and_gets_one_for_its_credits(mods, tmp_path):
    fac = FakeFacilitator()
    _, c = _app(mods, tmp_path, fac)
    wallet = Account.create()
    r = _buy(c, wallet)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "settled" and body["credits"] == 2000
    assert body["wallet"] == wallet.address.lower() and body["api_key"].startswith("irw_")
    assert _credits(c, body["api_key"]) == 2000 and len(fac.calls_to("settle")) == 1


def test_the_same_wallet_buys_again_into_the_same_workspace_without_changing_its_key(
    mods, tmp_path
):
    _, c = _app(mods, tmp_path, FakeFacilitator())
    wallet = Account.create()
    first = _buy(c, wallet).json()
    second = _buy(c, wallet).json()
    assert second["workspace_id"] == first["workspace_id"] and "api_key" not in second
    assert "/v1/wallet/key" in second["api_key_notice"]
    assert _credits(c, first["api_key"]) == 4000  # the first key still works


def test_two_wallets_never_share_credits(mods, tmp_path):
    _, c = _app(mods, tmp_path, FakeFacilitator())
    a, b = _buy(c, Account.create()).json(), _buy(c, Account.create()).json()
    assert a["workspace_id"] != b["workspace_id"]
    assert _credits(c, a["api_key"]) == 2000 and _credits(c, b["api_key"]) == 2000


def test_a_key_that_is_sent_must_be_valid(mods, tmp_path):
    """A typo'd key never turns into a keyless purchase into some other workspace."""
    fac = FakeFacilitator()
    _, c = _app(mods, tmp_path, fac)
    bad = {"Authorization": "Bearer irw_not-a-key"}
    assert _buy(c, Account.create(), bad).status_code == 401
    assert fac.calls_to("settle") == []


def test_a_keyed_purchase_is_unchanged(mods, tmp_path):
    _, c = _app(mods, tmp_path, FakeFacilitator())
    key = c.post("/v1/workspaces").json()["api_key"]
    auth = {"Authorization": f"Bearer {key}"}
    r = _buy(c, Account.create(), auth)
    assert r.status_code == 200 and "api_key" not in r.json() and "wallet" not in r.json()
    assert _credits(c, key) == 2000


def test_a_replayed_payment_never_buys_twice_or_makes_a_second_workspace(mods, tmp_path):
    fac = FakeFacilitator()
    app, c = _app(mods, tmp_path, fac)
    wallet = Account.create()
    signed = _signed(c, wallet)
    first = c.post(BUNDLE, headers={"PAYMENT-SIGNATURE": signed.header})
    again = c.post(BUNDLE, headers={"PAYMENT-SIGNATURE": signed.header})
    assert first.status_code == 200 and again.status_code != 200
    assert len(fac.calls_to("settle")) == 1 and _credits(c, first.json()["api_key"]) == 2000
    n = app.state.ledger._read("SELECT COUNT(*) FROM wallet_workspaces")[0][0]
    assert n == 1


def test_a_failed_settlement_never_shows_the_key_and_sign_in_recovers_it(mods, tmp_path):
    """The answer that would carry the key is replaced by the 402 of a failed settlement. The
    payment may still land: chain truth credits the wallet's workspace, and the wallet signs in
    for a key. A later purchase, while nothing has settled yet, issues a fresh key."""
    fac = FakeFacilitator(settle_outcomes=[settle_failure()])
    app, c = _app(mods, tmp_path, fac)
    wallet = Account.create()
    r = _buy(c, wallet)
    assert r.status_code == 402 and "irw_" not in r.text
    app.state.ledger.reconcile_pending(lambda a, n: True)  # it landed after all
    got = c.post(KEY, headers={"SIGN-IN-WITH-X": _sign_in(c, wallet)})
    assert got.status_code == 200, got.text
    assert got.json()["credits_remaining"] == 2000 and _credits(c, got.json()["api_key"]) == 2000


def test_a_purchase_still_settling_keeps_the_key_its_answer_will_carry(mods, tmp_path):
    """Two keyless purchases from one wallet at once: the second must not replace the key the
    first answer is about to hand over."""
    fac = FakeFacilitator()
    app, c = _app(mods, tmp_path, fac)
    wallet = Account.create()
    first = _signed(c, wallet)
    ledger = app.state.ledger
    workspace_id, key = ledger.wallet_workspace_for_purchase(wallet.address)
    ledger.record_pending(source="x402", ref="r1", workspace_id=workspace_id, runs=2000,
                          amount_usd_cents=200, authorizer=wallet.address, nonce=first.nonce,
                          valid_before=2**31)  # fmt: skip
    assert key is not None
    again = ledger.wallet_workspace_for_purchase(wallet.address)
    assert again == (workspace_id, None)
    assert ledger.authenticate(key) == workspace_id


def test_a_keyless_purchase_respects_the_sales_cap_before_anything_is_created(mods, tmp_path):
    fac = FakeFacilitator()
    app, c = _app(mods, tmp_path, fac, BG_MAX_DAILY_SALES_USD="1")
    assert _buy(c, Account.create()).status_code == 503
    assert fac.calls_to("settle") == []
    assert app.state.ledger._read("SELECT COUNT(*) FROM wallet_workspaces")[0][0] == 0


# -- recovering the key by signing in -------------------------------------------------------
def test_the_recovery_route_offers_sign_in_and_no_payment(mods, tmp_path):
    _, c = _app(mods, tmp_path, FakeFacilitator())
    required = _challenge(c)
    assert required["accepts"] == []  # nothing can ever be paid here
    ext = required["extensions"]["sign-in-with-x"]
    assert ext["info"]["domain"] == "hosted.test" and ext["info"]["uri"] == BASE_URL + KEY
    assert ext["supportedChains"] == [{"chainId": BASE_SEPOLIA, "type": "eip191"}]


def test_sign_in_rotates_the_key_and_the_old_one_stops_working(mods, tmp_path):
    _, c = _app(mods, tmp_path, FakeFacilitator())
    wallet = Account.create()
    old = _buy(c, wallet).json()["api_key"]
    r = c.post(KEY, headers={"SIGN-IN-WITH-X": _sign_in(c, wallet)})
    assert r.status_code == 200
    new = r.json()["api_key"]
    assert new != old and _credits(c, new) == 2000 and _credits(c, old) is None


def test_a_sign_in_can_be_used_once(mods, tmp_path):
    _, c = _app(mods, tmp_path, FakeFacilitator())
    wallet = Account.create()
    _buy(c, wallet)
    header = _sign_in(c, wallet)
    assert c.post(KEY, headers={"SIGN-IN-WITH-X": header}).status_code == 200
    replay = c.post(KEY, headers={"SIGN-IN-WITH-X": header})
    assert replay.status_code == 401 and replay.json()["error"] == "sign_in_replayed"


def test_another_wallet_gets_nothing(mods, tmp_path):
    _, c = _app(mods, tmp_path, FakeFacilitator())
    _buy(c, Account.create())
    r = c.post(KEY, headers={"SIGN-IN-WITH-X": _sign_in(c, Account.create())})
    assert r.status_code == 404 and "api_key" not in r.text


def test_paying_into_someone_elses_keyed_workspace_never_gives_the_payer_its_key(mods, tmp_path):
    _, c = _app(mods, tmp_path, FakeFacilitator())
    owner_key = c.post("/v1/workspaces").json()["api_key"]
    payer = Account.create()
    assert _buy(c, payer, {"Authorization": f"Bearer {owner_key}"}).status_code == 200
    r = c.post(KEY, headers={"SIGN-IN-WITH-X": _sign_in(c, payer)})
    assert r.status_code == 404 and _credits(c, owner_key) == 2000  # owner's key untouched


@pytest.mark.parametrize(
    "mutate, url",
    [
        (  # a sign-in another site obtained from the wallet, replayed here
            lambda i: {**i, "domain": "evil.test", "uri": "https://evil.test/hosted/v1/wallet/key"},
            "https://evil.test/hosted/v1/wallet/key",
        ),
        (lambda i: {**i, "uri": "https://hosted.test/hosted/v1/workspace"}, BASE_URL + KEY),
        (lambda i: {**i, "issuedAt": "2020-01-01T00:00:00Z"}, BASE_URL + KEY),
        (lambda i: {**i, "issuedAt": "2999-01-01T00:00:00Z"}, BASE_URL + KEY),
    ],
    ids=["other-origin", "other-resource", "stale", "future"],
)
def test_a_sign_in_for_another_origin_resource_or_time_is_refused(mods, tmp_path, mutate, url):
    _, c = _app(mods, tmp_path, FakeFacilitator())
    wallet = Account.create()
    _buy(c, wallet)
    r = c.post(KEY, headers={"SIGN-IN-WITH-X": _sign_in(c, wallet, mutate=mutate, url=url)})
    assert r.status_code == 401 and "api_key" not in r.text


def test_a_sign_in_signed_by_another_key_is_refused(mods, tmp_path):
    _, c = _app(mods, tmp_path, FakeFacilitator())
    wallet = Account.create()
    _buy(c, wallet)
    forged = json.loads(base64.b64decode(_sign_in(c, Account.create())))
    forged["address"] = wallet.address  # claims the buyer's address, signed by someone else
    header = base64.b64encode(json.dumps(forged).encode()).decode()
    r = c.post(KEY, headers={"SIGN-IN-WITH-X": header})
    assert r.status_code == 401 and "api_key" not in r.text


def test_garbage_is_refused_without_an_error(mods, tmp_path):
    _, c = _app(mods, tmp_path, FakeFacilitator())
    assert c.post(KEY, headers={"SIGN-IN-WITH-X": "not base64 json"}).status_code == 400


def test_per_page_routes_and_offers_are_untouched(mods, tmp_path):
    """The keyless switch changes only the bundle route and adds the sign-in route."""
    _, on = _app(mods, tmp_path / "on", FakeFacilitator())
    _, off = _app(mods, tmp_path / "off", FakeFacilitator(), BG_X402_BUNDLE_KEYLESS="")
    for path in ("/v1/credits/x402", BUNDLE):
        a = decode_payment_required(on.post(path)).accepts
        b = decode_payment_required(off.post(path)).accepts
        assert [x.model_dump() for x in a] == [x.model_dump() for x in b]


# -- rollback and concurrency ----------------------------------------------------------------
def test_a_rollback_keeps_every_entitlement(mods, tmp_path):
    """Keyless buying (or the whole bundle) switched off after a sale: the key still works and
    every credit is still there. Entitlements live in the ledger, not in the feature."""
    app, c = _app(mods, tmp_path, FakeFacilitator())
    key = _buy(c, Account.create()).json()["api_key"]
    app.state.release_instance_lock()
    for env in (
        {"BG_X402_BUNDLE_KEYLESS": ""},
        {"BG_X402_BUNDLE_KEYLESS": "", "BG_X402_BUNDLE_PRICE_USD": ""},
    ):
        settings = mods.Settings.from_env(
            {"BG_DATA_DIR": str(tmp_path / "data"), "BG_X402_PAY_TO": PAY_TO, **KEYLESS, **env}
        )
        rolled = mods.create_app(settings, facilitator=FakeFacilitator())
        assert _credits(TestClient(rolled), key) == 2000
        rolled.state.release_instance_lock()


ERC6492_MAGIC = "6492" * 16


@pytest.mark.parametrize(
    "smart_wallet",
    [
        lambda p: {**p, "signature": "0x" + "ab" * 200},  # an EIP-1271 contract signature
        lambda p: {**p, "signature": p["signature"] + "00" * 64 + ERC6492_MAGIC},  # EIP-6492
        # an owner key signing for a contract `from` (a 65-byte signature, not by `from`)
        lambda p: {**p, "authorization": {**p["authorization"], "from": "0x" + "5a" * 20}},
    ],
)
def test_a_wallet_that_cant_sign_in_is_refused_keyless_and_not_charged(
    mods, tmp_path, smart_wallet
):
    """A smart-contract wallet couldn't sign in to recover a lost key, so it never buys without
    one: refused before settlement, nothing created. With a key it buys as before."""
    fac = FakeFacilitator()
    app, c = _app(mods, tmp_path, fac)
    signed = _signed(c, Account.create())
    tampered = signed.payload.model_copy(update={"payload": smart_wallet(signed.payload.payload)})
    before = app.state.ledger.count_workspaces()
    r = c.post(BUNDLE, headers={"PAYMENT-SIGNATURE": encode_payment_signature_header(tampered)})
    assert r.status_code == 409 and "keyless_needs_a_wallet_that_signs_for_itself" in r.text
    assert "api_key" not in r.text and "/v1/workspaces" in r.text
    assert fac.calls_to("settle") == []
    assert app.state.ledger.count_workspaces() == before
    key = c.post("/v1/workspaces").json()["api_key"]
    keyed = _buy(c, Account.create(), headers={"Authorization": f"Bearer {key}"})
    assert keyed.status_code == 200 and _credits(c, key) == 2000


@pytest.mark.parametrize(
    "paused",
    [
        {"BG_X402_BUNDLE_KEYLESS": ""},  # new keyless sales paused
        {"BG_X402_BUNDLE_KEYLESS": "", "BG_X402_BUNDLE_PRICE_USD": ""},  # the bundle paused
        {"BG_X402_BUNDLE_KEYLESS": "", "BG_X402_BUNDLE_PRICE_USD": "", "BG_X402_PAY_TO": ""},
    ],
)
def test_pausing_sales_never_stops_a_buyer_recovering_what_it_paid_for(mods, tmp_path, paused):
    """Recovery is not part of selling: with new keyless sales, the bundle or x402 switched
    off, a keyless buyer that lost its key still signs in, gets a working key and finds every
    credit. Nobody can buy keyless meanwhile."""
    app, c = _app(mods, tmp_path, FakeFacilitator())
    wallet = Account.create()
    lost = _buy(c, wallet).json()["api_key"]
    app.state.release_instance_lock()
    fac = FakeFacilitator()
    settings = mods.Settings.from_env(
        {"BG_DATA_DIR": str(tmp_path / "data"), "BG_X402_PAY_TO": PAY_TO, **KEYLESS, **paused}
    )
    rolled = TestClient(mods.create_app(settings, facilitator=fac), raise_server_exceptions=False)
    r = rolled.post(KEY, headers={"SIGN-IN-WITH-X": _sign_in(rolled, wallet)})
    assert r.status_code == 200, r.text
    assert r.json()["credits_remaining"] == 2000 and _credits(rolled, r.json()["api_key"]) == 2000
    assert _credits(rolled, lost) is None  # the lost key was rotated out
    if settings.x402_pay_to and settings.x402_bundle_price_usd:
        assert _buy(rolled, Account.create()).status_code == 401  # no new keyless sale
    assert fac.calls_to("settle") == []


def test_the_emergency_stop_closes_recovery_and_keeps_every_key_and_credit(mods, tmp_path):
    app, c = _app(mods, tmp_path, FakeFacilitator())
    key = _buy(c, Account.create()).json()["api_key"]
    app.state.release_instance_lock()
    _, stopped = _app(mods, tmp_path, FakeFacilitator(), BG_WALLET_KEY_RECOVERY="off")
    assert stopped.post(KEY).status_code == 404
    assert _credits(stopped, key) == 2000


def test_no_recovery_route_until_keyless_sales_or_a_keyless_buyer_exist(mods, tmp_path):
    _, c = _app(mods, tmp_path, FakeFacilitator(), BG_X402_BUNDLE_KEYLESS="")
    assert c.post(KEY).status_code == 404


def test_two_keyless_purchases_at_once_never_hand_out_a_dead_key(mods, tmp_path):
    """One wallet, two authorizations in flight together (a client retrying during a slow
    settlement). Whatever the guards decide about the second payment, exactly one answer
    carries a key, that key works, and every settled payment is credited to it."""
    import httpx

    class Slow(FakeFacilitator):
        async def verify(self, payload, requirements):  # type: ignore[no-untyped-def]
            await asyncio.sleep(0.01)
            return await super().verify(payload, requirements)

        async def settle(self, payload, requirements):  # type: ignore[no-untyped-def]
            await asyncio.sleep(0.05)
            return await super().settle(payload, requirements)

    fac = Slow()
    app, c = _app(mods, tmp_path, fac)
    wallet = Account.create()
    first, second = _signed(c, wallet), _signed(c, wallet)

    async def race():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://hosted") as ac:
            return await asyncio.gather(
                *(ac.post(BUNDLE, headers={"PAYMENT-SIGNATURE": s.header}) for s in (first, second))
            )

    answers = asyncio.run(race())
    assert {a.status_code for a in answers} <= {200, 409}
    keys = [a.json()["api_key"] for a in answers if a.status_code == 200 and "api_key" in a.json()]
    assert len(keys) == 1
    paid = sum(a.status_code == 200 for a in answers)
    assert len(fac.calls_to("settle")) == paid
    assert _credits(c, keys[0]) == 2000 * paid
