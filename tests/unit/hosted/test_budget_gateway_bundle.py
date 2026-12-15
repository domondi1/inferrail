"""The optional prepaid credit bundle (`POST /v1/credits/x402/bundle`).

A bundle is a larger, separately priced purchase of the same $0.001 credits. It must never
change what anything else costs or how anything else is paid:
- off unless BG_X402_BUNDLE_PRICE_USD is set, and then nothing else changes;
- sold at $0.001 a credit, never a silent discount or markup;
- credited exactly once, only after settlement (or from chain truth after a failed settle);
- a signature for another price, a replay, a missing key or a sales cap never moves money;
- credits already bought stay spendable when the bundle is switched off again.
"""

from __future__ import annotations

import importlib.util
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
    sign_payment,
)
from eth_account import Account  # noqa: E402
from x402.client import x402ClientSync  # noqa: E402
from x402.http.utils import (  # noqa: E402
    decode_payment_signature_header,
    encode_payment_signature_header,
)
from x402.mechanisms.evm.exact import ExactEvmScheme  # noqa: E402
from x402.schemas.errors import NoMatchingRequirementsError  # noqa: E402

HOSTED = Path(__file__).resolve().parents[3] / "hosted" / "budget_gateway"
PAY_TO = "0x" + "9" * 40
BUNDLE = {"BG_X402_BUNDLE_PRICE_USD": "2.00", "BG_X402_BUNDLE_CREDITS": "2000"}


def _load(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, HOSTED / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def mods():
    _load("workspaces", "workspaces.py")
    _load("stripe_checkout", "stripe_checkout.py")
    _load("chain_check", "chain_check.py")
    _load("report", "report.py")
    return _load("budget_gateway_service", "service.py")


def _settings(mods, tmp_path, **env):
    return mods.Settings.from_env(
        {"BG_DATA_DIR": str(tmp_path / "data"), "BG_X402_PAY_TO": PAY_TO, **env}
    )


def _setup(mods, tmp_path, fac, **env):
    app = mods.create_app(_settings(mods, tmp_path, **env), facilitator=fac)
    c = TestClient(app, raise_server_exceptions=False)
    key = c.post("/v1/workspaces").json()["api_key"]
    return app, c, {"Authorization": f"Bearer {key}"}


def _offer(c, path, auth=None):
    unpaid = c.post(path, headers=auth or {})
    assert unpaid.status_code == 402
    return decode_payment_required(unpaid)


def _authorized(payment_required, cap="$2"):
    """A buyer whose own spending policy allows a payment of up to `cap`: the explicit
    authorization a bundle needs (x402 clients refuse any payment over $1 by default)."""
    account = Account.create()
    buyer = x402ClientSync()
    buyer.register(BASE_SEPOLIA, ExactEvmScheme(signer=account))
    buyer.set_spend_controls({"max_amount_per_payment": cap})
    payload = buyer.create_payment_payload(payment_required)
    header = encode_payment_signature_header(payload)
    decoded = decode_payment_signature_header(header)
    return SignedPayment(header=header, payer=account.address, nonce=nonce_of(decoded),
                         payload=decoded)  # fmt: skip


def _pay(c, path, auth, signed):
    return c.post(path, headers={**auth, "PAYMENT-SIGNATURE": signed.header})


def _ref(signed):
    return f"{signed.payer.lower()}:{signed.nonce.lower()}"


def _purchases(c, auth):
    rows = c.get("/v1/workspace/ledger", headers=auth).json()["purchases"]
    return {p["payment_ref"]: p for p in rows}


def _credits(c, auth):
    return c.get("/v1/workspace", headers=auth).json()["credits_remaining"]


BUNDLE_PATH, PACK_PATH = "/v1/credits/x402/bundle", "/v1/credits/x402"


def test_off_by_default_and_nothing_else_changes(mods, tmp_path):
    _, c, auth = _setup(mods, tmp_path, FakeFacilitator())
    assert c.post(BUNDLE_PATH, headers=auth).status_code in (404, 405)
    assert "x402_bundle" not in c.get("/pricing").json()["credits"]
    assert "bundle" not in c.get("/llms.txt").text.lower()
    pack = _offer(c, PACK_PATH)
    assert [(a.amount, a.pay_to) for a in pack.accepts] == [("1000000", PAY_TO)]


def test_a_bundle_must_sell_credits_at_the_published_credit_price(mods, tmp_path):
    for env in (
        {"BG_X402_BUNDLE_PRICE_USD": "2.00", "BG_X402_BUNDLE_CREDITS": "2500"},  # discount
        {"BG_X402_BUNDLE_PRICE_USD": "2.00", "BG_X402_BUNDLE_CREDITS": "1000"},  # markup
        {"BG_X402_BUNDLE_PRICE_USD": "2.005", "BG_X402_BUNDLE_CREDITS": "2005"},  # part-cent
        {"BG_X402_BUNDLE_PRICE_USD": "0", "BG_X402_BUNDLE_CREDITS": "0"},
    ):
        with pytest.raises(ValueError):
            _settings(mods, tmp_path, **env)


def test_the_bundle_is_its_own_offer_and_the_pack_is_unchanged(mods, tmp_path):
    _, c, _auth = _setup(mods, tmp_path, FakeFacilitator(), **BUNDLE)
    bundle = _offer(c, BUNDLE_PATH)
    # One offer, its own resource, the same recipient: never mixed into another route's offer.
    assert [(a.scheme, a.amount, a.pay_to) for a in bundle.accepts] == [
        ("exact", "2000000", PAY_TO)
    ]
    assert bundle.resource.url.endswith(BUNDLE_PATH)
    assert "bazaar" in (bundle.extensions or {})
    assert "$0.002" in bundle.resource.description
    pack = _offer(c, PACK_PATH)
    assert [(a.amount, a.pay_to) for a in pack.accepts] == [("1000000", PAY_TO)]
    sheet = c.get("/pricing").json()["credits"]
    assert sheet["x402"]["price_usd"] == "1.00" and sheet["x402"]["governed_runs"] == 1000
    assert sheet["x402_bundle"]["price_usd"] == "2.00"
    assert sheet["x402_bundle"]["credits"] == 2000
    guide = c.get("/llms.txt").text
    assert "/v1/credits/x402/bundle" in guide and "2,000 credits" in guide
    assert "1,000 Web Read pages" in guide


def test_a_settled_bundle_credits_exactly_1000_standard_reads(mods, tmp_path):
    app, c, auth = _setup(mods, tmp_path, FakeFacilitator(), **BUNDLE)
    signed = _authorized(_offer(c, BUNDLE_PATH))
    r = _pay(c, BUNDLE_PATH, auth, signed)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "settled" and body["payment_ref"] == _ref(signed)
    assert body["credits"] == 2000 and body["price_usd"] == "2.00"
    assert r.headers.get("payment-response")
    assert _credits(c, auth) == 2000
    entry = _purchases(c, auth)[_ref(signed)]
    assert entry["state"] == "settled" and entry["amount_usd_cents"] == 200
    # 2 credits a standard Web Read page: 1,000 reads, then refused before any work.
    ledger = app.state.ledger
    ws = ledger.authenticate(auth["Authorization"][7:])
    states = [ledger.hold_spend(ws, f"r{i}", 2)[0] for i in range(1001)]
    assert states[:1000] == ["held"] * 1000 and states[1000] == "insufficient"


def test_a_default_buyer_is_never_charged_a_bundle_it_did_not_authorize(mods, tmp_path):
    """The x402 SDK's default spending policy refuses a single payment over $1, so a client
    that did not raise its own limit can't buy the bundle by accident; the $1 pack and every
    per-request price stay payable for it."""
    _, c, _auth = _setup(mods, tmp_path, FakeFacilitator(), **BUNDLE)
    with pytest.raises(NoMatchingRequirementsError):
        sign_payment(_offer(c, BUNDLE_PATH))
    sign_payment(_offer(c, PACK_PATH))  # default policy: the $1 pack is payable
    with pytest.raises(NoMatchingRequirementsError):
        _authorized(_offer(c, BUNDLE_PATH), cap="$0.01")  # a tight task budget refuses too


def test_a_replayed_bundle_payment_is_never_credited_twice(mods, tmp_path):
    _, c, auth = _setup(mods, tmp_path, FakeFacilitator(), **BUNDLE)
    signed = _authorized(_offer(c, BUNDLE_PATH))
    assert _pay(c, BUNDLE_PATH, auth, signed).status_code == 200
    again = _pay(c, BUNDLE_PATH, auth, signed)
    assert again.status_code == 402
    assert _credits(c, auth) == 2000 and len(_purchases(c, auth)) == 1


def test_a_signature_for_another_price_cannot_buy_a_bundle(mods, tmp_path):
    """A $1 pack authorization (or the $0.002 kind) replayed at the bundle route is refused
    before the facilitator sees it, and the pack route can't be used to under-pay either."""
    fac = FakeFacilitator()
    _, c, auth = _setup(mods, tmp_path, fac, **BUNDLE)
    pack_signed = sign_payment(_offer(c, PACK_PATH))
    assert _pay(c, BUNDLE_PATH, auth, pack_signed).status_code == 402
    assert fac.calls_to("settle") == [] and _purchases(c, auth) == {}
    assert _credits(c, auth) == 0


def test_without_a_workspace_key_nothing_is_settled(mods, tmp_path):
    fac = FakeFacilitator()
    _, c, auth = _setup(mods, tmp_path, fac, **BUNDLE)
    signed = _authorized(_offer(c, BUNDLE_PATH))
    r = c.post(BUNDLE_PATH, headers={"PAYMENT-SIGNATURE": signed.header})
    assert r.status_code == 401
    assert fac.calls_to("settle") == []  # verified, then refused: no money moved
    bad = {"Authorization": "Bearer irw_not-a-key"}
    assert _pay(c, BUNDLE_PATH, bad, signed).status_code == 401
    assert fac.calls_to("settle") == [] and _purchases(c, auth) == {}


def test_a_failed_bundle_settlement_resolves_from_chain_truth_once(mods, tmp_path):
    fac = FakeFacilitator(settle_outcomes=[settle_failure()])
    app, c, auth = _setup(mods, tmp_path, fac, **BUNDLE)
    signed = _authorized(_offer(c, BUNDLE_PATH))
    r = _pay(c, BUNDLE_PATH, auth, signed)
    assert r.status_code == 402 and r.json().get("status") != "settled"
    assert _purchases(c, auth)[_ref(signed)]["state"] == "pending"
    assert _credits(c, auth) == 0  # no credits for an unconfirmed payment
    app.state.ledger.reconcile_pending(lambda a, n: True)
    app.state.ledger.reconcile_pending(lambda a, n: True)  # repeated passes are harmless
    assert _purchases(c, auth)[_ref(signed)]["state"] == "settled"
    assert _credits(c, auth) == 2000


def test_bundles_count_toward_the_same_sales_caps(mods, tmp_path):
    fac = FakeFacilitator()
    _, c, auth = _setup(
        mods, tmp_path, fac, BG_MAX_DAILY_SALES_USD="3", BG_MAX_OUTSTANDING_CREDITS_USD="50",
        **BUNDLE,
    )  # fmt: skip
    assert _pay(c, BUNDLE_PATH, auth, _authorized(_offer(c, BUNDLE_PATH))).status_code == 200
    second = _pay(c, BUNDLE_PATH, auth, _authorized(_offer(c, BUNDLE_PATH)))
    assert second.status_code == 503  # $2 + $2 > $3: refused before settlement
    assert len(fac.calls_to("settle")) == 1
    # A $1 pack still fits under the same cap.
    assert _pay(c, PACK_PATH, auth, sign_payment(_offer(c, PACK_PATH))).status_code == 200
    assert _credits(c, auth) == 3000


def test_bundle_challenges_are_counted_apart_from_pack_challenges(mods, tmp_path):
    app, c, auth = _setup(mods, tmp_path, FakeFacilitator(), **BUNDLE)
    c.post(BUNDLE_PATH, headers=auth)
    c.post(PACK_PATH, headers=auth)
    kinds = {
        k: n
        for k, n in app.state.ledger._db.execute(
            "SELECT kind, SUM(count) FROM usage_events GROUP BY kind"
        )
    }
    assert kinds.get("x402_bundle_challenge") == 1 and kinds.get("x402_challenge") == 1


def test_bundle_checks_are_counted_by_client_family_only(mods, tmp_path):
    # Who asks for the bundle's price: a coarse family from the User-Agent, never the header
    # itself, an IP or a workspace. The existing totals are unchanged; the pack isn't counted.
    app, c, auth = _setup(mods, tmp_path, FakeFacilitator(), **BUNDLE)
    c.post(BUNDLE_PATH, headers={"user-agent": "node"})
    c.post(BUNDLE_PATH, headers={**auth, "user-agent": "Mozilla/5.0 (compatible; Googlebot/2.1)"})
    c.post(BUNDLE_PATH, headers={"user-agent": "my-agent/1.0 secret-id-123"})
    c.post(PACK_PATH, headers={"user-agent": "node"})
    rows = list(app.state.ledger._db.execute(
        "SELECT workspace_id, kind, SUM(count) FROM usage_events GROUP BY workspace_id, kind"))
    kinds: dict[str, int] = {}
    for ws, kind, n in rows:
        kinds[kind] = kinds.get(kind, 0) + n
        if kind.startswith("x402_bundle_client:"):
            assert ws == ""  # never tied to a workspace
    assert kinds["x402_bundle_challenge"] == 3 and kinds["x402_challenge"] == 1
    assert {k: v for k, v in kinds.items() if k.startswith("x402_bundle_client:")} == {
        "x402_bundle_client:node": 1, "x402_bundle_client:crawler": 1,
        "x402_bundle_client:other": 1}
    assert not any("secret" in k or "my-agent" in k for k in kinds)


def test_a_failing_family_count_never_changes_the_offer_or_a_purchase(mods, tmp_path):
    # The family is telemetry: if counting it fails, the unpaid 402 is the same offer and a paid
    # bundle still settles and credits exactly once. Paid requests never reach the counter.
    fac = FakeFacilitator()
    app, c, auth = _setup(mods, tmp_path, fac, **BUNDLE)
    ledger = app.state.ledger
    real = ledger.count_event

    def flaky(workspace_id, kind, now=None):
        if kind.startswith("x402_bundle_client:"):
            raise RuntimeError("disk full")
        return real(workspace_id, kind, now)

    ledger.count_event = flaky
    offer = _offer(c, BUNDLE_PATH)
    assert offer.accepts[0].amount == "2000000"
    assert _pay(c, BUNDLE_PATH, auth, _authorized(_offer(c, BUNDLE_PATH))).status_code == 200
    assert len(fac.calls_to("settle")) == 1
    kinds = dict(ledger._db.execute("SELECT kind, SUM(count) FROM usage_events GROUP BY kind"))
    assert kinds["x402_bundle_challenge"] == 2  # the existing counter still counts


def test_bundle_client_families_match_web_reads():
    import ast

    root = Path(__file__).resolve().parents[3] / "hosted"

    def table(path: Path, name: str):
        tree = ast.parse(path.read_text())
        node = next(n for n in tree.body if isinstance(n, ast.Assign)
                    and any(getattr(t, "id", "") == name for t in n.targets))  # fmt: skip
        return ast.literal_eval(node.value)

    assert table(root / "budget_gateway" / "service.py", "BUNDLE_CLIENTS") == table(
        root / "web_read" / "service.py", "_CLIENTS")


def test_switching_the_bundle_off_keeps_bought_credits_spendable(mods, tmp_path):
    app, c, auth = _setup(mods, tmp_path, FakeFacilitator(), **BUNDLE)
    assert _pay(c, BUNDLE_PATH, auth, _authorized(_offer(c, BUNDLE_PATH))).status_code == 200
    app.state.release_instance_lock()
    off = mods.create_app(_settings(mods, tmp_path), facilitator=FakeFacilitator())
    c2 = TestClient(off, raise_server_exceptions=False)
    assert c2.post(BUNDLE_PATH, headers=auth).status_code in (404, 405)  # no new sales
    assert _credits(c2, auth) == 2000  # what was bought is still there
    ws = off.state.ledger.authenticate(auth["Authorization"][7:])
    assert off.state.ledger.hold_spend(ws, "after-rollback", 2)[0] == "held"


def test_cohost_advertises_the_bundle_only_when_it_is_on(mods, tmp_path):
    cohost = _load("budget_gateway_cohost_bundle", "cohost.py")
    ws = sys.modules["workspaces"]
    ledger = ws.WorkspaceLedger(tmp_path / "c.sqlite3", free_runs_per_month=1)

    class App:
        class state:  # noqa: N801
            pass

    App.state.ledger = ledger
    off = _settings(mods, tmp_path)
    on = _settings(mods, tmp_path, **BUNDLE)
    for settings, expect in ((off, False), (on, True)):
        object.__setattr__(settings, "public_base_url", "https://h.test/hosted")
        credits = cohost.read_credits_from_env(App, settings, env={"READ_CREDITS": "1"})
        assert ("x402_bundle" in credits.top_up) is expect
        assert credits.top_up["x402"].endswith("1,000 credits = $1)")  # unchanged
        assert credits.units_per_result == 2  # a Web Read page is still 2 credits
        paths = cohost._hosted_paths(settings)
        assert ("/hosted/v1/credits/x402/bundle" in paths) is expect
        assert paths["/hosted/v1/credits/x402"]["post"]["x-payment-info"]["price"]["amount"] == (
            "1.00"
        )
    op = cohost._hosted_paths(on)["/hosted/v1/credits/x402/bundle"]["post"]
    assert op["x-payment-info"]["price"]["amount"] == "2.00"
    assert "$0.002" in op["description"] and "1,000 Web Read pages" in op["summary"]
    assert "2,000 credits = $2.00" in cohost.read_credits_from_env(
        App, on, env={"READ_CREDITS": "1"}
    ).top_up["x402_bundle"]


def test_a_new_purchase_waits_while_one_is_pending_and_is_never_charged(mods, tmp_path):
    """An ambiguous outcome (a lost answer, a settle that failed but may still land on chain)
    can't become a second payment: while a key holds a pending purchase, a new signature on
    either credit route is refused before settlement. Once chain truth says the first can
    never settle, buying again works."""
    fac = FakeFacilitator(settle_outcomes=[settle_failure()])
    app, c, auth = _setup(mods, tmp_path, fac, **BUNDLE)
    first = _authorized(_offer(c, BUNDLE_PATH))
    assert _pay(c, BUNDLE_PATH, auth, first).status_code == 402  # settle failed: pending
    for path in (BUNDLE_PATH, PACK_PATH):
        again = _pay(c, path, auth, _authorized(_offer(c, path)))
        assert again.status_code == 409 and "purchase_pending" in again.text
    assert len(fac.calls_to("settle")) == 1  # the refusals never reached settlement
    assert list(_purchases(c, auth)) == [_ref(first)] and _credits(c, auth) == 0
    # The first authorization expired unused: failed, never chargeable, so buying is open.
    later = int(first.payload.payload["authorization"]["validBefore"]) + 600
    assert app.state.ledger.reconcile_pending(lambda a, n: False, now=later)["failed"] == 1
    assert _pay(c, BUNDLE_PATH, auth, _authorized(_offer(c, BUNDLE_PATH))).status_code == 200
    assert _credits(c, auth) == 2000


def test_a_pending_purchase_that_lands_is_credited_once_then_buying_is_open(mods, tmp_path):
    fac = FakeFacilitator(settle_outcomes=[settle_failure()])
    app, c, auth = _setup(mods, tmp_path, fac, **BUNDLE)
    assert _pay(c, BUNDLE_PATH, auth, _authorized(_offer(c, BUNDLE_PATH))).status_code == 402
    assert _pay(c, BUNDLE_PATH, auth, _authorized(_offer(c, BUNDLE_PATH))).status_code == 409
    app.state.ledger.reconcile_pending(lambda a, n: True)  # it landed on chain after all
    assert _credits(c, auth) == 2000  # one purchase, one grant
    assert _pay(c, PACK_PATH, auth, sign_payment(_offer(c, PACK_PATH))).status_code == 200
    assert _credits(c, auth) == 3000


def test_one_keys_pending_purchase_never_blocks_another_key(mods, tmp_path):
    fac = FakeFacilitator(settle_outcomes=[settle_failure()])
    _, c, auth = _setup(mods, tmp_path, fac, **BUNDLE)
    other = {"Authorization": f"Bearer {c.post('/v1/workspaces').json()['api_key']}"}
    assert _pay(c, BUNDLE_PATH, auth, _authorized(_offer(c, BUNDLE_PATH))).status_code == 402
    assert _pay(c, BUNDLE_PATH, other, _authorized(_offer(c, BUNDLE_PATH))).status_code == 200
    assert _credits(c, other) == 2000


def test_after_a_restart_an_unresolved_purchase_still_blocks_a_second_one(mods, tmp_path):
    """Nothing is in flight after a restart, so a pending purchase found in the ledger counts as
    unresolved: the new process refuses a second purchase on that key until chain truth."""
    fac = FakeFacilitator(settle_outcomes=[settle_failure()])
    app, c, auth = _setup(mods, tmp_path, fac, **BUNDLE)
    assert _pay(c, BUNDLE_PATH, auth, _authorized(_offer(c, BUNDLE_PATH))).status_code == 402
    app.state.release_instance_lock()  # the process exits
    restarted = mods.create_app(_settings(mods, tmp_path, **BUNDLE), facilitator=fac)
    c2 = TestClient(restarted, raise_server_exceptions=False)
    again = _pay(c2, BUNDLE_PATH, auth, _authorized(_offer(c2, BUNDLE_PATH)))
    assert again.status_code == 409 and len(fac.calls_to("settle")) == 1
