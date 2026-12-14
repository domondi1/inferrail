"""A wallet's keyless prepaid credits on Web Read's paid route by Sign-In-With-X (siwx_credits.py).

What must hold, with Hosted's real credits adapter over a real workspace ledger:
- off (the default): the 402 and every answer are exactly today's;
- accept: a sign-in is honoured, the 402 is unchanged (canary);
- on: the payment offer is unchanged and one `sign-in-with-x` extension is added;
- what a paying buyer makes us send to the facilitator is identical with the feature on, even when
  the client echoes the sign-in extension into its payment (the 2026-11-23 failure mode);
- a signed-in wallet with credits is served from them: no facilitator call, no key rotation, the
  receipt says so, and a retry with the same request_id is free;
- a replayed, expired, wrong-route, wrong-network or other wallet's sign-in, no credits or too few
  credits all get today's paid route, and nothing is spent;
- a request that carries a payment is never served from credits;
- existing keys keep working.
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

pytest.importorskip("x402")
pytest.importorskip("eth_account")

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _x402_fake_facilitator import FakeFacilitator, decode_payment_required  # noqa: E402
from eth_account import Account  # noqa: E402
from test_web_read_prepaid_offer import _site, svc, ws  # noqa: E402
from test_x402_verify_request import (  # noqa: E402
    KNOWN_GOOD,
    MAINNET,
    READ,
    _capturing_facilitator,
)

EXT = "sign-in-with-x"
ROOT = Path(__file__).resolve().parents[3]
PAGE = "http://testserver/v1/page"


def _cohost():
    name = "budget_gateway_cohost_siwx"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / "hosted/budget_gateway/cohost.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


async def _dns(host: str, port: int) -> list[str]:
    return ["93.184.216.34"]


@pytest.fixture
def ledger(tmp_path):
    return ws.WorkspaceLedger(tmp_path / "w.sqlite3", free_runs_per_month=1000)


def _credits(ledger):
    return _cohost().HostedCredits(
        ledger, "http://testserver", units_per_result=2, card=False,
        bundle=("1.00", 1000), keyless=True, wallet_key=True,
    )  # fmt: skip


def _app(tmp_path, ledger, mode="on", fac=None, *, network=None, resource=PAGE, prefix="",
         sub="read"):  # fmt: skip
    kw = {"network": network} if network else {}
    settings = svc.Settings(pay_to="0xA45140E99E9482a50BC3fA5F6000c02FAAB6F65E",
                            resource_url=resource, data_dir=tmp_path / sub, mount_prefix=prefix,
                            operator_token="op", siwx_credits=mode, **kw)  # fmt: skip
    reader = svc.fetch.Fetcher(settings.user_agent, transport=_site(), resolve=_dns)
    fac = fac if fac is not None else FakeFacilitator()
    app = svc.create_app(settings, facilitator=fac, fetcher=reader, credits=_credits(ledger))
    return TestClient(app), fac


def _holder(ledger, n=600):
    wallet = Account.create()
    workspace, key = ledger.wallet_workspace_for_purchase(wallet.address)
    if n:
        ledger.grant("x402", f"bundle-{wallet.address}", workspace, n, n // 10)
    return wallet, workspace, key


def _header(resp) -> dict:
    raw = resp.headers["payment-required"]
    return json.loads(base64.b64decode(raw + "=" * (-len(raw) % 4)))


def _sign(wallet, challenge: dict, url: str = PAGE, **override) -> str:
    """What a client (AgentCash) signs: the challenge's info on the chain it offers."""
    from x402.extensions.sign_in_with_x import create_siwx_payload, encode_siwx_header

    info = {**challenge["info"], **override}
    chain = override.get("chainId", challenge["supportedChains"][0]["chainId"])
    payload = asyncio.run(create_siwx_payload({**info, "chainId": chain, "type": "eip191"},
                                              wallet, url))  # fmt: skip
    return encode_siwx_header(payload)


def _sign_in(c, wallet, path="/v1/page", **override) -> str:
    challenge = _header(c.post(path, json={"url": "https://site.test/p"}))["extensions"][EXT]
    return _sign(wallet, challenge, **override)


def _stats(c) -> dict:
    return c.get("/v1/operator/stats", headers={"authorization": "Bearer op"}).json()["events"]


def _key_hash(ledger, workspace):
    return ledger._read("SELECT key_hash FROM workspaces WHERE workspace_id=?", (workspace,))


# -- the offer ---------------------------------------------------------------------------------


def test_off_by_default_and_off_means_todays_route(tmp_path, ledger):
    assert svc.Settings(pay_to="0x" + "1" * 40).siwx_credits == "off"
    env = {"READ_PAY_TO": "0x" + "1" * 40, "READ_RESOURCE_URL": PAGE}
    assert svc.Settings.from_env(env).siwx_credits == "off"
    assert svc.Settings.from_env({**env, "READ_SIWX_CREDITS": "accept"}).siwx_credits == "accept"
    c, _ = _app(tmp_path, ledger, mode="off")
    wallet, workspace, _ = _holder(ledger)
    assert EXT not in _header(c.post("/v1/page", json={"url": "https://site.test/p"}))["extensions"]
    on, _ = _app(tmp_path, ledger, sub="on")
    signed = _sign_in(on, wallet)
    r = c.post("/v1/page", json={"url": "https://site.test/p"}, headers={EXT: signed})
    assert r.status_code == 402 and ledger.balance(workspace) == 600


def test_on_adds_one_extension_and_changes_nothing_else(tmp_path, ledger):
    off, _ = _app(tmp_path, ledger, mode="off", sub="a")
    on, _ = _app(tmp_path, ledger, mode="on", sub="b")
    a = _header(off.post("/v1/page", json={"url": "https://site.test/p"}))
    b = _header(on.post("/v1/page", json={"url": "https://site.test/p"}))
    assert b["accepts"] == a["accepts"] and b["resource"] == a["resource"]
    assert {k: v for k, v in b["extensions"].items() if k != EXT} == a["extensions"]
    info = b["extensions"][EXT]["info"]
    assert (
        info["uri"] == PAGE
        and info["domain"] == "testserver"
        and "pays nothing" in info["statement"]
    )
    assert b["extensions"][EXT]["supportedChains"] == [{"chainId": svc.TESTNET, "type": "eip191"}]
    assert "_options" not in b["extensions"][EXT]


def test_accept_honours_a_sign_in_without_advertising_one(tmp_path, ledger):
    c, fac = _app(tmp_path, ledger, mode="accept")
    assert EXT not in _header(c.post("/v1/page", json={"url": "https://site.test/p"}))["extensions"]
    on, _ = _app(tmp_path, ledger, sub="on")
    wallet, workspace, _ = _holder(ledger)
    r = c.post("/v1/page", json={"url": "https://site.test/p"}, headers={EXT: _sign_in(on, wallet)})
    assert r.status_code == 200 and ledger.balance(workspace) == 598 and fac.calls == []


@pytest.mark.parametrize("echo_sign_in", [False, True])
def test_the_facilitator_gets_todays_echo(tmp_path, ledger, echo_sign_in):
    """The 2026-11-23 failure mode: whatever the client echoes, the verify request is the
    reviewed one. `echo_sign_in` forces the echo even if a client library would not."""
    from x402 import x402ClientSync
    from x402.http.utils import encode_payment_signature_header
    from x402.mechanisms.evm.exact import ExactEvmScheme

    def verify_body(mode: str) -> dict:
        captured: dict = {}
        fac = _capturing_facilitator(captured, httpx.Response(400, json={"errorType": "x"}))
        c, _ = _app(tmp_path, ledger, mode, fac, network=MAINNET, resource=READ, prefix="/read",
                    sub=mode)  # fmt: skip
        body = {"url": "https://site.test/p"}
        required = decode_payment_required(c.post("/read/v1/page", json=body))
        buyer = x402ClientSync()
        buyer.register(MAINNET, ExactEvmScheme(signer=Account.create()))
        payload = buyer.create_payment_payload(required)
        if echo_sign_in and mode == "on":
            assert EXT in (required.extensions or {})
            payload.extensions = {**(payload.extensions or {}), EXT: required.extensions[EXT]}
        c.post("/read/v1/page", json=body,
               headers={"PAYMENT-SIGNATURE": encode_payment_signature_header(payload),
                        EXT: "anything"})  # fmt: skip
        return captured["body"]["paymentPayload"]

    off, on = verify_body("off"), verify_body("on")
    assert EXT not in (on.get("extensions") or {})
    assert on["extensions"] == off["extensions"] == KNOWN_GOOD["extensions"]
    assert on["resource"] == off["resource"] and on["accepted"] == off["accepted"]


# -- a wallet with credits -----------------------------------------------------------------------


def test_a_signed_in_wallet_reads_from_its_credits(tmp_path, ledger):
    c, fac = _app(tmp_path, ledger)
    wallet, workspace, key = _holder(ledger)
    before = _key_hash(ledger, workspace)
    r = c.post("/v1/page", json={"url": "https://site.test/p", "request_id": "r1"},
               headers={EXT: _sign_in(c, wallet)})  # fmt: skip
    assert r.status_code == 200, r.text
    receipt = r.json()["receipt"]
    assert receipt["rail"] == "credits" and receipt["credits_charged"] == 2
    assert receipt["credits_remaining"] == 598 and "no payment was taken" in receipt["paid_with"]
    assert ledger.balance(workspace) == 598 and fac.calls == []
    assert _key_hash(ledger, workspace) == before  # no key rotation
    assert "siwx_" not in r.text and "irw_" not in r.text
    # the existing key still pays on the credits route
    k = c.post("/credits/v1/page", json={"url": "https://site.test/p", "request_id": "k1"},
               headers={"authorization": f"Bearer {key}"})  # fmt: skip
    assert k.status_code == 200 and ledger.balance(workspace) == 596
    events = _stats(c)
    assert events["prepaid:siwx_seen"] == 1 and events["prepaid:siwx_credit_read"] == 1


def test_a_retry_with_the_same_request_id_is_free(tmp_path, ledger):
    c, _ = _app(tmp_path, ledger)
    wallet, workspace, _ = _holder(ledger)
    body = {"url": "https://site.test/p", "request_id": "same"}
    first = c.post("/v1/page", json=body, headers={EXT: _sign_in(c, wallet)})
    again = c.post("/v1/page", json=body, headers={EXT: _sign_in(c, wallet)})
    assert first.status_code == again.status_code == 200
    assert again.json()["receipt"].get("recovered") is True and ledger.balance(workspace) == 598


# -- everything else gets today's paid route -----------------------------------------------------


def test_a_replayed_sign_in_is_refused_even_by_another_worker(tmp_path, ledger):
    c, _ = _app(tmp_path, ledger, sub="w1")
    other_worker, _ = _app(tmp_path, ledger, sub="w2")  # same ledger: the nonce is persistent
    wallet, workspace, _ = _holder(ledger)
    signed = _sign_in(c, wallet)
    assert c.post("/v1/page", json={"url": "https://site.test/pa"},
                  headers={EXT: signed}).status_code == 200  # fmt: skip
    replay = other_worker.post("/v1/page", json={"url": "https://site.test/pb"},
                               headers={EXT: signed})  # fmt: skip
    assert replay.status_code == 402 and replay.headers.get("payment-required")
    assert ledger.balance(workspace) == 598 and _stats(other_worker)["prepaid:siwx_replayed"] == 1


@pytest.mark.parametrize(
    "override",
    [
        {"uri": "http://testserver/v1/other"},  # another route
        {"domain": "evil.test"},  # another site
        {"chainId": "eip155:1"},  # another network
        {"issuedAt": "2020-01-01T00:00:00Z", "expirationTime": "2020-01-01T00:05:00Z"},
    ],
)
def test_a_sign_in_not_bound_to_this_route_gets_the_paid_route(tmp_path, ledger, override):
    c, _ = _app(tmp_path, ledger)
    wallet, workspace, _ = _holder(ledger)
    try:
        signed = _sign_in(c, wallet, **override)
    except ValueError:  # the client library itself refuses to sign it: also fine
        return
    r = c.post("/v1/page", json={"url": "https://site.test/p"}, headers={EXT: signed})
    assert r.status_code == 402 and ledger.balance(workspace) == 600


def test_one_wallet_never_reaches_another_wallets_credits(tmp_path, ledger):
    c, _ = _app(tmp_path, ledger)
    _victim, victim_ws, _ = _holder(ledger)
    attacker = Account.create()
    r = c.post("/v1/page", json={"url": "https://site.test/p"},
               headers={EXT: _sign_in(c, attacker)})  # fmt: skip
    assert r.status_code == 402 and ledger.balance(victim_ws) == 600
    assert "credits_remaining" not in r.text and _stats(c)["prepaid:siwx_no_wallet_credits"] == 1


def test_a_tampered_sign_in_is_refused(tmp_path, ledger):
    c, _ = _app(tmp_path, ledger)
    wallet, workspace, _ = _holder(ledger)
    raw = json.loads(base64.b64decode(_sign_in(c, wallet)))
    raw["address"] = Account.create().address  # claims to be someone else
    forged = base64.b64encode(json.dumps(raw).encode()).decode()
    r = c.post("/v1/page", json={"url": "https://site.test/p"}, headers={EXT: forged})
    assert r.status_code == 402 and ledger.balance(workspace) == 600


def test_claiming_another_wallets_address_is_refused_by_the_signature_check(tmp_path, ledger):
    """The cheap checks run on the claimed address; a grant still needs that wallet's signature."""
    c, fac = _app(tmp_path, ledger)
    victim, victim_ws, _ = _holder(ledger)
    attacker = Account.create()
    raw = json.loads(base64.b64decode(_sign_in(c, attacker)))
    raw["address"] = victim.address  # the attacker's signature, the victim's address
    forged = base64.b64encode(json.dumps(raw).encode()).decode()
    r = c.post("/v1/page", json={"url": "https://site.test/p"}, headers={EXT: forged})
    assert r.status_code == 402 and ledger.balance(victim_ws) == 600 and fac.calls == []
    assert _stats(c)["prepaid:siwx_invalid"] == 1


@pytest.mark.parametrize("held", [0, 1])
def test_too_few_credits_get_the_paid_route(tmp_path, ledger, held):
    c, _ = _app(tmp_path, ledger)
    wallet, workspace, _ = _holder(ledger, held)  # a page needs 2 credits
    r = c.post("/v1/page", json={"url": "https://site.test/p"}, headers={EXT: _sign_in(c, wallet)})
    assert r.status_code == 402 and r.headers.get("payment-required")
    assert ledger.balance(workspace) == held


def test_credits_gone_between_the_check_and_the_hold_fall_back_to_payment(tmp_path, ledger):
    c, _ = _app(tmp_path, ledger)
    wallet, workspace, _ = _holder(ledger, 2)
    mw = next(m for m in c.app.user_middleware if m.cls.__name__ == "SiwxCredits")
    credits = mw.kwargs["credits"]
    real = credits.workspace_balance
    credits.workspace_balance = lambda w: 600  # stale balance: the hold will find 0
    ledger.hold_spend(workspace, "someone-else", 2)
    try:
        r = c.post("/v1/page", json={"url": "https://site.test/p"},
                   headers={EXT: _sign_in(c, wallet)})  # fmt: skip
    finally:
        credits.workspace_balance = real
    assert r.status_code == 402 and r.headers.get("payment-required")
    assert _stats(c)["prepaid:siwx_credit_fallback_paid"] == 1


def test_a_request_with_a_payment_is_never_served_from_credits(tmp_path, ledger):
    from x402 import x402ClientSync
    from x402.http.utils import encode_payment_signature_header
    from x402.mechanisms.evm.exact import ExactEvmScheme

    c, fac = _app(tmp_path, ledger)
    wallet, workspace, _ = _holder(ledger)
    signed = _sign_in(c, wallet)
    required = decode_payment_required(c.post("/v1/page", json={"url": "https://site.test/p"}))
    buyer = x402ClientSync()
    buyer.register(svc.TESTNET, ExactEvmScheme(signer=wallet))
    pay = encode_payment_signature_header(buyer.create_payment_payload(required))
    r = c.post("/v1/page", json={"url": "https://site.test/p"},
               headers={"PAYMENT-SIGNATURE": pay, EXT: signed})  # fmt: skip
    assert r.status_code == 200 and r.json()["receipt"].get("rail") != "credits"
    assert ledger.balance(workspace) == 600  # one charge only: the payment
    assert [x.method for x in fac.calls] == ["verify", "settle"]


def test_clients_that_never_sign_in_pay_as_before(tmp_path, ledger):
    from x402 import x402ClientSync
    from x402.http.utils import encode_payment_signature_header
    from x402.mechanisms.evm.exact import ExactEvmScheme

    c, fac = _app(tmp_path, ledger)
    required = decode_payment_required(c.post("/v1/page", json={"url": "https://site.test/p"}))
    buyer = x402ClientSync()
    buyer.register(svc.TESTNET, ExactEvmScheme(signer=Account.create()))
    pay = encode_payment_signature_header(buyer.create_payment_payload(required))
    r = c.post("/v1/page", json={"url": "https://site.test/p"}, headers={"PAYMENT-SIGNATURE": pay})
    assert r.status_code == 200 and [x.method for x in fac.calls] == ["verify", "settle"]


def test_an_adapter_without_sign_in_support_leaves_the_route_unchanged(tmp_path, ledger):
    class KeyOnly:
        units_per_result = 2
        top_up = {"create_key": "POST http://testserver/hosted/v1/workspaces"}

        def authenticate(self, key):
            return ledger.authenticate(key)

        def hold(self, workspace_id, ref, units, fresh_after_s=None):
            return ledger.hold_spend(workspace_id, ref, units)

        def finish(self, ref, delivered):
            ledger.finish_spend(ref, delivered)

    settings = svc.Settings(
        pay_to="0xA45140E99E9482a50BC3fA5F6000c02FAAB6F65E", resource_url=PAGE,
        data_dir=tmp_path / "k", siwx_credits="on",
    )  # fmt: skip
    reader = svc.fetch.Fetcher(settings.user_agent, transport=_site(), resolve=_dns)
    c = TestClient(svc.create_app(settings, facilitator=FakeFacilitator(), fetcher=reader,
                                  credits=KeyOnly()))  # fmt: skip
    assert EXT not in _header(c.post("/v1/page", json={"url": "https://site.test/p"}))["extensions"]


def test_mode_parsing(caplog):
    mode = svc._sibling("siwx_credits").mode_from_env
    assert [mode(v) for v in (None, "", "off", "accept", "on", "1", "ON", "bogus")] == [
        "off", "off", "off", "accept", "on", "on", "on", "off"]  # fmt: skip
    # Quotes pasted into a dashboard's value field are not part of the value.
    assert [mode(v) for v in ('"accept"', "'on'", " accept\n")] == ["accept", "on", "accept"]
    caplog.clear()
    assert mode("accepted") == "off"
    assert "not one of off, accept, on" in caplog.text  # never off silently


def _state(c):
    return c.get("/v1/operator/stats", headers={"authorization": "Bearer op"}).json()[
        "siwx_credits"
    ]


@pytest.mark.parametrize("mode", ["accept", "on"])
def test_the_operator_sees_whether_sign_in_credits_run(tmp_path, ledger, mode):
    c, _ = _app(tmp_path, ledger, mode=mode)
    assert _state(c) == {"configured": mode, "active": True, "reason": "running", "env_value": ""}
    off, _ = _app(tmp_path, ledger, mode="off", sub="off")
    assert _state(off) == {"configured": "off", "active": False, "reason": "off", "env_value": ""}


def test_a_mistyped_value_is_shown_to_the_operator(tmp_path):
    e = {"READ_PAY_TO": "0xA45140E99E9482a50BC3fA5F6000c02FAAB6F65E", "READ_RESOURCE_URL": PAGE,
         "READ_DATA_DIR": str(tmp_path / "t"), "BG_OPERATOR_TOKEN": "op" * 20,
         "READ_SIWX_CREDITS": "acept"}  # fmt: skip
    settings = svc.Settings.from_env(e)
    c = TestClient(svc.create_app(settings, facilitator=FakeFacilitator()))
    state = c.get("/v1/operator/stats", headers={"authorization": "Bearer " + "op" * 20}).json()
    assert state["siwx_credits"] == {
        "configured": "off",
        "active": False,
        "env_value": "acept",
        "reason": "READ_SIWX_CREDITS is not one of off, accept, on",
    }


def test_the_operator_sees_why_sign_in_credits_do_not_run(tmp_path, caplog):
    settings = svc.Settings(pay_to="0xA45140E99E9482a50BC3fA5F6000c02FAAB6F65E",
                            resource_url=PAGE, data_dir=tmp_path / "nc", operator_token="op",
                            siwx_credits="accept")  # fmt: skip
    c = TestClient(svc.create_app(settings, facilitator=FakeFacilitator()))  # no credits rail
    assert _state(c) == {"configured": "accept", "active": False, "env_value": "",
                         "reason": "no credits rail on this route (READ_CREDITS is not 1, "
                                   "or the route never takes credits)"}  # fmt: skip
    # The log names the route: several Web Read routes share READ_SIWX_CREDITS, and one of them
    # (the batch route) never takes credits, so an unnamed line misleads.
    assert f"but sign-in credits are off on {PAGE}" in caplog.text


# -- the deployed stack (cohost: Hosted + Web Read on one origin) ---------------------------------

from test_one_dollar_bundle import ONE_DOLLAR  # noqa: E402
from test_one_dollar_bundle import build as build  # noqa: E402,F401  (a fixture)


def _hosted_ledger(app):
    return next(r.app.state.ledger for r in app.routes if getattr(r, "path", "") == "/hosted")


@pytest.mark.parametrize("mode", ["on", "accept"])
def test_the_deployed_stack_serves_a_signed_in_wallet_from_its_credits(
    build,
    monkeypatch,
    mode,  # noqa: F811
):
    monkeypatch.setenv("READ_SIWX_CREDITS", mode)
    app = build(f"stack-{mode}", **ONE_DOLLAR)
    with TestClient(app) as c:
        hosted = _hosted_ledger(app)
        wallet, workspace, _ = _holder(hosted)
        unpaid = c.post("/read/v1/page", json={"url": "https://example.com/"})
        assert unpaid.status_code == 402
        offered = _header(unpaid)["extensions"]
        assert (EXT in offered) is (mode == "on")
        on_app = None
        if mode == "accept":  # a client that already knows signs a challenge it builds itself
            monkeypatch.setenv("READ_SIWX_CREDITS", "on")
            on_app = build("stack-sign", **ONE_DOLLAR)
            with TestClient(on_app) as signer:
                challenge = _header(signer.post("/read/v1/page", json={"url": "https://x.t/"}))
            challenge = challenge["extensions"][EXT]
        else:
            challenge = offered[EXT]
        uri = challenge["info"]["uri"]
        signed = _sign(wallet, challenge, url=uri)
        r = c.post("/read/v1/page", json={"url": "https://example.com/", "request_id": "s1"},
                   headers={EXT: signed})  # fmt: skip
    # The page itself may not be readable offline; what matters is the rail and the money.
    assert r.status_code != 500, r.text
    if r.status_code == 200:
        assert r.json()["receipt"]["paid_with"].startswith("prepaid credits")
        assert hosted.balance(workspace) == 598
    else:  # an unreadable page is free on the credits route
        assert r.json().get("charged") is False and hosted.balance(workspace) == 600
    assert r.headers.get("payment-required") is None  # served by credits, not asked to pay


def test_an_mpp_credential_is_never_served_from_credits(tmp_path, ledger):
    """MPP buyers authenticate with 'Authorization: Payment ...': that is a payment, so a sign-in
    beside it is dropped and the credits are untouched."""
    c, _ = _app(tmp_path, ledger)
    wallet, workspace, _ = _holder(ledger)
    headers = {EXT: _sign_in(c, wallet), "authorization": "Payment not-a-credential"}
    r = c.post("/v1/page", json={"url": "https://site.test/p"}, headers=headers)
    assert r.status_code != 200 and ledger.balance(workspace) == 600


def test_with_sign_in_on_the_prepaid_note_says_to_keep_calling_this_route(tmp_path, ledger):
    off, _ = _app(tmp_path, ledger, mode="off", sub="a")
    on, _ = _app(tmp_path, ledger, mode="on", sub="b")
    note_off = off.post("/v1/page", json={"url": "https://site.test/p"}).json()["prepaid"]
    note_on = on.post("/v1/page", json={"url": "https://site.test/p"}).json()["prepaid"]
    assert note_off["then"].startswith("POST http://testserver/credits/v1/page with that key")
    assert note_on["then"].startswith("keep calling POST http://testserver/v1/page as now")
    assert "no key and no payment" in note_on["then"] and note_off["then"] in note_on["then"]
    assert {k: v for k, v in note_on.items() if k != "then"} == {
        k: v for k, v in note_off.items() if k != "then"
    }
