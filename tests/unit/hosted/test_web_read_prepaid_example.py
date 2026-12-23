"""examples/web_read/prepaid.py: the purchasing order the Web Read skill teaches, and a buyer for
the prepaid bundle and pack run against the real Hosted app (fake facilitator, no funds).

The order must never cost a sale that paying per page would have made: whatever an agent's
situation, if it could pay $0.002 for a page before, it still can. A prepaid purchase needs
authorization, a client that pays the amount as configured, USDC on Base, demand and a place to
keep the key; a wallet balance alone is never enough. A purchase whose answer is lost or whose
settlement failed is resolved from the key's ledger, never by paying again.
"""

from __future__ import annotations

import asyncio
import importlib.util
import itertools
import sys
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

pytest.importorskip("x402")
pytest.importorskip("eth_account")

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _x402_fake_facilitator import BASE_SEPOLIA, FakeFacilitator, settle_failure  # noqa: E402
from eth_account import Account  # noqa: E402

ROOT = Path(__file__).resolve().parents[3]
HOSTED = ROOT / "hosted" / "budget_gateway"
PAY_TO = "0x" + "9" * 40
BUNDLE_ENV = {"BG_X402_BUNDLE_PRICE_USD": "1.00", "BG_X402_BUNDLE_CREDITS": "1000"}


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ex = _load("web_read_prepaid", ROOT / "examples" / "web_read" / "prepaid.py")
S, D = ex.Situation, Decimal


# -- the purchasing order ----------------------------------------------------------------------
WALLET = {"client_max_usd": D(5), "base_usdc": D(40), "can_store_key": True}
ALLOWANCE = {"prepaid_allowance_usd": D(5), **WALLET}  # an explicit prepaid allowance
STANDING = {"standing_budget_usd": D(5), **WALLET}  # an ongoing web-reading budget


@pytest.mark.parametrize(
    "situation, action",
    [
        # credits already held come first, whatever else is true
        (S(credits_remaining=1500, **ALLOWANCE), "use_credits"),
        # an explicit prepaid allowance, a client that pays $2 as set, USDC on Base, a key store
        (S(**ALLOWANCE), "buy_bundle"),
        # no page minimum: the allowance already carries the user's view of future use
        (S(more_reads_expected=False, **ALLOWANCE), "buy_bundle"),
        # a standing budget with more reads to come (recurring work, later runs on the key)
        (S(more_reads_expected=True, **STANDING), "buy_bundle"),
        # the same standing budget for one read and nothing after it: pay for that page
        (S(more_reads_expected=False, **STANDING), "pay_per_page"),
        # a well-funded wallet with no permission to prepay: balance is not permission
        (S(more_reads_expected=True, **WALLET), "pay_per_page"),
        # allowance $1.50: the $1 bundle
        (S(prepaid_allowance_usd=D("1.5"), client_max_usd=D(5), base_usdc=D(40),
           can_store_key=True), "buy_bundle"),
        # wallet holds $1.50 on Base: the $1 bundle
        (S(prepaid_allowance_usd=D(5), client_max_usd=D(5), base_usdc=D("1.5"),
           can_store_key=True), "buy_bundle"),
        # a stock x402 SDK pays up to $1 by default: the $1 bundle, never a raised limit
        (S(prepaid_allowance_usd=D(5), client_max_usd=D(1), base_usdc=D(40),
           can_store_key=True), "buy_bundle"),
        # $0.50 on Base, or $0.60 allowed, or a $0.50 client limit: the $0.50 bundle
        (S(prepaid_allowance_usd=D(5), client_max_usd=D(5), base_usdc=D("0.5"),
           can_store_key=True), "buy_small_bundle"),
        (S(prepaid_allowance_usd=D("0.6"), client_max_usd=D(5), base_usdc=D(5),
           can_store_key=True), "buy_small_bundle"),
        (S(prepaid_allowance_usd=D(5), client_max_usd=D("0.5"), base_usdc=D(5),
           can_store_key=True), "buy_small_bundle"),
        # under $0.50 of any of them: pay per page
        (S(prepaid_allowance_usd=D("0.49"), client_max_usd=D(5), base_usdc=D(5),
           can_store_key=True), "pay_per_page"),
        # a client with no prepaid support (Tempo/MPP only, or no x402 on Base): per page
        (S(prepaid_allowance_usd=D(5), client_max_usd=D(5), can_store_key=True),
         "pay_per_page"),
        # nowhere to keep a key: credits would be lost with it
        (S(prepaid_allowance_usd=D(5), client_max_usd=D(5), base_usdc=D(40)), "pay_per_page"),
        # an unsettled purchase is reconciled before another prepaid purchase
        (S(purchase_pending=True, **ALLOWANCE), "reconcile"),
        # no way to pay at all: stop and tell the user
        (S(can_pay_per_page=False), "stop"),
        # the founder's wallet scenarios, with a $2 prepaid allowance and a client that pays $2
        (S(prepaid_allowance_usd=D(2), client_max_usd=D(2), base_usdc=D("1.99"),
           can_store_key=True), "buy_bundle"),
        (S(prepaid_allowance_usd=D(2), client_max_usd=D(2), base_usdc=D("0.01"),
           can_store_key=True), "pay_per_page"),
        (S(prepaid_allowance_usd=D(2), client_max_usd=D(2), base_usdc=D("0.002"),
           can_store_key=True), "pay_per_page"),
        # funds for neither (no rail can pay a page): stop, nothing is signed
        (S(prepaid_allowance_usd=D(2), client_max_usd=D(2), base_usdc=D(0), can_store_key=True,
           can_pay_per_page=False), "stop"),
        # declines prepaid (no allowance, no standing budget): per page
        (S(client_max_usd=D(5), base_usdc=D(40), can_store_key=True), "pay_per_page"),
    ],
    ids=["credits", "allowance", "allowance-no-forecast", "standing-recurring",
         "standing-one-read", "no-permission", "pack-allowance", "pack-balance", "sdk-1-cap",
         "under-1", "allowed-0.60", "limit-0.50", "allowed-0.49",
         "no-bundle-client", "no-key-store", "pending", "no-client",
         "wallet-1.99", "wallet-0.01", "wallet-0.002", "wallet-empty", "declines"],
)  # fmt: skip
def test_the_purchasing_order(situation, action):
    assert ex.choose(situation).action == action


def test_paying_per_page_is_never_lost():
    """Every situation in which a $0.002 page was buyable still leads to a paid page: credits
    already held, a prepaid purchase (whose failure ends in per page), or per page itself. No
    purchase goes past permission, the client's limit, the balance on Base or key custody."""
    amounts = [D(0), D("0.5"), D(1), D("1.99"), D(9)]
    grid = itertools.product(
        [0, 1, 2, 3000], [False, True], amounts, amounts, [False, True],
        [D(0), D(1), D(5)], [D(0), D("0.002"), D("0.6"), D("1.5"), D(40)], [False, True],
    )  # fmt: skip
    for credits, pending, allowance, standing, more, cap, usdc, store in grid:
        s = S(credits, pending, allowance, standing, more, cap, usdc, store, True)
        choice = ex.choose(s).action
        assert choice != "stop", s
        if choice.startswith("buy_"):
            price = {"buy_bundle": ex.BUNDLE.usd, "buy_pack": ex.PACK.usd,
                     "buy_small_bundle": ex.SMALL_USD}[choice]
            permission = max(allowance, standing if more else D(0))
            assert price <= min(permission, cap, usdc) and store, s
            assert credits < ex.CREDITS_PER_PAGE and not pending, s
            # A definitive failure of that purchase ends in paying per page, not a stop.
            failed = S(credits, False, D(0), D(0), more, cap, usdc, store, True)
            assert ex.choose(failed).action == "pay_per_page", s
        if choice == "pay_per_page" and credits < 2 and not pending and store:
            # the bundle was passed over only for a stated reason, never for lack of a forecast
            # when an allowance was given
            assert min(allowance, cap, usdc) < ex.SMALL_USD or allowance == 0, s


def test_the_unit_price_is_the_same_on_every_path():
    for offer in ex.OFFERS:
        assert offer.usd / (offer.credits // ex.CREDITS_PER_PAGE) == ex.PAGE_USD


# -- the buyer, against the real Hosted app ----------------------------------------------------
@pytest.fixture
def hosted(tmp_path):
    for name, filename in [("workspaces", "workspaces.py"), ("stripe_checkout",
                           "stripe_checkout.py"), ("chain_check", "chain_check.py"),
                           ("report", "report.py")]:  # fmt: skip
        _load(name, HOSTED / filename)
    svc = _load("budget_gateway_service", HOSTED / "service.py")

    def make(fac, **env):
        settings = svc.Settings.from_env(
            {"BG_DATA_DIR": str(tmp_path / "data"), "BG_X402_PAY_TO": PAY_TO, **BUNDLE_ENV, **env}
        )
        app = svc.create_app(settings, facilitator=fac)
        transport = httpx.ASGITransport(app=app)
        key = asyncio.run(_post(transport, "/v1/workspaces"))["api_key"]
        return app, transport, key

    return make


async def _post(transport, path):
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        return (await c.post(path)).json()


def _buy(transport, key, offer=None, max_usd="1.00", pay_to=PAY_TO, account=None):
    return asyncio.run(ex.buy(offer or ex.BUNDLE, key, account or Account.create(),
                              max_usd=max_usd, base="http://testserver", pay_to=pay_to,
                              network=BASE_SEPOLIA, transport=transport))  # fmt: skip


def _credits(app, key):
    return app.state.ledger._credits_remaining(app.state.ledger.authenticate(key))


def test_an_authorized_bundle_is_bought_once_and_credited(hosted):
    fac = FakeFacilitator()
    app, t, key = hosted(fac)
    result = _buy(t, key)
    assert result["status"] == "settled" and result["credits"] == 1000
    assert _credits(app, key) == 1000 and len(fac.calls_to("settle")) == 1


def test_the_pack_is_bought_the_same_way(hosted):
    app, t, key = hosted(FakeFacilitator())
    assert _buy(t, key, ex.PACK, max_usd="1.00")["status"] == "settled"
    assert _credits(app, key) == 1000


@pytest.mark.parametrize("max_usd", ["0", "0.50", "0.99"])
def test_without_authority_for_the_price_nothing_is_requested(hosted, max_usd):
    fac = FakeFacilitator()
    app, t, key = hosted(fac)
    with pytest.raises(ex.NotBought) as e:
        _buy(t, key, max_usd=max_usd)
    assert e.value.body["error"] == "not_authorized" and fac.calls == []


def test_an_offer_to_another_address_is_refused_before_signing(hosted):
    fac = FakeFacilitator()
    app, t, key = hosted(fac)
    with pytest.raises(ex.NotBought) as e:
        _buy(t, key, pay_to="0x" + "1" * 40)
    assert e.value.body["charged"] is False and fac.calls == [] and _credits(app, key) == 0


def test_an_offer_for_another_amount_is_refused_before_signing(hosted):
    """An offer for another amount than the buyer agreed to is refused, whichever way it differs."""
    fac = FakeFacilitator()
    app, t, key = hosted(fac)
    wrong = ex.Offer("bundle", ex.BUNDLE.path, ex.BUNDLE.usd * 2, ex.BUNDLE.credits * 2)
    with pytest.raises(ex.NotBought):
        _buy(t, key, wrong)
    assert fac.calls == [] and _credits(app, key) == 0


def test_a_bad_key_is_found_before_anything_is_signed(hosted):
    fac = FakeFacilitator()
    _, t, _key = hosted(fac)
    with pytest.raises(ex.NotBought) as e:
        _buy(t, "irw_not-a-key")
    assert e.value.status == 401 and fac.calls == []


def test_a_sales_cap_refusal_is_not_charged(hosted):
    fac = FakeFacilitator()
    app, t, key = hosted(fac, BG_MAX_DAILY_SALES_USD="0.50")
    with pytest.raises(ex.NotBought) as e:
        _buy(t, key)
    assert e.value.status == 503 and fac.calls_to("settle") == [] and _credits(app, key) == 0


def test_a_failed_settlement_is_pending_not_refused_and_never_bought_twice(hosted):
    """The facilitator failed to settle, but the signed transfer may still land on chain: the
    buyer reports it pending, refuses a second purchase, and the credits arrive from chain
    truth exactly once."""
    fac = FakeFacilitator(settle_outcomes=[settle_failure()])
    app, t, key = hosted(fac)
    with pytest.raises(ex.Pending):
        _buy(t, key)
    with pytest.raises(ex.Pending):  # a second attempt stops before signing
        _buy(t, key)
    assert len(fac.calls_to("settle")) == 1 and _credits(app, key) == 0
    app.state.ledger.reconcile_pending(lambda a, n: True)
    assert _credits(app, key) == 1000


def test_a_lost_answer_is_resolved_from_the_ledger_without_paying_again(hosted):
    fac = FakeFacilitator()
    app, inner, key = hosted(fac)

    class LoseThePaidAnswer(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):  # type: ignore[override]
            response = await inner.handle_async_request(request)
            if request.headers.get("payment-signature"):
                await response.aread()
                raise httpx.ReadError("connection dropped after the bundle was paid")
            return response

    result = _buy(LoseThePaidAnswer(), key)
    assert result["status"] == "settled" and result["credits"] == 1000
    assert len(fac.calls_to("settle")) == 1 and _credits(app, key) == 1000


def test_the_example_states_the_live_offers():
    text = (ROOT / "examples" / "web_read" / "prepaid.py").read_text()
    assert ex.PAY_TO == "0xe6177736853CED6E958ae4F6d1B885098D46a7fb"
    assert ex.BUNDLE.atomic == 1_000_000 and ex.PACK.atomic == 1_000_000
    assert "$1" in text and "500 pages" in text and "$0.002" in text


def test_choose_runs_from_the_command_line(capsys):
    assert ex.main(["choose", "--prepaid-allowance-usd", "2", "--client-max-usd", "5",
                    "--base-usdc", "3", "--can-store-key"]) == 0  # fmt: skip
    assert '"action": "buy_bundle"' in capsys.readouterr().out


def _pricing(rails):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/pricing")
        return httpx.Response(200, json={"credits": rails})

    return httpx.MockTransport(handler)


def _rail(path, **extra):
    return {"url": ex.HOSTED + path, "pay_to": ex.PAY_TO, "network": ex.BASE_MAINNET,
            "asset": "USDC", "price_usd": "1.00", **extra}  # fmt: skip


def test_live_offers_states_the_bundle_credits_the_live_offer_grants():
    """The bundle's credits come from the live offer (1,200 with the bonus), never a constant."""
    rails = {"x402_bundle": _rail(ex.BUNDLE.path, credits=1200),
             "x402": _rail(ex.PACK.path, governed_runs=1000)}  # fmt: skip
    bundle, pack = asyncio.run(ex.live_offers(transport=_pricing(rails)))
    assert (bundle.name, bundle.credits, bundle.atomic) == ("bundle", 1200, 1_000_000)
    assert (pack.name, pack.credits) == ("pack", 1000)
    choice = ex.choose(S(prepaid_allowance_usd=D(1), client_max_usd=D(5), base_usdc=D(3),
                         can_store_key=True), (bundle, pack))  # fmt: skip
    assert choice.action == "buy_bundle" and "1,200 credits (600 pages)" in choice.reason


@pytest.mark.parametrize(
    "bad",
    [{"pay_to": "0x" + "1" * 40}, {"network": "eip155:84532"}, {"credits": 999},
     {"url": "https://elsewhere.test/v1/credits/x402/bundle"}, {"price_usd": "one"}],
)  # fmt: skip
def test_live_offers_leaves_out_an_offer_it_cant_trust(bad):
    rails = {"x402_bundle": {**_rail(ex.BUNDLE.path, credits=1200), **bad}}
    assert asyncio.run(ex.live_offers(transport=_pricing(rails))) == ()


def test_live_offers_failing_lookup_means_pay_per_page():
    def down(request):
        raise httpx.ConnectError("down")

    assert asyncio.run(ex.live_offers(transport=httpx.MockTransport(down))) == ()
    assert ex.choose(S(prepaid_allowance_usd=D(5), client_max_usd=D(5), base_usdc=D(5),
                       can_store_key=True), ()).action == "pay_per_page"  # fmt: skip
