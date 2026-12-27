"""With keyless bundle sales on, what agents and catalogs read says so: the OpenAPI document no
longer declares a key on the bundle (catalogs such as AgentCash read a declared key as
required), it lists the wallet sign-in that recovers a lost key, and the prepaid note in Web
Read's 402 body and paid pages drops the "create a key first" step. With keyless off, every
one of these is exactly what it was. No offer, price, recipient or network changes."""

from __future__ import annotations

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
from _x402_fake_facilitator import FakeFacilitator  # noqa: E402

ROOT = Path(__file__).resolve().parents[3]
COHOST = ROOT / "hosted" / "budget_gateway" / "cohost.py"
PAY_TO = "0x" + "9" * 40
BUNDLE = {"BG_X402_BUNDLE_PRICE_USD": "2.00", "BG_X402_BUNDLE_CREDITS": "2000"}
KEYLESS = {**BUNDLE, "BG_X402_BUNDLE_KEYLESS": "1"}
BUNDLE_OP, KEY_OP, PACK_OP = (
    "/hosted/v1/credits/x402/bundle",
    "/hosted/v1/wallet/key",
    "/hosted/v1/credits/x402",
)


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def build(monkeypatch, tmp_path):
    monkeypatch.setenv("COST_GATEWAY_ISSUE_MAX_PER_IP", "1000")
    cohost = _load("budget_gateway_cohost", COHOST)
    trial_mod, hosted_mod = cohost.load_modules()

    def make(name: str, keyless_buyer: bool = False, **env: str):
        if keyless_buyer:  # a wallet that already bought with no key, before this start
            (tmp_path / name).mkdir(parents=True, exist_ok=True)
            ledger = sys.modules["workspaces"].WorkspaceLedger(
                tmp_path / name / "workspaces.sqlite3", free_runs_per_month=1
            )
            ledger.wallet_workspace_for_purchase("0x" + "a" * 40)
        settings = hosted_mod.Settings.from_env(
            {
                "BG_DATA_DIR": str(tmp_path / name),
                "BG_MOUNT_PREFIX": "/hosted",
                "BG_PUBLIC_BASE_URL": "http://testserver/hosted",
                "BG_FREE_RUNS_PER_MONTH": "1",
                "BG_X402_PAY_TO": PAY_TO,
                **env,
            }
        )
        app = cohost.create_combined_app(
            tmp_path / f"trial-{name}",
            settings,
            facilitator=FakeFacilitator(),
            modules=(trial_mod, hosted_mod),
        )
        return cohost, app, settings

    return make


def _doc(app) -> dict:
    with TestClient(app) as c:
        r = c.get("/openapi.json")
        assert r.status_code == 200
        return r.json()


def test_keyless_on_the_bundle_declares_no_key_and_the_sign_in_is_listed(build):
    _, app, _ = build("on", **KEYLESS)
    doc = _doc(app)
    op = doc["paths"][BUNDLE_OP]["post"]
    assert op["security"] == []  # AgentCash: "paid", not "apiKey+paid"
    assert op["x-payment-info"] == {
        "price": {"mode": "fixed", "currency": "USD", "amount": "2.00"},
        "protocols": [{"x402": {}}],
        "includesObject": {"amountOfThisGood": 1000, "unitText": "page"},
    }
    assert "No key needed" in op["description"]
    assert "smart-contract wallet sends a workspace key" in op["description"]
    assert "/hosted/v1/wallet/key" in op["description"]
    ok = op["responses"]["200"]["content"]["application/json"]["schema"]
    assert {"api_key", "api_key_notice", "wallet", "workspace_id", "credits"} <= set(
        ok["properties"]
    )
    assert ok["required"] == ["workspace_id", "credits", "status"]  # api_key is not always there
    assert "409" in op["responses"] and "nothing charged" in op["responses"]["409"]["description"]
    # The pack still needs a key, as before.
    assert doc["paths"][PACK_OP]["post"]["security"] == [{"WorkspaceKey": []}]
    key = doc["paths"][KEY_OP]["post"]
    assert key["security"] == [{"siwx": []}]
    assert not any(k.startswith("x-payment") for k in key)  # never a paid operation
    scheme = doc["components"]["securitySchemes"]["siwx"]
    assert scheme["name"] == "SIGN-IN-WITH-X" and "No payment" in scheme["description"]


def test_the_listed_sign_in_route_is_served_and_asks_for_no_payment(build):
    _, app, _ = build("served", **KEYLESS)
    with TestClient(app) as c:
        r = c.post(KEY_OP)
    assert r.status_code == 402 and r.json()["charged"] is False
    challenge = json.loads(base64.b64decode(r.headers["payment-required"]))
    assert challenge["accepts"] == []
    assert challenge["extensions"]["sign-in-with-x"]["info"]["uri"].endswith(KEY_OP)


@pytest.mark.parametrize("env", [BUNDLE, {}], ids=["bundle-keyed", "no-bundle"])
def test_keyless_off_the_document_is_what_it_was(build, env):
    _, app, _ = build("off-" + str(len(env)), **env)
    doc = _doc(app)
    assert KEY_OP not in doc["paths"]
    assert "siwx" not in doc["components"]["securitySchemes"]
    if env:
        op = doc["paths"][BUNDLE_OP]["post"]
        assert op["security"] == [{"WorkspaceKey": []}]
        assert op["description"].endswith(
            "The 402 challenge needs no key; the paid request must carry the workspace key "
            "the credits go to (POST /hosted/v1/workspaces creates one, no account)."
        )
        assert set(op["responses"]) == {"200", "401", "402", "503"}
        props = op["responses"]["200"]["content"]["application/json"]["schema"]["properties"]
        assert "api_key" not in props
    else:
        assert BUNDLE_OP not in doc["paths"]


def test_web_read_credits_know_where_a_keyless_wallet_recovers_its_key(build):
    for env, expect in ((KEYLESS, "POST http://testserver/hosted/v1/wallet/key"), (BUNDLE, None)):
        cohost, app, settings = build("credits-" + str(len(env)), **env)
        hosted = next(r.app for r in app.routes if getattr(r, "path", "") == "/hosted")
        credits = cohost.read_credits_from_env(hosted, settings, env={"READ_CREDITS": "1"})
        assert credits.keyless_recover == expect
        # What a key holder is told when its credits run out is unchanged: top-ups go to the key.
        assert credits.top_up["x402_bundle"] == (
            "POST http://testserver/hosted/v1/credits/x402/bundle (USDC on Base, 2,000 credits "
            "= $2.00 in one payment)"
        )


def test_pricing_and_llms_say_no_key_only_while_keyless_sales_are_on(build):
    for env, keyless in ((KEYLESS, True), (BUNDLE, False)):
        _, app, _ = build("terms-" + str(len(env)), **env)
        with TestClient(app) as c:
            sheet = c.get("/hosted/pricing").json()["credits"]["x402_bundle"]
            guide = c.get("/hosted/llms.txt").text
        # The offer terms are the same either way.
        assert (sheet["price_usd"], sheet["credits"], sheet["pay_to"]) == ("2.00", 2000, PAY_TO)
        if keyless:
            assert sheet["key_needed"] is False
            assert sheet["key_recovery"] == "POST http://testserver/hosted/v1/wallet/key"
            assert "with no key needed" in guide and "sign-in-with-x challenge" in guide
            assert "Don't pay again" in guide and "smart-contract wallet" in guide
            assert "/credits/x402/bundle with your workspace key" not in guide
        else:
            assert not {"key_needed", "key_needed_note", "key_recovery"} & set(sheet)
            assert "/credits/x402/bundle with your workspace key, the same way" in guide
            assert "wallet/key" not in guide


@pytest.mark.parametrize("env", [BUNDLE, {}], ids=["keyless-sales-paused", "bundle-off"])
def test_after_keyless_sales_stop_existing_buyers_still_find_and_reach_the_sign_in(build, env):
    _, app, _ = build("paused-" + str(len(env)), keyless_buyer=True, **env)
    with TestClient(app) as c:  # one client per app: the app's lifespan runs once
        doc = c.get("/openapi.json").json()
        r = c.post(KEY_OP)
    assert doc["paths"][KEY_OP]["post"]["security"] == [{"siwx": []}]
    assert "siwx" in doc["components"]["securitySchemes"]
    assert r.status_code == 402 and json.loads(base64.b64decode(r.headers["payment-required"]))[
        "accepts"
    ] == []
    if env:  # new sales are keyed again: the bundle declares the key, as before keyless
        op = doc["paths"][BUNDLE_OP]["post"]
        assert op["security"] == [{"WorkspaceKey": []}] and "api_key" not in json.dumps(op)


def test_the_emergency_stop_unlists_the_sign_in_it_closes(build):
    _, app, _ = build("stopped", keyless_buyer=True, BG_WALLET_KEY_RECOVERY="off", **KEYLESS)
    with TestClient(app) as c:
        doc = c.get("/openapi.json").json()
        assert c.post(KEY_OP).status_code == 404
    assert KEY_OP not in doc["paths"] and "siwx" not in doc["components"]["securitySchemes"]


def test_web_read_credits_report_only_a_keyless_wallets_own_workspace(build):
    """The entitlement lookup Web Read's paid answer uses: credits of the workspace a wallet
    bought with no key, None for any other wallet, and the sign-in route only while served."""
    cohost, app, settings = build("wallet-credits", **KEYLESS)
    hosted = next(r.app for r in app.routes if getattr(r, "path", "") == "/hosted")
    credits = cohost.read_credits_from_env(hosted, settings, env={"READ_CREDITS": "1"})
    assert credits.wallet_key_url == "POST http://testserver/hosted/v1/wallet/key"
    ledger = hosted.state.ledger
    wallet = "0x" + "ab" * 20
    workspace, _ = ledger.wallet_workspace_for_purchase(wallet)
    ledger.grant("x402", "bundle-w", workspace, 2000, 200)
    assert credits.wallet_credits(wallet) == 2000
    assert credits.wallet_credits(wallet.upper().replace("0X", "0x")) == 2000
    keyed, _ = ledger.create_workspace()  # a keyed workspace some wallet topped up is not its own
    ledger.grant("x402", "0x" + "cd" * 20 + ":n1", keyed, 1000, 100)
    assert credits.wallet_credits("0x" + "cd" * 20) is None
    _, app, settings = build("wallet-credits-off", **BUNDLE)
    hosted = next(r.app for r in app.routes if getattr(r, "path", "") == "/hosted")
    off = cohost.read_credits_from_env(hosted, settings, env={"READ_CREDITS": "1"})
    assert off.wallet_key_url is None
