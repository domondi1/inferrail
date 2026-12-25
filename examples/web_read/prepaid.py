"""Prefer prepaid Web Read credits when your agent may and will use them; otherwise pay per page.

    python examples/web_read/prepaid.py choose --prepaid-allowance-usd 1 --client-max-usd 5 \
        --base-usdc 12 --can-store-key
    INFERRAIL_API_KEY=irw_... EVM_PRIVATE_KEY=0x... \
        python examples/web_read/prepaid.py buy bundle --max-usd 1.00

Two ways to pay for the same page, at the same $0.002:
- per page: one x402 or MPP payment per delivered page (`/read/v1/page`), no account, no key;
- prepaid credits: one USDC payment on Base for 1,000 credits ($1, 500 pages: the pack), or
  the bundle with its bonus credits (2,000 credits, 1,000 pages, while its live offer says so;
  `live_offers()` reads the current terms) on a free workspace key, then
  one plain request per page (`/read/credits/v1/page`), with no 402 round trip, signature or
  settlement per page.

`choose()` is the order this skill follows. It never buys because a wallet could afford it:
- credits you already hold are used first;
- a prepaid purchase needs authority to prepay, a client that pays the amount without its limit
  being raised, USDC on Base and somewhere to keep the key (credits live on the key). Authority is
  an explicit prepaid allowance from your user or policy (they have already weighed future use),
  or a standing budget for web reading when you expect more reads with the key. There is no page
  minimum: expected future use is weighed, not counted;
- the $1 bundle is preferred, the $1 pack (same credits, always with a key) is next, then the $0.50
  bundle (250 pages) when $1 doesn't fit, and paying per page is always the fallback. The $0.50
  bundle is sold in the page route's own 402, to the paying wallet: `choose()` says how to ask.
  Nothing here makes a page that can be bought per page unbuyable;
- a purchase whose settlement isn't known yet is reconciled before any other prepaid purchase.

`buy()` makes one prepaid purchase with a workspace key you already hold. It checks the key
first, refuses an offer for another amount or address before signing, and never signs above
--max-usd. A lost answer is settled from the key's ledger, never by paying again.

Requires: pip install "x402[evm,httpx]" eth-account httpx
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx

HOSTED = "https://inferrail-cost-gateway.onrender.com/hosted"
BASE_MAINNET = "eip155:8453"
PAY_TO = "0xe6177736853CED6E958ae4F6d1B885098D46a7fb"  # bundle and pack, USDC on Base
PAGE_USD = Decimal("0.002")
SMALL_USD = Decimal("0.50")  # 500 credits, no bonus
CREDITS_PER_PAGE = 2


@dataclass(frozen=True)
class Offer:
    name: str
    path: str
    usd: Decimal
    credits: int

    @property
    def atomic(self) -> int:  # USDC has 6 decimals
        return int(self.usd * 1_000_000)


# Paid credits only: the bundle's bonus credits are whatever its live offer says (live_offers()).
BUNDLE = Offer("bundle", "/v1/credits/x402/bundle", Decimal("1.00"), 1000)
PACK = Offer("pack", "/v1/credits/x402", Decimal("1.00"), 1000)
OFFERS = (BUNDLE, PACK)  # preference order


async def live_offers(
    base: str = HOSTED, transport: httpx.AsyncBaseTransport | None = None
) -> tuple[Offer, ...]:
    """The offers on sale now, with the credits each grants (bonus included), from GET
    /hosted/pricing. An offer that isn't USDC on Base to PAY_TO, or that would sell a credit
    above $0.001, is left out; a failed lookup returns no offers (pay per page)."""
    try:
        async with httpx.AsyncClient(transport=transport, timeout=30) as http:
            rails = (await http.get(f"{base}/pricing")).json().get("credits", {})
    except (httpx.HTTPError, ValueError):
        return ()
    out = []
    for offer, rail, field in ((BUNDLE, "x402_bundle", "credits"), (PACK, "x402", "governed_runs")):
        r = rails.get(rail) or {}
        try:
            usd, credits = Decimal(str(r["price_usd"])), int(r[field])
        except (KeyError, ValueError, ArithmeticError):
            continue
        if (
            r.get("url") != f"{base}{offer.path}"
            or str(r.get("pay_to", "")).lower() != PAY_TO.lower()
            or r.get("network") != BASE_MAINNET
            or credits * Decimal("0.001") < usd
        ):
            continue
        out.append(Offer(offer.name, offer.path, usd, credits))
    return tuple(out)


@dataclass(frozen=True)
class Situation:
    """What your agent knows before it pays. Unknown means zero or False. A wallet balance is
    never authority: it only bounds what can be paid."""

    credits_remaining: int = 0  # on a workspace key you already hold
    purchase_pending: bool = False  # a prepaid purchase whose settlement isn't known yet
    prepaid_allowance_usd: Decimal = Decimal(0)  # your user or policy lets you buy credits
    standing_budget_usd: Decimal = Decimal(0)  # ongoing web-reading budget, not one task's calls
    more_reads_expected: bool = False  # more pages later: this work, or later runs on the key
    client_max_usd: Decimal = Decimal(0)  # largest single payment your client makes as set
    base_usdc: Decimal = Decimal(0)  # USDC on Base; prepaid credits aren't sold over MPP
    can_store_key: bool = False  # you can keep the key where your user can find it
    can_pay_per_page: bool = True  # an x402 or MPP client with $0.002 to spend


@dataclass(frozen=True)
class Choice:
    # use_credits | reconcile | buy_bundle | buy_pack | buy_small_bundle | pay_per_page | stop
    action: str
    reason: str


def choose(s: Situation, offers: tuple[Offer, ...] = OFFERS) -> Choice:
    """The one purchasing order: use credits, settle what's pending, buy the largest prepaid
    option that is authorized and will be used, otherwise pay per page."""
    if s.credits_remaining >= CREDITS_PER_PAGE:
        return Choice("use_credits", "credits already bought come first; buy nothing")
    if s.purchase_pending:
        return Choice(
            "reconcile",
            "a prepaid purchase may still settle: read the key's ledger before buying again; "
            "pay per page meanwhile if the task can't wait",
        )
    # An explicit prepaid allowance already carries your user's judgement about future use; a
    # standing budget counts when you expect to keep reading with the key.
    authority = s.prepaid_allowance_usd
    if s.more_reads_expected:
        authority = max(authority, s.standing_budget_usd)
    if s.can_store_key:
        limit = min(authority, s.client_max_usd, s.base_usdc)
        for offer in offers:
            if limit >= offer.usd:
                pages = offer.credits // CREDITS_PER_PAGE
                return Choice(f"buy_{offer.name}", f"${offer.usd} for {offer.credits:,} credits "
                              f"({pages:,} pages) is authorized and kept on your key")  # fmt: skip
        if offers and limit >= SMALL_USD:
            return Choice("buy_small_bundle", f"${SMALL_USD} for 500 credits (250 pages): read "
                          "this page on /read/v1/page with the headers 'x-inferrail-offers: "
                          "bundle' and 'x-inferrail-max-usd: 0.50', and sign the first "
                          "offer")  # fmt: skip
    if s.can_pay_per_page:
        return Choice("pay_per_page", f"${PAGE_USD} per delivered page, nothing prepaid")
    return Choice("stop", "no authorized way to pay: tell your user")


class NotBought(Exception):
    """Nothing was charged: the key, the offer, a sales cap or a refused settlement."""

    def __init__(self, status: int, body: Any) -> None:
        super().__init__(f"HTTP {status}: {body}")
        self.status, self.body = status, body


class Pending(Exception):
    """A signed purchase whose settlement isn't known yet. Don't pay again: read the ledger
    later (credits arrive within about a minute from on-chain reconciliation)."""


def _detail(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return response.text[:500]


async def _ledger_outcome(
    http: httpx.AsyncClient,
    base: str,
    auth: dict[str, str],
    before: set[str],
    status: int,
    body: Any,
) -> Any:
    """What happened to a purchase whose answer was lost or wasn't a 200, from the key's own
    ledger: a 402 after signing can be a settlement that failed at the facilitator and may
    still land on chain, so it isn't treated as "not charged" until the ledger says so."""
    rows = (await http.get(f"{base}/v1/workspace/ledger", headers=auth)).json()["purchases"]
    new = [p for p in rows if p["payment_ref"] not in before]
    if not new:  # nothing was recorded (refused before the facilitator): not charged
        raise NotBought(status, body)
    if new[0]["state"] == "settled":
        return {"status": "settled", "credits": new[0]["runs"],
                "payment_ref": new[0]["payment_ref"]}  # fmt: skip
    if new[0]["state"] == "failed":
        raise NotBought(0, {"error": "settlement_failed", "charged": False})
    raise Pending(new[0]["payment_ref"])


async def buy(
    offer: Offer,
    api_key: str,
    account: Any,
    *,
    max_usd: str,
    base: str = HOSTED,
    pay_to: str = PAY_TO,
    network: str = BASE_MAINNET,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """One prepaid purchase on a key you hold. `max_usd` is the spending your user authorized;
    it is never raised here."""
    from x402 import x402Client
    from x402.http.clients.httpx import PaymentError, x402AsyncTransport
    from x402.mechanisms.evm.exact import ExactEvmScheme
    from x402.schemas.hooks import AbortResult

    if Decimal(max_usd) < offer.usd:
        raise NotBought(0, {"error": "not_authorized", "charged": False,
                            "detail": f"the {offer.name} costs ${offer.usd}"})  # fmt: skip
    auth = {"Authorization": f"Bearer {api_key}"}
    async with httpx.AsyncClient(transport=transport, timeout=60) as plain:
        status = await plain.get(f"{base}/v1/workspace", headers=auth)
        if status.status_code != 200:  # check the key before anything is signed
            raise NotBought(status.status_code, _detail(status))
        ledger = (await plain.get(f"{base}/v1/workspace/ledger", headers=auth)).json()
        if ledger["pending_purchases"]:
            raise Pending(ledger["pending_purchases"][0]["ref"])
        before = {p["payment_ref"] for p in ledger["purchases"]}

        def exact_offer(ctx: Any) -> AbortResult | None:
            req = ctx.selected_requirements
            if int(req.amount) != offer.atomic or req.pay_to.lower() != pay_to.lower():
                return AbortResult(reason=f"offer is {req.amount} to {req.pay_to}, not "
                                   f"{offer.atomic} to {pay_to}")  # fmt: skip
            return None

        payer = x402Client()
        payer.register(network, ExactEvmScheme(signer=account))
        payer.set_spend_controls({"max_amount_per_payment": f"${max_usd}"})
        payer.on_before_payment_creation(exact_offer)
        async with httpx.AsyncClient(
            transport=x402AsyncTransport(payer, transport=transport), timeout=60
        ) as http:
            try:
                response = await http.post(f"{base}{offer.path}", json={}, headers=auth)
            except (httpx.TransportError, PaymentError) as error:
                lost = isinstance(error, httpx.TransportError) or isinstance(
                    error.__cause__, httpx.TransportError
                )
                if not lost:  # refused before signing: nothing was sent
                    raise NotBought(0, {"error": "refused_before_signing", "charged": False,
                                        "detail": str(error)}) from error  # fmt: skip
                # The answer was lost after signing: never pay again, read what happened.
                return dict(
                    await _ledger_outcome(
                        plain, base, auth, before, 0, {"error": "answer_lost", "charged": False}
                    )
                )
            if response.status_code == 200:
                return dict(response.json())
            if response.status_code == 409:  # the service holds an unsettled purchase on the key
                raise Pending(str(_detail(response)))
            return dict(
                await _ledger_outcome(
                    plain, base, auth, before, response.status_code, _detail(response)
                )
            )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("choose", help="print what to do (no network)")
    c.add_argument("--credits", type=int, default=0, help="credits on the key you hold")
    c.add_argument("--pending", action="store_true", help="a prepaid purchase is unsettled")
    c.add_argument("--prepaid-allowance-usd", default="0", help="explicit prepaid allowance")
    c.add_argument("--standing-budget-usd", default="0", help="ongoing web-reading budget")
    c.add_argument("--more-reads", action="store_true", help="you expect more reads on the key")
    c.add_argument("--client-max-usd", default="0", help="your client's per-payment limit")
    c.add_argument("--base-usdc", default="0", help="your wallet's USDC on Base")
    c.add_argument("--can-store-key", action="store_true")
    c.add_argument("--no-per-page", action="store_true", help="no x402/MPP client")
    c.add_argument("--live", action="store_true", help="use the live offers' terms (network)")
    c.add_argument("--base", default=HOSTED)
    b = sub.add_parser("buy", help="buy prepaid credits on INFERRAIL_API_KEY")
    b.add_argument("offer", choices=[o.name for o in OFFERS])
    b.add_argument("--max-usd", required=True, help="the spending your user authorized")
    b.add_argument("--base", default=HOSTED)
    args = ap.parse_args(argv)
    if args.cmd == "choose":
        choice = choose(Situation(
            credits_remaining=args.credits, purchase_pending=args.pending,
            prepaid_allowance_usd=Decimal(args.prepaid_allowance_usd),
            standing_budget_usd=Decimal(args.standing_budget_usd),
            more_reads_expected=args.more_reads,
            client_max_usd=Decimal(args.client_max_usd), base_usdc=Decimal(args.base_usdc),
            can_store_key=args.can_store_key, can_pay_per_page=not args.no_per_page),
            asyncio.run(live_offers(args.base)) if args.live else OFFERS)  # fmt: skip
        print(json.dumps({"action": choice.action, "reason": choice.reason}))
        return 0
    key, wallet = os.environ.get("INFERRAIL_API_KEY"), os.environ.get("EVM_PRIVATE_KEY")
    if not key or not wallet:
        print("set INFERRAIL_API_KEY (irw_...) and EVM_PRIVATE_KEY", file=sys.stderr)
        return 2
    from eth_account import Account

    offer = BUNDLE if args.offer == "bundle" else PACK
    try:
        result = asyncio.run(buy(offer, key, Account.from_key(wallet), max_usd=args.max_usd,
                                 base=args.base))  # fmt: skip
    except NotBought as exc:
        print(json.dumps({"status": exc.status, "error": exc.body, "charged": False}))
        return 1
    except Pending as exc:
        print(
            json.dumps(
                {
                    "status": "pending",
                    "payment_ref": str(exc),
                    "next": "read GET /hosted/v1/workspace/ledger; do not pay again",
                }
            )
        )
        return 3
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
