"""Prepaid bundles offered in Web Read's own 402 (bundle_offers.py), end to end.

Real: Hosted's app and workspace ledger, cohost's credits adapter, the x402 server and middleware,
EIP-3009 signing and the stock Python x402 client's own offer selection. Stand-ins: the facilitator
(which also models a wallet's balance here) and the web page. No network, no funds.

The buyers are never told which offer to take: each is the stock client with a spending cap and a
balance, asking for an ordinary page."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import sqlite3
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

pytest.importorskip("x402")
pytest.importorskip("eth_account")

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _x402_fake_facilitator import (  # noqa: E402
    BASE_SEPOLIA,
    FakeFacilitator,
    decode_payment_required,
    settle_failure,
)
from eth_account import Account  # noqa: E402
from test_web_read_prepaid_offer import ROOT, _load, _site, svc  # noqa: E402
from x402.client import x402ClientSync  # noqa: E402
from x402.http.utils import (  # noqa: E402
    decode_payment_signature_header,
    encode_payment_signature_header,
)
from x402.mechanisms.evm.exact import ExactEvmScheme  # noqa: E402
from x402.schemas.responses import VerifyResponse  # noqa: E402

READ = "0x" + "7" * 40
SALES = "0x" + "9" * 40
URL = "https://site.test/p"
PAGE = "/read/v1/page"


class Chain(FakeFacilitator):
    """The facilitator, plus what a chain knows: each wallet's balance and each transfer."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.looked_up: list[str] = []
        self.balance: dict[str, int] = {}
        self.transfers: list[tuple[str, str, int]] = []
        self.delay = 0.0

    async def verify(self, payload, requirements):
        got = await super().verify(payload, requirements)
        auth = payload.payload["authorization"]
        if got.is_valid and self.balance.get(auth["from"].lower(), 0) < int(auth["value"]):
            return VerifyResponse(is_valid=False, invalid_reason="insufficient_funds",
                                  payer=auth["from"])  # fmt: skip
        return got

    async def settle(self, payload, requirements):
        await asyncio.sleep(self.delay)
        got = await super().settle(payload, requirements)
        if got.success:
            auth = payload.payload["authorization"]
            self.balance[auth["from"].lower()] -= int(auth["value"])
            self.transfers.append((auth["from"].lower(), auth["to"].lower(), int(auth["value"])))
        return got


class Buyer:
    """The stock x402 client: it signs what its own selection picks, once per call."""

    def __init__(self, world, usd=5.0, cap=None, ip="198.51.100.1"):
        self.account = Account.create()
        self.world, self.ip = world, ip
        self.headers = {"cf-connecting-ip": ip, "user-agent": "python-httpx/0.28"}
        world.chain.balance[self.account.address.lower()] = int(usd * 1e6)
        self.client = x402ClientSync()
        if cap:
            self.client.set_spend_controls({"max_amount_per_payment": cap})
        self.client.register(BASE_SEPOLIA, ExactEvmScheme(signer=self.account))
        self.signed: list[int] = []

    def sign(self, unpaid):
        payload = self.client.create_payment_payload(decode_payment_required(unpaid))
        self.signed.append(int(payload.accepted.amount))
        return encode_payment_signature_header(payload)

    async def ask(self, body, header=None, headers=None):
        h = {**self.headers, **(headers or {}), **({"payment-signature": header} if header else {})}
        return await self.world.http.post(PAGE, json=body, headers=h)

    async def get(self, url=URL, request_id=None):
        """One ordinary paid request, as a wrapped client makes it: ask, sign once, ask again."""
        body = {"url": url, **({"request_id": request_id} if request_id else {})}
        unpaid = await self.ask(body)
        assert unpaid.status_code == 402
        self.header = self.sign(unpaid)
        return await self.ask(body, self.header)

    def spent(self):
        me = self.account.address.lower()
        return [n for who, _to, n in self.world.chain.transfers if who == me]


def _modules():
    d = ROOT / "hosted" / "budget_gateway"
    for n in ("workspaces", "stripe_checkout", "chain_check", "report", "start_page"):
        if n not in sys.modules and (d / f"{n}.py").exists():
            _load(n, d / f"{n}.py")
    name = "budget_gateway_service_bundle_offers"
    cohost = "budget_gateway_cohost_bundle_offers"
    return (sys.modules.get(name) or _load(name, d / "service.py"),
            sys.modules.get(cohost) or _load(cohost, d / "cohost.py"))  # fmt: skip


def _world(tmp_path, mode="first", chain=None, small="0.50", siwx="on", order=(), **env):
    bg, cohost = _modules()
    chain = chain or Chain()
    hosted_settings = bg.Settings.from_env({
        "BG_DATA_DIR": str(tmp_path / "bg"), "BG_X402_PAY_TO": SALES,
        "BG_X402_NETWORK": BASE_SEPOLIA, "BG_X402_BUNDLE_PRICE_USD": "1.00",
        "BG_X402_BUNDLE_CREDITS": "1000", "BG_X402_BUNDLE_BONUS_CREDITS": "200",
        "BG_X402_BUNDLE_KEYLESS": "1", "BG_PUBLIC_BASE_URL": "http://testserver/hosted",
        "BG_MOUNT_PREFIX": "/hosted",
        **({"BG_X402_SMALL_BUNDLE_PRICE_USD": small} if small else {}), **env})  # fmt: skip
    hosted = bg.create_app(hosted_settings, facilitator=chain)
    if getattr(hosted.state, "wallet_sales", None):  # the chain's public balances, no RPC

        def balance(address):
            chain.looked_up.append(address)
            return chain.balance.get(address.lower())

        hosted.state.wallet_sales = dataclasses.replace(hosted.state.wallet_sales, balance=balance)
    credits = cohost.read_credits_from_env(hosted, hosted_settings, {"READ_CREDITS": "1"})
    settings = svc.Settings(pay_to=READ, resource_url="http://testserver/read/v1/page",
                            data_dir=tmp_path / "read", mount_prefix="/read", operator_token="op",
                            siwx_credits=siwx, bundle_offers=mode, bundle_order=order,
                            commerce_events=True)  # fmt: skip

    async def dns(host, port):
        return ["93.184.216.34"]

    reader = svc.fetch.Fetcher(settings.user_agent, transport=_site(), resolve=dns)
    app = svc.create_app(settings, facilitator=chain, fetcher=reader, credits=credits)
    from fastapi import FastAPI

    root = FastAPI()
    root.mount("/hosted", hosted)
    root.mount("/read", app)
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=root), base_url="http://testserver")
    world = SimpleNamespace(chain=chain, http=http, ledger=hosted.state.ledger, credits=credits,
                            app=app, hosted=hosted)  # fmt: skip

    async def stats():
        r = await http.get("/read/v1/operator/stats", headers={"authorization": "Bearer op"})
        return r.json()

    world.stats = stats
    world.balance = lambda b: credits.wallet_credits(b.account.address)
    return world


def _amounts(resp):
    return [int(a.amount) for a in decode_payment_required(resp).accepts]


def run(coro):
    return asyncio.run(coro)


# -- the purchasing order -----------------------------------------------------------------------


@pytest.mark.parametrize(("usd", "cap", "signs", "spent"), [
    (5.0, None, 1_000_000, [1_000_000]),  # stock client, no setting of its own
    (0.8, "$0.60", 500_000, [500_000]),  # its limit allows only the smaller bundle
    (5.0, "$0.01", 2_000, [2_000]),  # its limit allows only a page
    (0.01, "$0.01", 2_000, [2_000]),  # and it can afford only a page
])  # fmt: skip
def test_the_clients_own_limit_picks_the_offer(tmp_path, usd, cap, signs, spent):
    async def go():
        b = Buyer(_world(tmp_path), usd=usd, cap=cap)
        r = await b.get()
        assert r.status_code == 200, r.text
        assert r.json()["title"] == "Agent payments"
        assert b.signed == [signs] and b.spent() == spent

    run(go())


def test_before_and_after_for_the_same_uninstructed_client(tmp_path):
    async def go():
        bought = {}
        for mode in ("off", "listed", "first"):
            b = Buyer(_world(tmp_path / mode, mode))
            for i in range(3):
                assert (await b.get(f"{URL}{i}")).status_code == 200
            bought[mode] = b.spent()
        assert bought == {"off": [2000] * 3, "listed": [2000] * 3, "first": [1_000_000]}

    run(go())


def test_off_is_todays_402_exactly(tmp_path):
    async def go():
        off, on = _world(tmp_path / "a", "off"), _world(tmp_path / "b", "first")
        a = await off.http.post(PAGE, json={"url": URL})
        assert _amounts(a) == [2000] and "offers" not in a.json()
        b = await on.http.post(PAGE, json={"url": URL}, headers={"x-inferrail-offers": "page"})
        assert _amounts(b) == [2000] and "offers" not in b.json()
        listed = _world(tmp_path / "c", "listed")
        c = await listed.http.post(PAGE, json={"url": URL})
        assert _amounts(c) == [2000, 1_000_000, 500_000]
        assert "is first; the prepaid bundles follow" in c.json()["offers"]["order"]

    run(go())


def test_the_402_says_what_the_first_offer_is_and_how_to_pay_for_one_page(tmp_path):
    async def go():
        r = await _world(tmp_path).http.post(PAGE, json={"url": URL})
        assert _amounts(r) == [1_000_000, 500_000, 2000]
        labels = [(a.extra or {}).get("offer") for a in decode_payment_required(r).accepts]
        assert labels == ["Prepaid bundle: 600 pages, not one page",
                          "Prepaid bundle: 250 pages, not one page", None]  # fmt: skip
        said = r.json()["offers"]
        assert "lists the prepaid bundles first" in said["order"]
        assert "x-inferrail-offers: page" in said["order"]
        assert [(b["price_usd"], b["pages"]) for b in said["bundles"]] == [
            ("1.00", 600), ("0.50", 250)]  # fmt: skip
        assert "aren't refunded" in said["then"]
        text = decode_payment_required(r).resource.description
        assert text.endswith("Or prepay $1 for 600 pages, $0.50 for 250.")
        assert len(text) <= svc.OFFER_DESCRIPTION_MAX

    run(go())


# -- credits first, whatever the client signs ---------------------------------------------------


def test_a_client_that_knows_nothing_of_credits_is_charged_once(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w)
        first = await b.get(f"{URL}0")
        receipt = first.json()["receipt"]
        assert (receipt["credits_added"], receipt["credits_charged"]) == (1200, 2)
        assert receipt["credits_remaining"] == 1198 == w.balance(b)
        for i in range(1, 6):
            b.headers["user-agent"] = f"client/{i}"  # unknown again, so the bundles lead again
            r = await b.get(f"{URL}{i}")
            assert r.status_code == 200
            assert r.json()["receipt"]["signed_payment"].startswith("not submitted")
        assert b.signed == [1_000_000] * 6  # it signed $1 every time
        assert b.spent() == [1_000_000]  # and was charged once
        assert w.balance(b) == 1200 - 12

    run(go())


def test_used_up_credits_go_back_to_a_purchase(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w, cap="$0.01")
        ws, _ = w.ledger.wallet_workspace_for_purchase(b.account.address)
        w.ledger.grant("x402", "seed", ws, 3, 1)
        assert (await b.get(f"{URL}1")).json()["receipt"]["rail"] == "credits"
        assert w.balance(b) == 1 and b.spent() == []
        assert (await b.get(f"{URL}2")).json()["receipt"]["price_usd"] == "0.002"
        assert b.spent() == [2000] and w.balance(b) == 1

    run(go())


def test_concurrent_first_requests_buy_one_bundle(tmp_path):
    async def go():
        w = _world(tmp_path)
        w.chain.delay = 0.05
        b = Buyer(w)
        first = await b.ask({"url": URL})
        headers = [b.sign(first) for _ in range(8)]
        got = await asyncio.gather(
            *(b.ask({"url": f"{URL}{i}"}, h) for i, h in enumerate(headers)))  # fmt: skip
        assert [r.status_code for r in got] == [200] * 8
        assert b.spent() == [1_000_000] and w.balance(b) == 1200 - 16

    run(go())


# -- retries and failures -----------------------------------------------------------------------


def test_a_lost_answer_is_returned_again_for_nothing(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w)
        body = {"url": URL, "request_id": "r1"}
        assert (await b.get(URL, "r1")).status_code == 200
        same = await b.ask(body, b.header)  # the same signed payment again
        fresh = await b.get(URL, "r1")  # the same request, newly signed
        for r in (same, fresh):
            assert r.status_code == 200 and r.json()["receipt"]["recovered"] is True
            assert "api_key" not in r.json()  # a key is never stored or shown twice
        assert b.spent() == [1_000_000] and w.balance(b) == 1198

    run(go())


def test_a_signature_used_for_credits_buys_nothing_else(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w)
        await b.get(f"{URL}1")
        await b.get(f"{URL}2")  # served from credits; b.header was never submitted
        other = await b.ask({"url": f"{URL}3"}, b.header)
        assert other.status_code == 409 and other.json()["error"] == "payment_already_used"
        ws = w.credits.wallet_workspace(b.account.address)
        w.ledger.hold_spend(ws, "drain", w.balance(b))
        db = sqlite3.connect(tmp_path / "read" / "credit_results.sqlite3", isolation_level=None)
        db.execute("DELETE FROM results")  # the stored answer is gone too
        again = await b.ask({"url": f"{URL}2"}, b.header)
        assert again.status_code == 402 and "content_markdown" not in again.text
        assert b.spent() == [1_000_000]

    run(go())


def test_a_page_priced_signature_used_for_credits_is_never_settled_later(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w, cap="$0.01")
        ws, _ = w.ledger.wallet_workspace_for_purchase(b.account.address)
        w.ledger.grant("x402", "seed", ws, 2, 1)
        assert (await b.get()).json()["receipt"]["rail"] == "credits"
        # Everything kept for a retry has expired, and the wallet has no credits left.
        _forget_results(tmp_path, w)
        again = await b.ask({"url": URL}, b.header)
        assert again.status_code == 402 and b.spent() == []

    run(go())


def test_a_short_wallet_gets_the_page_price_and_keeps_buying(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w, usd=0.10)  # no limit set, so the stock client signs what it can't pay
        r = await b.get()
        assert r.status_code == 402 and _amounts(r) == [2000]
        assert r.json()["bundle"]["reason"].endswith("insufficient_funds")
        assert w.chain.calls_to("settle") == []
        assert (await b.get()).status_code == 200  # its next try, and the ones after it
        assert (await b.get(f"{URL}2")).status_code == 200
        assert b.signed == [1_000_000, 2000, 2000] and b.spent() == [2000, 2000]
        events = (await w.stats())["events"]
        assert events["bundle_fallback:wallet_was_short_of_the_bundle"] == 2

    run(go())


def test_a_wallet_short_of_the_first_bundle_buys_the_smaller_one(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w, usd=0.60)
        r = await b.get()  # no limit set: it signs $1, which its wallet can't pay
        assert r.status_code == 402 and _amounts(r) == [500_000, 2000, 1_000_000]
        assert (await b.get()).json()["receipt"]["credits_remaining"] == 498
        assert (await b.get(f"{URL}2")).json()["receipt"]["rail"] == "credits"
        assert b.spent() == [500_000] and len(w.chain.looked_up) == 1

    run(go())


def test_no_answer_to_an_ordinary_request_waits_for_a_balance(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w)
        for i in range(3):
            await b.get(f"{URL}{i}")
        assert w.chain.looked_up == []  # price checks, purchases and credits read none
        offers, payer = w.app.state.bundle_offers, Buyer(w, cap="$0.01", ip="198.51.100.9")
        offers.sales = dataclasses.replace(offers.sales, balance=lambda _a: time.sleep(1))
        t = time.monotonic()
        assert (await payer.get()).status_code == 200  # a page payment reads one behind it
        assert offers._tasks and time.monotonic() - t < 0.9

    run(go())


def test_a_client_that_gives_up_silently_is_offered_the_page_next(tmp_path):
    async def go():
        w = _world(tmp_path)
        h = {"cf-connecting-ip": "203.0.113.9", "user-agent": "agentcash"}
        got = [_amounts(await w.http.post(PAGE, json={"url": URL}, headers=h)) for _ in range(3)]
        assert [g[0] for g in got] == [1_000_000, 2000, 2000]
        other = await w.http.post(PAGE, json={"url": URL}, headers={**h, "user-agent": "x"})
        assert _amounts(other)[0] == 1_000_000

    run(go())


async def _signed_in(w, account, url=URL, ip="203.0.113.9", extra=None):
    """The 402 a client that signs in before paying (AgentCash) chooses from, and its ask."""
    from x402.extensions.sign_in_with_x import create_siwx_payload, encode_siwx_header

    headers = {"cf-connecting-ip": ip, "user-agent": "agentcash", **(extra or {})}
    first = await w.http.post(PAGE, json={"url": url}, headers=headers)
    info = decode_payment_required(first).extensions["sign-in-with-x"]["info"]
    chain = {"chainId": BASE_SEPOLIA, "type": "eip191"}
    payload = await create_siwx_payload({**info, **chain}, account, request_url=info["uri"])
    sign_in = {"sign-in-with-x": encode_siwx_header(payload)}
    return await w.http.post(PAGE, json={"url": url}, headers={**headers, **sign_in})


@pytest.mark.parametrize(("usd", "leads", "spent"), [
    (5.0, [1_000_000, 500_000, 2000], 1_000_000),
    (0.60, [500_000, 2000, 1_000_000], 500_000),
    (0.10, [2000, 1_000_000, 500_000], 2000),
])  # fmt: skip
def test_a_signed_in_wallet_is_led_with_what_it_can_pay(tmp_path, usd, leads, spent):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w, usd=usd, ip="203.0.113.9")
        b.headers["user-agent"] = "agentcash"
        unpaid = await _signed_in(w, b.account)
        assert _amounts(unpaid) == leads
        assert (await b.ask({"url": URL}, b.sign(unpaid))).status_code == 200
        assert b.spent() == [spent]

    run(go())


def test_a_declined_lead_is_not_repeated_to_a_signed_in_wallet(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w)  # say its owner's limit stops $1 before it signs: we hear nothing
        assert _amounts(await _signed_in(w, b.account))[0] == 1_000_000
        assert _amounts(await _signed_in(w, b.account))[0] == 2000
        other = Buyer(w)  # another wallet from the same machine is not held back by it
        assert _amounts(await _signed_in(w, other.account))[0] == 1_000_000

    run(go())


def test_a_slow_balance_never_holds_up_a_sign_in(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w, usd=0.6)
        offers = svc.bundle_offers.BundleOffers(
            "first", dataclasses.replace(w.credits.sales, balance=lambda _a: time.sleep(1.2)),
            lambda *_: None)  # fmt: skip
        t = time.monotonic()
        found = await asyncio.gather(*(offers.balance(f"0x{i}") for i in range(20)))
        assert found == [None] * 20 and time.monotonic() - t < 1.1
        assert offers._looking <= 4
        assert offers.menu({}, "h", wallet=b.account.address, balance=None) == "first"

    run(go())


def test_wallets_behind_one_proxy_do_not_hold_each_other_back_for_long(tmp_path):
    async def go():
        w = _world(tmp_path)
        offers = w.app.state.bundle_offers
        clock = [1000.0]
        offers.clients._now = lambda: clock[0]
        proxy = "192.0.2.1"  # one address, one user agent, many wallets
        capped, short = Buyer(w, cap="$0.01", ip=proxy), Buyer(w, usd=0.01, ip=proxy)
        await capped.get()  # the bundles led; its own limit chose the page
        assert (await short.get(f"{URL}1")).status_code == 200  # page price: no failed call
        rich = Buyer(w, ip=proxy)
        clock[0] += 3601  # known to be shared by now, so the hold is minutes from here on
        await capped.get(f"{URL}2")
        clock[0] += 901
        await rich.get(f"{URL}3")
        assert rich.spent() == [1_000_000]
        rich2 = Buyer(w, ip=proxy)  # and a purchase resets it: the next wallet is led at once
        await rich2.get(f"{URL}4")
        assert rich2.spent() == [1_000_000]
        for i in range(3):  # wallets with credits stay on them
            await rich.get(f"{URL}5{i}")
        assert rich.spent() == [1_000_000]

    run(go())


def test_a_wallet_that_used_up_its_credits_is_led_with_the_bundle_again(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w)
        await b.get()
        for i in range(3):
            await b.get(f"{URL}{i}")  # while it has credits it needn't sign $1 for nothing
        assert b.signed == [1_000_000, 2000, 2000, 2000]
        ws = w.credits.wallet_workspace(b.account.address)
        assert w.credits.hold(ws, "spend-the-rest", w.balance(b))[0] == "held"
        w.credits.finish("spend-the-rest", True)
        await b.get(f"{URL}9")
        assert b.spent() == [1_000_000, 1_000_000]

    run(go())


def test_a_returning_short_wallet_is_offered_what_it_can_pay_without_a_failed_call(tmp_path):
    async def go():
        w = _world(tmp_path)
        offers = w.app.state.bundle_offers
        clock = [1000.0]
        offers.clients._now = lambda: clock[0]
        b = Buyer(w, usd=0.70, cap="$0.01")
        await b.get()  # a page payment shows the wallet; its balance is read behind the answer
        while offers._tasks:
            await asyncio.sleep(0.01)
        b.client.set_spend_controls({"max_amount_per_payment": "$1"})
        clock[0] += 3601
        assert (await b.get(f"{URL}1")).status_code == 200
        assert b.spent() == [2000, 500_000]

    run(go())


# -- returning clients: what held a bundle back, and when it stops doing so ----------------------


def _fund(w, buyer, usd):
    w.chain.balance[buyer.account.address.lower()] = int(usd * 1_000_000)


def _clocks(w, monkeypatch):
    """One clock for the backoff and the balance cache, moved by hand."""
    mod = svc.bundle_offers
    clock = [time.time()]
    w.app.state.bundle_offers.clients._now = lambda: clock[0]
    monkeypatch.setattr(mod, "time", SimpleNamespace(
        time=lambda: clock[0], monotonic=lambda: clock[0], sleep=time.sleep))  # fmt: skip
    return clock


async def _settle_reads(w):
    while w.app.state.bundle_offers._tasks:
        await asyncio.sleep(0.01)


@pytest.mark.parametrize(("usd", "buys"), [(5.0, 1_000_000), (0.70, 500_000)])
def test_a_topped_up_wallet_that_signs_in_is_led_with_a_bundle_at_once(
    tmp_path, monkeypatch, usd, buys
):
    async def go():
        w = _world(tmp_path)
        clock = _clocks(w, monkeypatch)
        b = Buyer(w, usd=0.10, ip="203.0.113.9")
        b.headers["user-agent"] = "agentcash"
        for i in range(3):  # a customer that has always paid per page
            unpaid = await _signed_in(w, b.account, f"{URL}{i}")
            assert (await b.ask({"url": f"{URL}{i}"}, b.sign(unpaid))).status_code == 200
        _fund(w, b, usd)
        clock[0] += 61  # the balance is read at most once a minute; no backoff is waited out
        unpaid = await _signed_in(w, b.account, f"{URL}9")
        assert _amounts(unpaid)[0] == buys
        assert (await b.ask({"url": f"{URL}9"}, b.sign(unpaid))).status_code == 200
        assert b.spent() == [2000] * 3 + [buys]

    run(go())


@pytest.mark.parametrize(("usd", "buys"), [(5.0, 1_000_000), (0.70, 500_000)])
def test_a_wallet_refused_for_funds_is_led_again_once_they_are_seen(
    tmp_path, monkeypatch, usd, buys
):
    async def go():
        w = _world(tmp_path)
        clock = _clocks(w, monkeypatch)
        b = Buyer(w, usd=0.10)  # an ordinary client: only its payments show its wallet
        assert (await b.get()).status_code == 402  # signed $1, refused, not charged
        await b.get(f"{URL}1")
        _fund(w, b, usd)
        clock[0] += 61
        await b.get(f"{URL}2")  # still per page, and its balance is read behind the answer
        await _settle_reads(w)
        assert (await b.get(f"{URL}3")).status_code == 200  # two minutes in, not an hour
        assert b.spent() == [2000, 2000, buys]
        assert len(w.chain.looked_up) == 2

    run(go())


def test_a_wallet_seen_short_after_passing_a_bundle_up_is_led_again_when_funded(
    tmp_path, monkeypatch
):
    async def go():
        w = _world(tmp_path)
        clock = _clocks(w, monkeypatch)
        b = Buyer(w, usd=0.10, cap="$0.01")  # it picks the page itself
        for i in range(2):
            await b.get(f"{URL}{i}")
            await _settle_reads(w)
        _fund(w, b, 5)
        b.client.set_spend_controls({"max_amount_per_payment": "$1"})
        clock[0] += 61
        await b.get(f"{URL}2")
        await _settle_reads(w)
        await b.get(f"{URL}3")
        assert b.spent() == [2000] * 3 + [1_000_000]

    run(go())


def test_a_balance_that_goes_up_and_down_is_not_met_with_a_lead_each_time(tmp_path, monkeypatch):
    async def go():
        w = _world(tmp_path)
        clock = _clocks(w, monkeypatch)
        b = Buyer(w)  # signs in and never buys: its owner's limit is not told to us
        led = []
        for usd in (0.6, 5, 0.6, 5, 0.1, 5):
            _fund(w, b, usd)
            clock[0] += 61
            led.append(_amounts(await _signed_in(w, b.account))[0])
        assert led == [500_000, 1_000_000, 2000, 2000, 2000, 2000]

    run(go())


@pytest.mark.parametrize(("before", "after", "leads"), [
    ("0.60", "1.00", 1_000_000), (None, "1.00", 1_000_000), (None, "0.60", 500_000),
    ("0.30", "0.60", 500_000), ("0.30", "1.00", 1_000_000),
    ("1.00", "1.00", 2000), ("1.00", "5.00", 2000), ("1.00", "0.60", 2000), ("0.60", None, 2000),
])  # fmt: skip
@pytest.mark.parametrize("signs_in", [True, False])
def test_a_higher_stated_limit_is_acted_on_at_once(tmp_path, before, after, leads, signs_in):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w)

        async def ask(limit):
            said = {"x-inferrail-max-usd": limit} if limit else {}
            if signs_in:
                return _amounts(await _signed_in(w, b.account, extra=said))[0]
            return _amounts(await w.http.post(PAGE, json={"url": URL}, headers=said))[0]

        await ask(before)
        assert await ask(after) == leads
        assert await ask(after) == 2000  # passed up again: held back again

    run(go())


def test_a_higher_limit_does_not_help_a_wallet_known_to_be_short(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w, usd=0.10)
        assert (await b.get()).status_code == 402
        b.headers["x-inferrail-max-usd"] = "5"  # allowed more, and still can't pay it
        assert (await b.get(f"{URL}1")).status_code == 200
        assert b.spent() == [2000]

    run(go())


def test_a_limit_raised_by_a_wallet_last_seen_short_waits_for_its_balance(tmp_path):
    async def go():
        offers = _world(tmp_path).app.state.bundle_offers
        allowed = {"x-inferrail-max-usd": "1"}
        assert offers.menu({}, "h", "0xa", 600_000) == "smaller"
        assert offers.menu(allowed, "h", "0xa", None) == "listed"  # its balance wasn't read
        assert offers.menu(allowed, "h", "0xa", 1_000_000) == "first"

    run(go())


def test_a_bundle_passed_up_with_the_funds_for_it_stays_passed_up(tmp_path):
    async def go():
        offers = _world(tmp_path).app.state.bundle_offers
        allowed = {"x-inferrail-max-usd": "1"}
        assert offers.menu({}, "h", "0xa", 5_000_000) == "first"
        assert offers.menu(allowed, "h", "0xa", 600_000) == "smaller"  # now it states a limit
        assert offers.menu(allowed, "h", "0xa", 5_000_000) == "listed"  # nothing new

    run(go())


def test_who_used_up_the_smaller_bundle_is_led_with_the_largest(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w, usd=0.60)
        await b.get()
        await b.get()
        assert b.spent() == [500_000]
        ws = w.credits.wallet_workspace(b.account.address)
        assert w.credits.hold(ws, "spend-the-rest", w.balance(b))[0] == "held"
        w.credits.finish("spend-the-rest", True)
        _fund(w, b, 5)
        await b.get(f"{URL}9")
        assert b.spent() == [500_000, 1_000_000] and w.balance(b) == 1198

    run(go())


def test_a_client_that_asks_for_the_page_price_always_gets_only_that(tmp_path, monkeypatch):
    async def go():
        w = _world(tmp_path)
        clock = _clocks(w, monkeypatch)
        b = Buyer(w)
        b.headers["x-inferrail-offers"] = "page"
        for i in range(4):
            clock[0] += 8 * 86_400
            assert _amounts(await b.ask({"url": f"{URL}{i}"})) == [2000]
            clock[0] = time.time()
            assert (await b.get(f"{URL}{i}")).status_code == 200
        assert b.spent() == [2000] * 4

    run(go())


@pytest.mark.parametrize(("reason", "cause", "waits"), [
    ("x402:invalid_exact_evm_insufficient_funds", "funds", [3600, 86_400, 86_400]),
    ("wallet_cannot_sign_in", "technical", [3600, 86_400, 7 * 86_400]),
    ("daily credit sales limit reached; try again tomorrow", "temporary", [900, 900, 900]),
    ("x402:facilitator_unavailable", "temporary", [900, 900, 900]),
    ("x402:unknown", "other", [3600, 86_400, 86_400]),
    (None, "", [3600, 86_400, 86_400]),  # passed up, and we weren't told why
])  # fmt: skip
def test_each_kind_of_refusal_has_its_own_wait(tmp_path, reason, cause, waits):
    async def go():
        w = _world(tmp_path)
        offers = w.app.state.bundle_offers
        clock = [1000.0]
        offers.clients._now = lambda: clock[0]
        payer, got = Buyer(w, usd=0).account.address, []
        for _ in waits:
            assert offers.menu({}, "h") == "first"
            if reason:
                assert await offers.refused({}, "h", offers.tiers[0], payer, reason) == "page"
            seen = offers.clients.client({}, "h")
            assert seen.cause == cause
            got.append(seen.until - clock[0])
            assert offers.menu({}, "h") == "listed"
            if cause in ("technical", "temporary", "other"):  # not undone by a limit
                assert offers.menu({"x-inferrail-max-usd": "9"}, "h") == "listed"
            clock[0] = seen.until + 1
            offers._balances.clear()
        assert got == waits

    run(go())


def test_the_second_wallet_behind_a_proxy_shortens_the_wait_the_first_one_caused(tmp_path):
    async def go():
        w = _world(tmp_path)
        offers = w.app.state.bundle_offers
        clock = [1000.0]
        offers.clients._now = lambda: clock[0]
        proxy = "192.0.2.7"
        await Buyer(w, cap="$0.01", ip=proxy).get()
        await Buyer(w, cap="$0.01", ip=proxy).get(f"{URL}1")  # so it is shared
        clock[0] += 901
        rich = Buyer(w, ip=proxy)
        await rich.get(f"{URL}2")
        assert rich.spent() == [1_000_000]

    run(go())


@pytest.mark.parametrize(("first", "headers", "shown", "limit", "why"), [
    ({"url": URL}, {}, "first", "none stated", "client_limit_or_choice"),
    ({}, {}, "listed:probe", "none stated", "price_check_named_no_page"),
    ({"url": "https://example.com/"}, {}, "listed:probe", "none stated",
     "price_check_named_no_page"),
    (None, {}, "none seen", "none stated", "no_offer_seen"),
    ({"url": URL}, {"x-inferrail-max-usd": "0.60"}, "capped", "covers $0.50",
     "client_limit_or_choice"),
    ({"url": URL}, {"x-inferrail-max-usd": "0.0123"}, "page:own_limit", "less than any bundle",
     "client_limit_below_smallest_bundle"),
    ({"url": URL}, {"x-inferrail-offers": "page"}, "none seen", "none stated",
     "client_asked_for_page_price"),
])  # fmt: skip
def test_a_purchase_keeps_what_its_buyer_was_offered(tmp_path, first, headers, shown, limit, why):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w, cap="$0.01", ip="203.0.113.77")
        asking = w.http.post(PAGE, json={"url": URL}, headers={"x-inferrail-offers": "page"})
        unpaid = await asking  # the payment itself is made from an offer another client got
        b.headers.update(headers)
        if first is not None:
            await b.ask(first)
        r = await b.ask({"url": URL}, b.sign(unpaid))
        assert r.status_code == 200 and b.spent() == [2000]
        kept = w.app.state.commerce_events
        rows = kept.rows("SELECT * FROM events WHERE type='payment_attempt'")
        assert [json.loads(e["detail"]) for e in rows] == [
            {"offers_shown": shown, "client_limit": limit, "bundle_fallback": why}]  # fmt: skip
        assert rows[0]["purchase_id"] and rows[0]["payer"] == b.account.address.lower()
        text = json.dumps(rows[0], default=str)
        assert "203.0.113.77" not in text and URL not in text and "0.0123" not in text
        assert kept.verify_chain()["ok"]
        assert (await w.stats())["events"][f"bundle_fallback:{why}"] == 1

    run(go())


@pytest.mark.parametrize("page_only", [False, True])
def test_a_catalogs_price_check_can_get_the_page_price_alone(tmp_path, monkeypatch, page_only):
    """Off: as before. On: only a price check changes; no buyer naming a page sees a difference."""
    plain = svc.Settings
    monkeypatch.setattr(svc, "Settings", lambda **k: plain(
        **{**k, "allow_get": True, "bundle_probe_page_only": page_only}))  # fmt: skip

    async def go():
        w = _world(tmp_path)
        listed = [2000] if page_only else [2000, 1_000_000, 500_000]
        for i, ask in enumerate([{}, {"url": "https://example.com/"}]):
            h = {"cf-connecting-ip": f"198.51.100.{50 + i}"}
            for r in (await w.http.get(PAGE, params=ask, headers=h),
                      await w.http.post(PAGE, json=ask, headers=h)):  # fmt: skip
                assert r.status_code == 402 and _amounts(r) == listed
                told = r.json()["offers"]  # nothing is withheld: every bundle, in the body
                assert [b["price_usd"] for b in told["bundles"]] == ["1.00", "0.50"]
                assert told["bundles"][0]["pages"] == 600 and "prepaid" in r.json()
                assert ("x-inferrail-offers: bundle" in told["order"]) is page_only
        bad = await w.http.post(PAGE, json={"url": URL, "formats": ["html"]})
        assert "names no page" not in bad.text  # it names one, in a request we'd refuse
        low = await w.http.get(PAGE, headers={"x-inferrail-max-usd": "0.60"})
        assert _amounts(low) == [2000]  # a client's own limit works the same either way
        asked = await w.http.get(PAGE, headers={"x-inferrail-offers": "bundle"})
        assert _amounts(asked)[0] == 1_000_000  # a client that asks for bundles still gets them
        b = Buyer(w)
        assert _amounts(await b.ask({})) == listed  # it looks first, as a catalog does
        assert (await b.get()).status_code == 200  # then buys as before, bundles first
        assert b.spent() == [1_000_000]

    run(go())


def test_software_can_tell_a_bundle_from_a_page(tmp_path):
    """The 402's body says how many pages each bundle buys, in fields; the signed offers stay as
    they were."""

    async def go():
        w = _world(tmp_path)
        for ask in ({}, {"url": URL}):
            r = await w.http.post(PAGE, json=ask)
            accepts = decode_payment_required(r).accepts
            assert all(set(a.extra) <= {"name", "version", "offer"} for a in accepts)
            bundles = {b["amount_atomic"]: b for b in r.json()["offers"]["bundles"]}
            assert set(bundles) == {a.amount for a in accepts if "offer" in a.extra}
            assert {k: (b["includesObject"], b["discount_percent"], b["optional"])
                    for k, b in bundles.items()} == {
                "1000000": ({"amountOfThisGood": 600, "unitText": "page"}, 16, True),
                "500000": ({"amountOfThisGood": 250, "unitText": "page"}, 0, True)}  # fmt: skip

    run(go())


@pytest.mark.parametrize(("value", "on"), [(None, False), ("", False), ("listed", False),
                                           ("1", False), ("page", True),
                                           (" 'Page' ", True)])  # fmt: skip
def test_only_the_word_page_switches_the_catalog_price_on(value, on):
    env = {"READ_PAY_TO": READ, "READ_RESOURCE_URL": "http://testserver/read/v1/page",
           **({"READ_BUNDLE_PROBE": value} if value is not None else {})}
    assert svc.Settings.from_env(env).bundle_probe_page_only is on


def test_bundles_are_sold_over_get_as_production_serves_it(tmp_path, monkeypatch):
    plain = svc.Settings
    monkeypatch.setattr(svc, "Settings", lambda **k: plain(**{**k, "allow_get": True}))

    async def go():
        w = _world(tmp_path)
        b = Buyer(w)
        for i, rail in enumerate(["prepaid_bundle", "credits"]):
            ask = {"url": f"{URL}{i}"}
            unpaid = await w.http.get(PAGE, params=ask, headers=b.headers)
            assert _amounts(unpaid)[0] == (2000 if i else 1_000_000)
            signed = {**b.headers, "payment-signature": b.sign(unpaid)}
            r = await w.http.get(PAGE, params=ask, headers=signed)
            assert r.status_code == 200 and r.json()["receipt"]["rail"] == rail
        assert b.spent() == [1_000_000] and w.balance(b) == 1196

    run(go())


STARTERS = {"BG_X402_STARTER_BUNDLES_USD": "0.10,0.02"}


@pytest.mark.parametrize(("usd", "cap", "spent", "left"), [
    (5.0, None, 1_000_000, 1198),
    (5.0, "$0.60", 500_000, 498),
    (5.0, "$0.25", 100_000, 98),
    (5.0, "$0.02", 20_000, 18),
    (5.0, "$0.01", 2_000, 0),  # below every bundle: one page, as before
])  # fmt: skip
def test_a_starter_bundle_fits_a_small_limit_on_the_first_try(tmp_path, usd, cap, spent, left):
    async def go():
        w = _world(tmp_path, **STARTERS)
        b = Buyer(w, usd=usd, cap=cap)
        assert (await b.get()).status_code == 200
        assert b.spent() == [spent] and (w.balance(b) or 0) == left
        if left:
            r = await b.get(URL + "2")
            assert r.json()["receipt"]["rail"] == "credits" and b.spent() == [spent]

    run(go())


def test_starter_bundles_follow_the_larger_ones_and_never_replace_the_page_price(tmp_path):
    async def go():
        w = _world(tmp_path, **STARTERS)
        every = [1_000_000, 500_000, 100_000, 20_000, 2_000]
        first = await Buyer(w, ip="203.0.113.1").ask({"url": URL})
        assert _amounts(first) == every
        assert len(first.headers["payment-required"]) < 8_000  # some clients stop at 8 KB
        for limit, offered in (("0.60", every[1:]), ("0.10", every[2:]), ("0.05", every[3:]),
                               ("0.01", [2_000])):  # fmt: skip
            b = Buyer(w, ip=f"203.0.113.{int(limit[2:]) + 10}")
            b.headers["x-inferrail-max-usd"] = limit
            assert _amounts(await b.ask({"url": URL})) == offered
        assert _amounts(await Buyer(w, ip="203.0.113.3").ask({}))[0] == 2_000  # price check

    run(go())


def test_a_wallet_short_of_a_bundle_is_offered_the_largest_it_can_pay(tmp_path):
    async def go():
        w = _world(tmp_path, **STARTERS)
        b = Buyer(w, usd=0.05)
        refused = await b.get()
        assert refused.status_code == 402 and b.spent() == []
        assert _amounts(refused) == [20_000, 2_000, 1_000_000, 500_000, 100_000]
        assert (await b.get()).status_code == 200 and b.spent() == [20_000]

    run(go())


@pytest.mark.parametrize("bad", ["0.50", "0.02,0.10", "0.10,0.10", "0.005", "0", "-1", "x",
                                 "0.10,0.09,0.08"])  # fmt: skip
def test_starter_bundles_must_be_smaller_whole_cents_largest_first(tmp_path, bad):
    with pytest.raises((ValueError, ArithmeticError)):
        _world(tmp_path, BG_X402_STARTER_BUNDLES_USD=bad)


ORDER = ("0.01", "0.10", "1.00", "0.50")
PENNY = {"BG_X402_STARTER_BUNDLES_USD": "0.10,0.01", "order": ORDER}


def test_the_operator_can_offer_the_bundles_in_another_order(tmp_path):
    async def go():
        w = _world(tmp_path, **PENNY)
        usual = [10_000, 100_000, 1_000_000, 500_000, 2_000]
        largest = [1_000_000, 500_000, 100_000, 10_000, 2_000]

        def buyer(n, **headers):
            b = Buyer(w, ip=f"203.0.113.{n}")
            b.headers |= {k.replace("_", "-"): v for k, v in headers.items()}
            return b

        first = await buyer(1).ask({"url": URL})
        assert _amounts(first) == usual and len(first.headers["payment-required"]) < 8_000
        assert [t["price_usd"] for t in first.json()["offers"]["bundles"]] == list(ORDER)
        # nothing above a stated limit, in the same order
        for n, (limit, offered) in enumerate((("0.60", [10_000, 100_000, 500_000, 2_000]),
                                              ("0.05", [10_000, 2_000]),
                                              ("0.005", [2_000]))):  # fmt: skip
            r = await buyer(10 + n, x_inferrail_max_usd=limit).ask({"url": URL})
            assert _amounts(r) == offered
        # a client that asks to prepay still gets the largest its limit allows, every time
        big = buyer(20, x_inferrail_offers="bundle")
        for _ in range(2):
            r = await big.ask({"url": URL})
            assert _amounts(r) == largest
            assert [t["price_usd"] for t in r.json()["offers"]["bundles"]][0] == "1.00"
        big.headers["x-inferrail-max-usd"] = "0.60"
        assert _amounts(await big.ask({"url": URL})) == [500_000, 100_000, 10_000, 2_000]
        # a price check, a client that asked for the page price: as before
        assert _amounts(await buyer(30).ask({})) == [2_000, *largest[:-1]]
        assert _amounts(await buyer(31, x_inferrail_offers="page").ask({"url": URL})) == [2_000]

    run(go())


def test_a_small_bundle_first_is_used_up_then_bought_again(tmp_path):
    async def go():
        w = _world(tmp_path, **PENNY)
        b = Buyer(w)
        for i in range(11):
            assert (await b.get(f"{URL}{i}")).status_code == 200
        assert b.spent() == [10_000] * 3 and w.balance(b) == 8  # 5 + 5 + 1 pages
        assert w.ledger.pending() == []

    run(go())


def test_pages_read_at_the_same_time_share_small_bundles_and_never_pay_twice(tmp_path):
    async def go():
        w = _world(tmp_path, **PENNY)
        b = Buyer(w)
        first = await b.ask({"url": URL})
        bodies = [{"url": f"{URL}{i}"} for i in range(10)]
        signed = [b.sign(first) for _ in bodies]
        got = await asyncio.gather(*(b.ask(x, h) for x, h in zip(bodies, signed, strict=True)))
        assert [r.status_code for r in got] == [200] * 10
        assert b.spent() == [10_000] * 2 and w.balance(b) == 0  # ten pages, two bundles
        # none of those signatures can pay again
        await asyncio.gather(*(b.ask({"url": f"{URL}x{i}"}, h) for i, h in enumerate(signed)))
        assert b.spent() == [10_000] * 2 and w.ledger.pending() == []

    run(go())


def test_another_order_keeps_a_short_wallet_and_an_unwilling_client_safe(tmp_path):
    async def go():
        w = _world(tmp_path, **PENNY)
        poor = Buyer(w, usd=0.005, ip="203.0.113.1")
        assert (await poor.get()).status_code == 402 and poor.spent() == []
        assert (await poor.get()).status_code == 200 and poor.spent() == [2_000]
        no = Buyer(w, ip="203.0.113.2")
        await no.ask({"url": URL})  # a bundle led and wasn't taken: the page price leads next
        assert _amounts(await no.ask({"url": URL}))[0] == 2_000
        # asked for a bundle, too short for $1: refused, uncharged, then the largest it can pay
        asks = Buyer(w, usd=0.2, ip="203.0.113.3")
        asks.headers["x-inferrail-offers"] = "bundle"
        r = await asks.get()
        assert r.status_code == 402 and asks.spent() == [] and _amounts(r)[0] == 100_000

    run(go())


@pytest.mark.parametrize("bad", [
    ("0.01",), ("0.01", "0.10", "1.00", "0.40"), ("0.01", "0.01", "1.00", "0.50"),
    (*ORDER, "0.01"), ("x",) * 4, ("sNaN",) * 4,
])  # fmt: skip
def test_an_order_that_misses_a_bundle_is_ignored(tmp_path, bad):
    async def go():
        w = _world(tmp_path, **{**PENNY, "order": bad})
        offered = _amounts(await Buyer(w).ask({"url": URL}))
        assert offered == [1_000_000, 500_000, 100_000, 10_000, 2_000]

    run(go())


@pytest.mark.parametrize(("mode", "shown"), [("first", list(ORDER)),
                                             ("listed", ["1.00", "0.50", "0.10", "0.01"])])
def test_the_statistics_show_the_order_in_use(tmp_path, mode, shown):
    async def go():
        w = _world(tmp_path, mode, **PENNY)
        assert (await w.stats())["bundle_offers"]["order"] == shown
        offered = _amounts(await Buyer(w).ask({"url": URL}))
        bundles = [n for n in offered if n != 2_000]
        assert bundles == [int(float(p) * 1e6) for p in shown]

    run(go())


def test_the_order_is_read_from_its_setting():
    read = svc.bundle_offers.order_from_env
    assert read("0.01, 0.10,1.00,0.50") == ORDER and read(None) == read("") == ()


def test_a_payment_with_bundles_off_keeps_no_offer_detail(tmp_path):
    async def go():
        w = _world(tmp_path, "off")
        assert (await Buyer(w).get()).status_code == 200
        kept = w.app.state.commerce_events
        rows = kept.rows("SELECT * FROM events WHERE type='payment_attempt'")
        assert [e["detail"] for e in rows] == [None]

    run(go())


def test_a_price_check_shows_the_page_price_and_uses_up_nothing(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w)
        for body in ({}, {"url": "https://example.com/"}, {"url": "https://example.com/"}):
            assert _amounts(await b.ask(body)) == [2000, 1_000_000, 500_000]
        await b.get()
        assert b.spent() == [1_000_000]

    run(go())


def test_a_page_that_cant_be_delivered_charges_nothing(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w)
        r = await b.get("https://site.test/missing")
        assert r.status_code >= 400 and r.json()["charged"] is False
        assert b.spent() == [] and w.balance(b) is None and w.ledger.pending() == []

    run(go())


def test_a_failed_settlement_adds_nothing_and_claims_nothing(tmp_path):
    async def go():
        w = _world(tmp_path, chain=Chain(settle_outcomes=[settle_failure()]))
        b = Buyer(w)
        r = await b.get()
        assert r.status_code == 503 and r.json()["charged"] == "unknown"
        assert "content_markdown" not in r.text and not w.balance(b)
        assert (await b.get()).status_code == 200
        assert b.spent() == [2000]

    run(go())


def test_an_unknown_settlement_is_reconciled_once_and_never_bought_twice(tmp_path):
    async def go():
        w = _world(tmp_path, chain=Chain(settle_outcomes=[TimeoutError("no answer")]))
        b = Buyer(w)
        r = await b.get()  # never "not charged", and not a 402 that invites another payment
        assert r.status_code == 503 and r.json()["charged"] == "unknown"
        assert len(w.ledger.pending()) == 1 and w.balance(b) == 0
        b.headers["user-agent"] = "other"  # the bundles lead again: a second one is refused
        r = await b.get()
        assert r.status_code == 402 and r.json()["bundle"]["reason"] == "purchase_pending"
        assert b.spent() == []
        w.ledger.reconcile_pending(lambda who, nonce: True)  # the chain says it settled
        w.ledger.reconcile_pending(lambda who, nonce: True)
        assert w.balance(b) == 1200
        assert (await b.get(f"{URL}9")).json()["receipt"]["rail"] == "credits"

    run(go())


def test_a_smart_wallet_is_not_sold_credits_it_couldnt_reach(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w)
        header = b.sign(await b.ask({"url": URL}))
        payload = decode_payment_signature_header(header)
        payload.payload["signature"] = "0x" + "ab" * 200  # not a plain signature by `from`
        r = await b.ask({"url": URL}, encode_payment_signature_header(payload))
        assert r.status_code == 402 and _amounts(r) == [2000]
        assert r.json()["bundle"]["reason"] == "wallet_cannot_sign_in"
        assert w.chain.calls == []

    run(go())


@pytest.mark.parametrize("field", ["value", "to", "from"])
def test_a_tampered_payment_never_reaches_credits(tmp_path, field):
    async def go():
        w = _world(tmp_path)
        rich, thief = Buyer(w), Buyer(w, ip="198.51.100.7")
        await rich.get(f"{URL}1")
        payload = decode_payment_signature_header(thief.sign(await thief.ask({"url": URL})))
        payload.payload["authorization"][field] = {
            "value": "1", "to": READ, "from": rich.account.address}[field]  # fmt: skip
        r = await thief.ask({"url": f"{URL}2"}, encode_payment_signature_header(payload))
        assert r.status_code == 402 and w.balance(rich) == 1198
        assert len(w.chain.transfers) == 1

    run(go())


# -- limits, configuration, reporting ------------------------------------------------------------


def test_reached_sales_limits_fall_back_to_the_page_price(tmp_path):
    async def go():
        w = _world(tmp_path, BG_MAX_DAILY_SALES_USD="0")
        b = Buyer(w)
        assert _amounts(await b.ask({"url": URL})) == [2000]
        assert (await b.get()).status_code == 200 and b.spent() == [2000]

    run(go())


def test_our_own_clients_get_the_page_offer(tmp_path):
    async def go():
        w = _world(tmp_path)
        for source in ("ai-sdk", "mcp-local"):
            r = await w.http.post(PAGE, json={"url": URL}, headers={"x-inferrail-source": source})
            assert _amounts(r) == [2000]

    run(go())


@pytest.mark.parametrize(("kw", "why"), [
    ({"siwx": "off"}, "sign-in credits are off"),
    ({"BG_X402_BUNDLE_KEYLESS": "0"}, "sells no keyless bundle"),
])  # fmt: skip
def test_a_half_configured_host_keeps_todays_route(tmp_path, kw, why):
    async def go():
        w = _world(tmp_path, **kw)
        assert _amounts(await w.http.post(PAGE, json={"url": URL})) == [2000]
        state = (await w.stats())["bundle_offers"]
        assert state["active"] is False and why in state["reason"]

    run(go())


def test_an_unreadable_payment_is_refused_as_before(tmp_path):
    async def go():
        w = _world(tmp_path)
        for header in ("not-base64!", "e30=", "eyJ4NDAyVmVyc2lvbiI6Mn0="):
            r = await w.http.post(PAGE, json={"url": URL}, headers={"payment-signature": header})
            assert r.status_code == 402 and _amounts(r) == [2000]
        assert w.chain.calls == []

    run(go())


def test_settings(tmp_path):
    env = {"READ_PAY_TO": READ, "READ_RESOURCE_URL": "http://testserver/read/v1/page"}
    assert svc.Settings.from_env(env).bundle_offers == "off"
    assert svc.Settings.from_env({**env, "READ_BUNDLE_OFFERS": "First"}).bundle_offers == "first"
    assert svc.Settings.from_env({**env, "READ_BUNDLE_OFFERS": "yes"}).bundle_offers == "off"
    bg, _ = _modules()
    base = {"BG_DATA_DIR": str(tmp_path), "BG_X402_PAY_TO": SALES}
    for bad in ({"BG_X402_SMALL_BUNDLE_PRICE_USD": "0.50"},
                {"BG_X402_SMALL_BUNDLE_PRICE_USD": "1.00", "BG_X402_BUNDLE_PRICE_USD": "1.00",
                 "BG_X402_BUNDLE_CREDITS": "1000"}):  # fmt: skip
        with pytest.raises(ValueError, match="larger"):
            bg.Settings.from_env({**base, **bad})


def test_a_bundle_is_counted_once_as_a_bundle_and_not_as_a_page_sale(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w)
        await b.get(f"{URL}1")
        await b.get(f"{URL}2")
        stats = await w.stats()
        assert stats["settled_reads"] == 0 and stats["revenue_usd"] == "0"
        events = stats["events"]
        assert events["bundle:selected:1.00"] == events["bundle:settled:1.00"] == 1
        assert events["prepaid:signed_payment_credit_read"] == 1
        assert Counter(k for k in events if k.startswith("payment_attempt")) == Counter()
        grants = w.ledger._read("SELECT source, runs, amount_usd_cents FROM credit_grants")
        assert sorted(grants) == [("x402", 1000, 100), ("x402_bonus", 200, 0)]

    run(go())


def test_a_bundle_settlement_never_relists_the_page_at_its_price(tmp_path):
    async def go():
        w = _world(tmp_path)
        seen = []
        w.chain.on_settle = lambda p: seen.append(
            (int(p.accepted.amount), "bazaar" in (p.extensions or {})))  # fmt: skip
        await Buyer(w).get()
        await Buyer(w, cap="$0.01", ip="198.51.100.8").get()
        assert seen == [(1_000_000, False), (2000, True)]

    run(go())


def test_preflight_checks_the_offers_this_deploy_would_serve(tmp_path, monkeypatch, capsys, caplog):
    pytest.importorskip("cdp")
    monkeypatch.syspath_prepend(str(ROOT / "hosted" / "budget_gateway"))
    preflight = _load("preflight_bundle_offers", ROOT / "hosted/budget_gateway/preflight.py")
    bg, cohost = _modules()
    settings = bg.Settings.from_env({
        "BG_DATA_DIR": str(tmp_path / "bg"), "BG_X402_PAY_TO": SALES,
        "BG_X402_BUNDLE_PRICE_USD": "1.00", "BG_X402_BUNDLE_CREDITS": "1000",
        "BG_X402_BUNDLE_BONUS_CREDITS": "200", "BG_X402_BUNDLE_KEYLESS": "1",
        "BG_X402_SMALL_BUNDLE_PRICE_USD": "0.50", "BG_MOUNT_PREFIX": "/hosted",
        "BG_PUBLIC_BASE_URL": "https://h.test/hosted"})  # fmt: skip
    env = {"READ_PAY_TO": READ, "READ_CREDITS": "1", "READ_SIWX_CREDITS": "on",
           "READ_BUNDLE_OFFERS": "first"}  # fmt: skip
    # Building Web Read on its own (no Hosted credits) doesn't log either feature as off: the
    # live service is the combined app, checked below.
    with caplog.at_level(logging.WARNING):
        with tempfile.TemporaryDirectory() as tmp:
            cohost.web_read_from_env(settings, {**preflight._standalone(env), "READ_DATA_DIR": tmp})
    assert not [r for r in caplog.records if "are off on" in r.getMessage()]
    assert preflight.check_read_bundle_offers(cohost, settings, env) == []
    assert "first; every offer passes" in capsys.readouterr().out
    for mode in ("first", "redeem"):
        broken = {**env, "READ_SIWX_CREDITS": "off", "READ_BUNDLE_OFFERS": mode}
        (problem,) = preflight.check_read_bundle_offers(cohost, settings, broken)
        assert "is not running" in problem
    # Another order: said in words, and one that misses a bundle stops the deploy.
    ordered = {**env, "READ_BUNDLE_ORDER": "0.50,1.00"}
    assert preflight.check_read_bundle_offers(cohost, settings, ordered) == []
    assert "is offered $0.5, $1, $0.002" in capsys.readouterr().out
    listed = {**ordered, "READ_BUNDLE_OFFERS": "listed"}  # the order is for `first` only
    assert preflight.check_read_bundle_offers(cohost, settings, listed) == []
    assert "is offered $0.002, $1, $0.5" in capsys.readouterr().out
    (problem,) = preflight.check_read_bundle_offers(
        cohost, settings, {**env, "READ_BUNDLE_ORDER": "0.50"}
    )
    assert "READ_BUNDLE_ORDER must name each bundle" in problem
    # A price check that gets the page price alone is what was asked for, not a missing bundle.
    for extra in ({}, {"READ_BUNDLE_ORDER": "0.50,1.00"}):
        alone = {**env, "READ_BUNDLE_PROBE": "page", **extra}
        assert preflight.check_read_bundle_offers(cohost, settings, alone) == []
    (problem,) = preflight.check_read_bundle_offers(
        cohost, settings, {**env, "READ_BUNDLE_PROBE": "pages"}
    )
    assert "READ_BUNDLE_PROBE must be listed or page" in problem
    paused = dataclasses.replace(settings, creation_enabled=False)
    assert preflight.check_read_bundle_offers(cohost, paused, env) == []
    assert "sales are paused" in capsys.readouterr().out
    assert preflight.check_read_bundle_offers(cohost, settings, {"READ_PAY_TO": READ}) == []


@pytest.mark.parametrize(
    ("mode", "tier", "reason", "expected", "lookups"),
    [
        ("first", 0, "x402:insufficient_funds", "smaller", 1),
        ("first", 0, "x402:invalid_signature", "page", 0),  # not about funds
        ("first", 0, "settlement_failed", "page", 0),
        ("first", 1, "x402:insufficient_funds", "page", 0),  # nothing smaller to offer
        ("listed", 0, "x402:insufficient_funds", "page", 0),
    ],
)
def test_a_balance_is_read_only_after_a_refusal_for_funds(
    tmp_path, mode, tier, reason, expected, lookups
):
    w = _world(tmp_path)
    looked_up = []
    sales = dataclasses.replace(
        w.credits.sales, balance=lambda a: looked_up.append(a) or 600_000
    )
    offers = svc.bundle_offers.BundleOffers(mode, sales, lambda *_: None)
    menu = run(offers.after_refusal(offers.tiers[tier], "0x" + "1" * 40, reason))
    assert menu == expected
    assert len(looked_up) == lookups


def test_going_back_keeps_every_credit_usable(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w)
        await b.get(f"{URL}0")
        spent = {}
        for i, mode in enumerate(("redeem", "off"), 1):  # the same data, restarted in that mode
            w.hosted.state.release_instance_lock()
            w = _world(tmp_path, mode, chain=w.chain, small=None)
            b.world = w
            before = len(b.spent())
            assert _amounts(await b.ask({"url": URL})) == [2000]  # today's 402
            assert (await b.get(f"{URL}{i}")).status_code == 200
            spent[mode] = b.spent()[before:]
        assert spent["redeem"] == []  # signed $0.002 as usual, served from its credits
        assert spent["off"] == [2000]  # why `redeem` exists
        assert w.balance(b) == 1200 - 4  # and no credit was lost on the way
        new = Buyer(_world(tmp_path / "new", "redeem"))
        await new.get()
        assert new.spent() == [2000]

    run(go())


def test_credits_that_could_not_be_added_after_settling_arrive_later_once(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w)
        real = w.ledger.settle_pending

        def broken(*_a, **_k):
            raise sqlite3.OperationalError("disk I/O error")

        w.ledger.settle_pending = broken
        await b.get()
        assert b.spent() == [1_000_000] and w.balance(b) == 0
        assert len(w.ledger.pending()) == 1  # paid, not credited yet, and recorded as such
        w.ledger.settle_pending = real
        b.headers["user-agent"] = "other"
        await b.get(f"{URL}2")
        assert b.spent() == [1_000_000]  # it can't be sold a second bundle meanwhile
        w.ledger.reconcile_pending(lambda who, nonce: True)
        w.ledger.reconcile_pending(lambda who, nonce: True)
        assert w.balance(b) == 1200
        assert (await b.get(f"{URL}3")).json()["receipt"]["rail"] == "credits"
        assert b.spent() == [1_000_000]

    run(go())


# -- one signed payment, one use -----------------------------------------------------------------


def _forget_results(tmp_path, w):
    """Everything kept for a retry has expired."""
    db = sqlite3.connect(tmp_path / "read" / "credit_results.sqlite3", isolation_level=None)
    db.execute("DELETE FROM results")
    w.ledger._db.execute("UPDATE credit_spends SET ref = ref || '@old'")


def test_a_settled_payment_seen_on_the_chain_cannot_spend_the_buyers_credits(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w)
        await b.get()  # its $1 signature is now public
        thief = Buyer(w, ip="203.0.113.66")
        r = await thief.ask({"url": f"{URL}/other"}, b.header)
        assert r.status_code == 409 and w.balance(b) == 1198
        page = Buyer(w, cap="$0.01", ip="203.0.113.7")
        await page.get()  # the same for a $0.002 payment, settled before its wallet had credits
        ws, _ = w.ledger.wallet_workspace_for_purchase(page.account.address)
        w.ledger.grant("x402", "seed", ws, 100, 100)
        r = await thief.ask({"url": f"{URL}/other"}, page.header)
        assert r.status_code == 409 and w.balance(page) == 100
        assert b.spent() == [1_000_000] and page.spent() == [2000]

    run(go())


def test_a_payment_used_for_credits_is_refused_on_the_bundles_own_route(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w)
        await b.get()
        b.headers["x-inferrail-offers"] = "bundle"
        r = await b.get(f"{URL}2")
        assert b.signed[-1] == 1_000_000
        assert "not submitted" in r.json()["receipt"]["signed_payment"]
        payload = decode_payment_signature_header(b.header)
        payload.extensions = None  # else x402 itself refuses another route's extensions
        r = await w.http.post(
            "/hosted/v1/credits/x402/bundle", json={},
            headers={"payment-signature": encode_payment_signature_header(payload)})  # fmt: skip
        assert r.status_code == 409 and "payment_already_used" in r.text, r.text
        assert b.spent() == [1_000_000] and w.ledger.pending() == []

    run(go())


def test_a_claim_lasts_as_long_as_the_signature(tmp_path):
    w = _world(tmp_path)
    week = int(time.time()) + 7 * 86_400
    assert w.ledger.claim_payment("a:1", "credits:x", week)
    assert w.ledger.use_nonce("later", now=time.time() + 6 * 86_400)  # purges old ones
    assert not w.ledger.claim_payment("a:1", "settle", week)
    assert w.ledger.claim_payment("a:1", "credits:x", week)
    assert not w.ledger.claim_payment("a:1", "credits:y", week)
    assert w.ledger.claim_payment("a:1", "settle", week, hand_over=True)
    assert not w.ledger.claim_payment("a:1", "credits:x", week)  # settling ends the other use
    assert w.ledger.claim_payment("b:1", "settle", 2**256)
    assert w.ledger.claim_payment("b:1", "settle", 2**256)


def test_a_page_already_paid_for_is_returned_not_sold_again_as_a_bundle(tmp_path):
    async def go():
        w = _world(tmp_path, "off")
        b = Buyer(w)
        await b.get(request_id="r1")  # paid $0.002; say the answer was lost
        w.hosted.state.release_instance_lock()
        w = b.world = _world(tmp_path, "first", chain=w.chain)
        r = await b.get(request_id="r1")
        assert b.signed[-1] == 1_000_000 and r.json()["receipt"]["recovered"] is True
        assert b.spent() == [2000]

    run(go())


def test_credits_taken_by_another_request_fall_back_to_what_was_signed(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w)
        ws, _ = w.ledger.wallet_workspace_for_purchase(b.account.address)
        w.ledger.grant("x402", "seed", ws, 2, 1)
        real, b.headers["x-inferrail-offers"] = w.credits.hold, "bundle"

        def raced(workspace, ref, units, fresh_after_s=None):  # the balance is gone by now
            w.credits.hold = real
            assert real(workspace, "other", 2)[0] == "held"
            return real(workspace, ref, units, fresh_after_s)

        w.credits.hold = raced
        r = await b.get()
        assert r.status_code == 200 and b.spent() == [1_000_000]
        assert r.json()["receipt"]["credits_remaining"] == 1198 == w.balance(b)

    run(go())


def test_credits_work_in_redeem_with_every_sale_switched_off(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w)
        await b.get()
        w.hosted.state.release_instance_lock()
        w = b.world = _world(tmp_path, "redeem", chain=w.chain, small=None,
                             BG_X402_BUNDLE_KEYLESS="0")  # fmt: skip
        assert (await w.stats())["bundle_offers"]["active"] is True
        assert (await b.get(f"{URL}2")).json()["receipt"]["rail"] == "credits"
        assert b.spent() == [1_000_000]

    run(go())


def test_balance_lookups_recover_after_timing_out(tmp_path):
    async def go():
        w = _world(tmp_path)
        sales = dataclasses.replace(w.credits.sales, balance=lambda _a: time.sleep(1.0) or 7)
        offers = svc.bundle_offers.BundleOffers("first", sales, lambda *_: None)
        assert await asyncio.gather(*(offers.balance(f"0x{i}") for i in range(6))) == [None] * 6
        await asyncio.sleep(0.4)
        assert offers._looking == 0
        offers.sales = dataclasses.replace(sales, balance=lambda _a: 7)
        assert await offers.balance("0x9") == 7

    run(go())


def test_forged_payments_teach_nothing_about_a_client(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w, cap="$0.01")
        for _ in range(3):
            payload = decode_payment_signature_header(b.sign(await b.ask({"url": URL})))
            payload.payload["authorization"]["from"] = Account.create().address
            w.chain.balance[payload.payload["authorization"]["from"].lower()] = 0
            await b.ask({"url": URL}, encode_payment_signature_header(payload))
        offers = w.app.state.bundle_offers
        seen = offers.clients.client(httpx.Headers(b.headers), "x")
        assert seen.wallets == () and w.chain.looked_up == []

    run(go())


def test_a_browser_like_client_gets_the_reason_as_json(tmp_path):
    async def go():
        b = Buyer(_world(tmp_path), usd=0.01)
        header = b.sign(await b.ask({"url": URL}))
        r = await b.ask({"url": URL}, header, {"accept": "text/html,*/*",
                                               "user-agent": "Mozilla/5.0"})  # fmt: skip
        assert r.status_code == 402 and r.json()["bundle"]["status"] == "not_bought"

    run(go())


def test_no_bundles_are_offered_when_their_credits_could_not_be_used(tmp_path, monkeypatch):
    async def go():
        rail = svc._sibling("credits_rail")
        monkeypatch.setattr(rail, "ResultStore", lambda *_: 1 / 0)
        w = _world(tmp_path)
        b = Buyer(w)
        assert _amounts(await b.ask({"url": URL})) == [2000]
        assert (await b.get()).status_code == 200 and b.spent() == [2000]
        assert (await w.stats())["bundle_offers"]["active"] is False

    run(go())


def test_our_skill_can_ask_for_a_bundle_its_user_approved(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w)
        b.headers["x-inferrail-source"] = "skill"
        assert _amounts(await b.ask({"url": URL})) == [2000]
        b.headers["x-inferrail-offers"] = "bundle"
        for _ in range(3):
            assert _amounts(await b.ask({"url": URL}))[0] == 1_000_000

    run(go())


@pytest.mark.parametrize(("limit", "offered"), [
    ("1", [1_000_000, 500_000, 2000]), ("$1.00", [1_000_000, 500_000, 2000]),
    ("0.999999", [500_000, 2000]), ("0.60", [500_000, 2000]), ("0.50", [500_000, 2000]),
    ("0.499999", [2000]), ("0.01", [2000]), ("0", [2000]),
    ("-1", [2000]), ("NaN", [2000]), ("Infinity", [2000]), ("1e99", [2000]), ("lots", [2000]),
    ("", [2000]),
])  # fmt: skip
@pytest.mark.parametrize("asks", [True, False])
def test_nothing_above_the_clients_stated_limit_is_offered(tmp_path, limit, offered, asks):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w)
        b.headers["x-inferrail-max-usd"] = limit
        if asks:
            b.headers["x-inferrail-offers"] = "bundle"
        r = await b.ask({"url": URL})
        assert _amounts(r) == offered
        said = r.json().get("offers", {"bundles": []})
        named = [int(float(x["price_usd"]) * 1e6) for x in said["bundles"]]
        assert named == offered[:-1]  # the words name the same bundles

    run(go())


def test_a_rich_wallet_with_a_small_limit_buys_the_smaller_bundle_then_uses_it(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w, usd=5, cap="$0.60")
        b.headers.update({"x-inferrail-max-usd": "0.60", "x-inferrail-offers": "bundle"})
        assert (await b.get()).json()["receipt"]["rail"] == "prepaid_bundle"
        assert (await b.get(f"{URL}2")).json()["receipt"]["rail"] == "credits"
        assert b.spent() == [500_000]

    run(go())


@pytest.mark.parametrize(("usd", "limit", "offered"), [
    (5, "0.60", [500_000, 2000]), (0.6, "0.60", [500_000, 2000]),
    (0.6, "5", [500_000, 2000, 1_000_000]),
    (0.1, "0.60", [2000]), (5, "0.10", [2000]),
])  # fmt: skip
def test_the_limit_and_the_balance_both_bound_a_signed_in_wallet(tmp_path, usd, limit, offered):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w, usd=usd)
        said = {"x-inferrail-max-usd": limit, "x-inferrail-offers": "bundle"}
        r = await _signed_in(w, b.account, extra=said)
        assert _amounts(r) == offered

    run(go())


def test_a_limit_changes_nothing_where_bundles_are_off(tmp_path):
    async def go():
        for n, mode in enumerate(("off", "redeem")):
            w = _world(tmp_path / str(n), mode=mode)
            b = Buyer(w)
            b.headers.update({"x-inferrail-max-usd": "0.60", "x-inferrail-offers": "bundle"})
            assert _amounts(await b.ask({"url": URL})) == [2000]
            assert (await b.get()).status_code == 200 and b.spent() == [2000]

    run(go())


def test_a_limit_below_every_bundle_is_the_counted_reason(tmp_path):
    async def go():
        w = _world(tmp_path)
        b = Buyer(w, cap="$0.01")
        b.headers["x-inferrail-max-usd"] = "0.01"
        await b.get()
        events = str(await w.stats())
        assert "client_limit_below_smallest_bundle" in events

    run(go())
