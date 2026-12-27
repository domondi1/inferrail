"""Prepaid bundles offered in Web Read's own 402 (READ_BUNDLE_OFFERS, default off).

An automatic x402 client chooses between the offers in one 402's PAYMENT-REQUIRED header, and
signs one of them. A bundle sold only at another URL is never part of that choice. With this on,
the page route's 402 lists the prepaid bundles next to the per-page price, and one signed payment
buys the bundle, adds its credits to the paying wallet and reads the page from them.

Modes (READ_BUNDLE_OFFERS):
- `off` (default): nothing here runs; the route is exactly as before.
- `listed`: the per-page offer stays first and the bundles follow it. A client that takes the first
  offer pays per page as before; one that compares offers can choose a bundle.
- `first`: the bundles come first, largest first, then the per-page offer. A client that takes the
  first offer its own spending limit allows buys the largest bundle within that limit. The answer
  and the 402's body say so in words.
- `redeem`: the way back once bundles have been sold. The 402 is the page price only, as with
  `off`, but a wallet that holds credits is still served from them whatever it signs. With `off`
  only a sign-in or a key uses them, so an ordinary client would pay again for pages it prepaid.

What holds in every mode but `off`:
- A buyer pays only what it signed. The server never turns one authorization into another amount.
- **A wallet that holds enough credits is never charged.** Whatever offer it signs, the signature
  shows which wallet is asking; the page is served from its credits and the payment is not
  submitted. So a client that knows nothing about credits still uses the ones it bought, and can
  never buy a second bundle by accident. A signature used this way is marked used and is never
  submitted later.
- Who is asking decides what leads. A wallet that signed in (AgentCash does, before it pays) is
  known, so its public balance picks the bundle it can pay: the largest one, else the smaller one,
  else the page. Other clients show their wallet only by signing, so they are remembered by a keyed
  hash of address and user agent, in memory.
- A lead that wasn't taken is not repeated at once: the page price leads on the next try, for an
  hour, then a day (a client's own limit can stop it without telling us). Buying a bundle resets
  it. Several wallets behind one address and user agent (a proxy, a shared host) are recognised as
  soon as two of them pay; one client's refusal then holds the others back for minutes, not hours.
- That wait ends early when the client can buy more than it could: a wallet that was short is seen
  to hold enough (by the balances read anyway, see below), or the client states a limit that covers
  a bigger bundle than before. Each happens once per wait, so a balance or limit that goes up and
  down isn't met with a new lead every time.
- A refusal is remembered by its kind. Short of funds: until the funds are seen. A wallet that can't
  use a bundle: an hour, a day, a week. Our own or a passing failure: minutes, not counted against
  the client. Any other: an hour, a day. Paying per page is never held against anyone.
- While the wallet last seen buying from a client has credits, the page price leads there: whatever
  it signs isn't charged, and it needn't sign a large amount for nothing. Once they are used up the
  bundles lead again.
- A wallet refused a bundle for lack of funds is offered a smaller one next, when its balance
  covers it.
- Balances are public and only choose which offer leads: they authorize nothing. One is looked up
  for a verified sign-in without credits (cached, bounded, and skipped when slow), after a refusal
  for funds, and in the background after a page payment. Never for a plain price check.
- A price check that names no page, or the documented example, gets the page price first: catalogs
  keep showing the page's price, and it doesn't use up the client's turn. With
  `READ_BUNDLE_PROBE=page` (default `listed`) its payment offers are the page's alone: a catalog
  that takes the dearest offer as the price would show a $0.002 page at the $1 bundle's price.
  The bundles, what each saves and how to get them stay in the 402's JSON body, the largest also
  in the listing's description, and each bundle keeps its own price where it is sold. A price
  check is an empty or invalid request, or the documented example address, whoever sends it;
  every valid request for another page is answered as before. For mode `first` only.
- Nothing is charged for a page that isn't delivered: the page is read first, then the bundle
  settles, then its credits are added and the page is taken from them.
- One wallet's bundle payments are handled one at a time, so concurrent requests buy one bundle and
  read the rest from its credits.
- A wallet that can't sign in (a smart-contract wallet) couldn't get back to credits it bought with
  no key, so its bundle payment is refused, uncharged, and it is offered the page price.
- The per-page payment path itself is untouched: a $0.002 payment from a wallet without credits
  goes through the same gate as before.
- One signed payment is used one way, once, on every route that takes it: it settles, or it shows
  whose credits to use (`claim_payment`). A settled signature is public on the chain, so it never
  identifies a wallet; one that was used for credits is never submitted.
- Inferrail's own clients name themselves (`x-inferrail-source`) and refuse any other price than
  the page's, so they get the per-page 402 unchanged. Any client can ask for the same with
  `x-inferrail-offers: page`, or for the bundles first every time with `x-inferrail-offers: bundle`.
- A client may say the most it may pay at once, `x-inferrail-max-usd: 0.60`. It is offered nothing
  above that, so a wallet that holds more than its owner allows still finds the bundle it may buy.
- With starter bundles on sale (`BG_X402_STARTER_BUNDLES_USD`, default none) they follow the larger
  ones and still come before the page. A client that takes the first offer its own limit allows
  buys the largest bundle within that limit, however small the limit is, on its first try.
- The operator may choose another order for the bundles, in mode `first` only
  (`READ_BUNDLE_ORDER=0.01,0.10,1.00,0.50`, default largest first). It changes only which bundle
  comes first: never what is on sale, a client's stated limit, or the page price coming after
  them. `x-inferrail-offers: bundle` still gets the largest first: that buyer asked to prepay.

Counts only (no wallet, URL or client), in Web Read's events: `bundle_offer` (what a 402 showed),
`bundle` (selected, settled, refused, served from held credits) and `bundle_fallback` (why a
per-page payment was made while bundles are on sale).

Each per-page payment's own event (`payment_attempt` in commerce events) also keeps what its client
was shown last, whether the limit it stated covers a bundle, and the fallback reason, so a single
purchase can be explained and not only a day's counts. Codes only: no address, header or page.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import hashlib
import hmac
import json
import logging
import secrets
import time
from collections import OrderedDict
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from typing import Any

log = logging.getLogger(__name__)

MODES = ("off", "redeem", "listed", "first")
MAX_TIERS = 4  # the largest, the smaller one and up to two starters
# Menus with a bundle in front. `smaller` and `capped` start at the second largest bundle,
# `smaller2` and `capped2` at the one after it, and so on.
LED = ("first", "smaller", "capped",
       *(f"{m}{i}" for m in ("smaller", "capped") for i in range(2, MAX_TIERS)))  # fmt: skip
ALONE = "alone"  # a price check's menu: the page's offer only, the bundles in the body
LARGEST = "largest-"  # before a menu in LED: its bundles largest first, whatever the usual order
BACKOFF_S = (3600, 86_400)  # after the 1st, 2nd... lead in a row that wasn't taken
TECHNICAL_BACKOFF_S = (3600, 86_400, 7 * 86_400)  # the wallet can't use a bundle at all
SHORT_BACKOFF_S = 900  # several wallets behind one client, or a refusal that was ours or passing
BALANCE_CACHE_S = 60.0
HINT_MAX_AGE_S = 3600.0  # how old a balance may be to choose for a client by its last wallet
BALANCE_WAIT_S = 0.8  # a sign-in never waits longer than this for its wallet's balance
MAX_BALANCE_LOOKUPS = 4  # at once; one more is skipped, not queued
MAX_CLIENTS = 50_000
OPEN_CACHE_S = 5.0  # how long "bundles can be sold now" is reused by unpaid price checks


def menu_at(kind: str, i: int) -> str:
    """The menu (`smaller` or `capped`) that starts at bundle `i`, the largest being 0."""
    return "first" if i == 0 else kind if i == 1 else f"{kind}{i}"


def starts_at(menu: str) -> int:
    """The bundle a menu starts at, the largest being 0."""
    return int(menu[-1]) if menu[-1:].isdigit() else int(menu in ("smaller", "capped"))


def mode_from_env(value: str | None) -> str:
    v = (value or "off").strip().strip("\"'").strip().lower()
    if v not in MODES:
        log.error("READ_BUNDLE_OFFERS=%r is not one of %s: no bundle offers",
                  (value or "")[:32], ", ".join(MODES))  # fmt: skip
        return "off"
    return v


def probe_page_only(value: str | None) -> bool:
    v = (value or "listed").strip().strip("\"'").strip().lower()
    if v not in ("listed", "page"):
        log.error("READ_BUNDLE_PROBE=%r is not listed or page: listed", (value or "")[:32])
    return v == "page"


def order_from_env(value: str | None) -> tuple[str, ...]:
    """The bundle prices in the order to offer them; empty for largest first."""
    return tuple(p.strip() for p in (value or "").strip().strip("\"'").split(",") if p.strip())


def ranked(tiers: Any, order: tuple[str, ...]) -> tuple[Any, ...]:
    """The bundles in the order these prices name. Every bundle on sale must be named once: a
    wrong list is an error in the log and largest first, never a missing or a repeated offer."""
    if not order or not tiers:
        return ()
    by_price = {Decimal(t.price_usd): t for t in tiers}
    try:
        named = [Decimal(p) for p in order]
        if len(named) == len(tiers) and set(named) == set(by_price):
            return tuple(by_price[p] for p in named)
    except (InvalidOperation, TypeError):  # not a number
        pass
    log.error("READ_BUNDLE_ORDER=%r doesn't name each bundle on sale once (%s): largest first",
              ",".join(order)[:64], ", ".join(t.price_usd for t in tiers))  # fmt: skip
    return ()


class Seen:
    """What is remembered about one client or one signed-in wallet."""

    __slots__ = (
        "bought_by", "cause", "funds", "last", "limit", "state", "strikes", "until", "wallets",
    )  # fmt: skip

    def __init__(self) -> None:
        self.state = ""  # "", shown, refused or smaller (offer the smaller bundle next)
        self.until = 0.0
        self.strikes = 0  # leads in a row that weren't taken
        # Why the next lead is held back: "" (passed up, and we weren't told why), funds,
        # technical, temporary or other. Then what the client could buy at the time, as a number
        # of tiers: by its stated limit (-1: it stated none) and by its balance (None: not known).
        self.cause = ""
        self.limit = -1
        self.funds: int | None = None
        self.last = ""  # what its latest 402 led with, and why
        self.wallets: tuple[str, ...] = ()  # up to two wallets that signed from here
        self.bought_by: str | None = None  # the wallet last seen here buying or using credits

    @property
    def shared(self) -> bool:
        return len(self.wallets) > 1

    def signed_by(self, wallet: str, now: float) -> None:
        if wallet not in self.wallets and len(self.wallets) < 2:
            self.wallets += (wallet,)
            if self.shared:  # what one of them passed up says little about the others
                self.until = min(self.until, now + SHORT_BACKOFF_S)


class ClientMemory:
    """`Seen` by a keyed hash of address and user agent, or of a wallet; in memory only."""

    def __init__(self, now: Callable[[], float] = time.time) -> None:
        self._salt = secrets.token_bytes(16)
        self._seen: OrderedDict[bytes, Seen] = OrderedDict()
        self._now = now

    def _hash(self, text: str) -> bytes:
        return hmac.new(self._salt, text.encode(), hashlib.sha256).digest()

    def _get(self, key: bytes) -> Seen:
        seen = self._seen.setdefault(key, Seen())
        self._seen.move_to_end(key)
        while len(self._seen) > MAX_CLIENTS:
            self._seen.popitem(last=False)
        return seen

    def client(self, headers: Any, host: str) -> Seen:
        hops = [h.strip() for h in headers.get("x-forwarded-for", "").split(",") if h.strip()]
        address = headers.get("cf-connecting-ip", "").strip() or (hops[-1] if hops else host)
        return self._get(self._hash(f"client\n{address}\n{headers.get('user-agent', '')}"))

    def wallet(self, address: str) -> Seen:
        return self._get(self._hash(f"wallet\n{address.lower()}"))

    def state(self, seen: Seen) -> str:
        return seen.state if seen.until > self._now() else ""

    def signed(self, headers: Any, host: str, wallet: str) -> Seen:
        """The client a wallet's signed payment came from, which now knows that wallet."""
        seen = self.client(headers, host)
        seen.signed_by(wallet.lower(), self._now())
        return seen

    def led(self, seen: Seen, limit: int, funds: int | None) -> None:
        """A bundle led: hold the next lead back until it is taken, time passes, or the client
        can buy more than it could. `limit` and `funds`: see `Seen`."""
        if self.state(seen):  # led again before the time was up: keep the most it could buy, so
            seen.limit = max(seen.limit, limit)  # going up and down leads once, not every time
            known = [f for f in (seen.funds, funds) if f is not None]
            seen.funds = max(known) if known else None
        else:
            seen.limit, seen.funds = limit, funds
        seen.strikes += 1
        self._hold(seen, "shown", "")

    def refused(self, seen: Seen, state: str, cause: str, limit: int, funds: int | None) -> None:
        """A bundle payment was refused. The lead it answered is already counted by `led`."""
        if not self.state(seen):
            seen.limit = limit
        seen.limit, seen.funds = max(seen.limit, limit), funds
        if cause == "temporary":  # not the client's doing
            seen.strikes = max(0, seen.strikes - 1)
        else:
            seen.strikes = max(1, seen.strikes)
        self._hold(seen, state, cause)

    def _hold(self, seen: Seen, state: str, cause: str) -> None:
        waits = TECHNICAL_BACKOFF_S if cause == "technical" else BACKOFF_S
        short = seen.shared or cause == "temporary"
        wait = SHORT_BACKOFF_S if short else waits[min(seen.strikes, len(waits)) - 1]
        seen.state, seen.cause, seen.until = state, cause, self._now() + wait

    def clear(self, seen: Seen) -> None:
        seen.state, seen.cause, seen.until, seen.strikes = "", "", 0.0, 0


class WalletLocks:
    """One lock per wallet, kept only while someone holds or waits for it."""

    def __init__(self) -> None:
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}

    @contextlib.asynccontextmanager
    async def hold(self, wallet: str) -> Any:
        lock, users = self._locks.get(wallet, (asyncio.Lock(), 0))
        self._locks[wallet] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            lock, users = self._locks[wallet]
            if users <= 1:
                del self._locks[wallet]
            else:
                self._locks[wallet] = (lock, users - 1)


class BundleOffers:
    """The decisions, without any HTTP: which offers lead, and what a signed payment is."""

    def __init__(
        self, mode: str, sales: Any, event: Callable[[str, str], None],
        has_credits: Callable[[str], bool] = lambda _wallet: False, order: tuple[str, ...] = (),
        probe_page_only: bool = False,
    ) -> None:  # fmt: skip
        self.mode = mode
        self.probe_page_only = probe_page_only
        self.sales = sales
        # `redeem` needs no sales: it must keep working when they are switched off.
        self.tiers = tuple(sorted(sales.tiers, key=lambda t: -t.atomic)) if sales else ()
        self.ranked = ranked(self.tiers, order)  # the operator's order; empty: largest first
        self.event = event
        self.has_credits = has_credits  # whether a wallet can pay a page from credits (local)
        self.clients = ClientMemory()
        self.locks = WalletLocks()
        self._open = (0.0, False)
        self._balances: OrderedDict[str, tuple[float, int]] = OrderedDict()
        self._looking = 0
        self._pool = concurrent.futures.ThreadPoolExecutor(
            MAX_BALANCE_LOOKUPS, thread_name_prefix="bundle-balance"
        )
        self._tasks: set[Any] = set()

    def count(self, kind: str, code: str) -> None:
        try:  # telemetry never changes an answer
            self.event(kind, code)
        except Exception:  # noqa: BLE001
            log.warning("bundle offer not counted", exc_info=True)

    def _on_sale(self) -> bool:
        at, is_open = self._open
        if time.monotonic() - at > OPEN_CACHE_S or not at:
            try:
                is_open = bool(self.sales.is_open())
            except Exception:  # noqa: BLE001 -- the page is still sold at its own price
                log.exception("bundle sales state unreadable; offering the page price only")
                is_open = False
            self._open = (time.monotonic(), is_open)
        return is_open

    # -- public balances (they choose which offer leads, and authorize nothing) ---------------
    def _known_balance(self, wallet: str, max_age: float) -> int | None:
        hit = self._balances.get(wallet.lower())
        return hit[1] if hit and time.monotonic() - hit[0] <= max_age else None

    async def balance(self, wallet: str, fresh: bool = False) -> int | None:
        """The wallet's public balance, or None when it isn't known quickly."""
        if not fresh and (known := self._known_balance(wallet, BALANCE_CACHE_S)) is not None:
            return known
        if self._looking >= MAX_BALANCE_LOOKUPS:
            self.count("bundle_balance", "skipped_busy")
            return None
        self._looking += 1

        def done(_future: Any) -> None:  # on the loop, whether it ended, failed or was cancelled
            self._looking -= 1

        try:
            lookup = asyncio.get_running_loop().run_in_executor(
                self._pool, self.sales.balance, wallet
            )
            lookup.add_done_callback(done)
        except RuntimeError:  # shutting down
            self._looking -= 1
            return None
        try:
            # Shielded: a slow lookup keeps its slot until its thread really ends.
            found = await asyncio.wait_for(asyncio.shield(lookup), BALANCE_WAIT_S)
        except Exception:  # noqa: BLE001 -- slow or failing: unknown
            log.info("wallet balance not read", exc_info=True)
            found = None
        self.count("bundle_balance", "unknown" if found is None else "read")
        if found is not None:
            self._balances[wallet.lower()] = (time.monotonic(), found)
            self._balances.move_to_end(wallet.lower())
            while len(self._balances) > MAX_CLIENTS:
                self._balances.popitem(last=False)
        return found

    # -- what happened -------------------------------------------------------------------------
    def paid_per_page(self, headers: Any, host: str, wallet: str) -> None:
        """A wallet paid for a page here: learn it, and its balance in the background."""
        self.clients.signed(headers, host, wallet)
        if self.mode == "first" and self._known_balance(wallet, BALANCE_CACHE_S) is None:
            task = asyncio.get_running_loop().create_task(self.balance(wallet))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    def used_credits(self, headers: Any, host: str, wallet: str) -> None:
        """A wallet bought a bundle here, or was served from its credits."""
        seen = self.clients.signed(headers, host, wallet)
        seen.bought_by = wallet
        self._balances.pop(wallet.lower(), None)  # a purchase changed it
        for one in (seen, self.clients.wallet(wallet)):
            self.clients.clear(one)

    async def refused(
        self, headers: Any, host: str, tier: Any, payer: str | None, reason: str
    ) -> str:
        """A bundle payment wasn't taken: what is offered next, a smaller bundle or `page`."""
        menu = await self.after_refusal(tier, payer, reason)
        cause, funds = refusal_cause(reason), None
        if cause == "funds":  # when its balance can't be read, any later reading is news
            balance = self._known_balance(payer, BALANCE_CACHE_S) if payer else None
            funds = 0 if balance is None else self._can_buy(balance)
        known = [self.clients.client(headers, host)]
        if payer:
            known = [self.clients.signed(headers, host, payer), self.clients.wallet(payer)]
        state = menu if menu in LED else "refused"
        for seen in known:
            self.clients.refused(seen, state, cause, self._stated(own_limit(headers)), funds)
        return self._as_asked(headers, menu)

    # -- the choice ----------------------------------------------------------------------------
    def _can_buy(self, atomic: int) -> int:
        """How many of the bundles this amount covers."""
        return sum(atomic >= t.atomic for t in self.tiers)

    def _stated(self, limit: int | None) -> int:
        return -1 if limit is None else self._can_buy(limit)

    def _can_buy_more(self, seen: Seen, limit: int, funds: int | None) -> bool:
        """Whether a client whose next lead is held back can now buy a bundle it couldn't then:
        its wallet was short and no longer is, or it states a limit that covers more. A refusal
        for any other reason isn't undone by either."""
        if funds is not None and seen.funds is not None and funds > seen.funds:
            return True
        # A higher limit doesn't help a wallet that was short, unless its balance is known.
        short = seen.funds is not None and seen.funds < len(self.tiers) and funds is None
        return not seen.cause and not short and limit > max(0, seen.limit)

    def _as_asked(self, headers: Any, menu: str) -> str:
        """A client that asks for the bundles gets the largest first, whatever the usual order."""
        asked = headers.get("x-inferrail-offers", "").strip().lower() == "bundle"
        return LARGEST + menu if asked and self.ranked and menu in LED else menu

    def _lead(self, balance: int | None) -> str:
        i = 0 if balance is None else self._largest_within(balance)
        return "listed:wallet_short" if i is None else menu_at("smaller", i)

    def _largest_within(self, atomic: int) -> int | None:
        return next((i for i, t in enumerate(self.tiers) if atomic >= t.atomic), None)

    def _within(self, shown: str, limit: int | None) -> str:
        """`shown`, without any offer above the client's own limit."""
        if limit is None or limit >= self.tiers[0].atomic or shown.startswith("page"):
            return shown
        i = self._largest_within(limit)
        if i is None:
            return "page:own_limit"
        # A wallet too short for this bundle, or one that just passed it up, gets the page price.
        if shown not in LED:
            return shown.replace("listed", "page", 1)
        return menu_at("capped", max(i, starts_at(shown)))

    def choosing(self, headers: Any) -> bool:
        """Whether this ask's offers depend on who is asking (else no balance is needed)."""
        asked = headers.get("x-inferrail-offers", "").strip().lower()
        if self.mode not in ("listed", "first") or asked == "page" or not self._on_sale():
            return False
        return asked == "bundle" or (self.mode == "first" and not (
            headers.get("x-inferrail-source") or headers.get("x-inferrail-prepaid")
        ))  # fmt: skip

    def menu(
        self, headers: Any, host: str, wallet: str | None = None, balance: int | None = None,
        probe: bool = False,
    ) -> str:  # fmt: skip
        """The 402 an unpaid request gets: `first`, `smaller`, `capped` (the smaller bundle, then
        the page: nothing above the client's stated limit), `listed` or `page` (today's).

        `wallet` and `balance`: from a verified sign-in that opened no credits. `probe`: the
        request names no page of its own."""
        asked = headers.get("x-inferrail-offers", "").strip().lower()
        limit = own_limit(headers)
        if asked == "bundle" and self.mode in ("listed", "first") and self._on_sale():
            # Its buyer wants one: nothing to hold back.
            shown = self._within(self._lead(balance), limit)
            self.clients.client(headers, host).last = shown
        elif headers.get("x-inferrail-source") or headers.get("x-inferrail-prepaid"):
            shown = "page:own_client"
        elif asked == "page":
            shown = "page:asked"
        elif self.mode == "redeem":
            shown = "page:redeem_only"
        elif not self._on_sale():
            shown = "page:sales_closed"
        elif self.mode == "listed":
            shown = self._within("listed", limit)
        elif probe:
            shown = self._within("listed:probe", limit)
            if self.probe_page_only and shown.startswith("listed"):
                shown = f"{ALONE}:probe"
            self.clients.client(headers, host).last = shown  # it may pay from this answer
        else:
            client = self.clients.client(headers, host)
            seen = client
            if wallet:
                seen = self.clients.wallet(wallet)
                if client.last.split(":")[0] in LED and client.strikes:
                    # The ask just before this one is the same request, so it wasn't declined.
                    client.strikes -= 1
                    client.state, client.until = "", 0.0
            elif len(client.wallets) == 1:
                balance = self._known_balance(client.wallets[0], HINT_MAX_AGE_S)
            state = self.clients.state(seen)
            stated = self._stated(limit)
            funds = None if balance is None else self._can_buy(balance)
            if state and self._can_buy_more(seen, stated, funds):
                state = ""
            elif state == "shown" and seen.funds is None:
                seen.funds = funds  # first known now: the start to compare later balances with
            if (not wallet and client.bought_by and not client.shared
                    and self.has_credits(client.bought_by)):  # fmt: skip
                shown = "listed:has_credits"
            elif state in LED:
                shown = state
            elif state:
                why = f"_{seen.cause}" if state == "refused" and seen.cause != "other" else ""
                shown = f"listed:already_{state}{why}"
            else:
                shown = self._lead(balance)
            shown = self._within(shown, limit)
            if shown in LED:
                self.clients.led(seen, stated, funds)
            seen.last = client.last = shown
        self.count("bundle_offer", shown + (":signed_in" if wallet else ""))
        return self._as_asked(headers, shown.split(":")[0])

    def in_order(self, menu: str) -> tuple[list[Any], list[Any]]:
        """(bundles before the page offer, bundles after it) for a menu."""
        kind = menu.removeprefix(LARGEST)
        if kind == ALONE:
            return [], []
        if kind not in LED:
            return [], list(self.tiers)
        i = starts_at(kind)
        before, after = self.tiers[i:], () if kind.startswith("capped") else self.tiers[:i]
        if self.ranked and kind == menu:
            before, after = ([t for t in self.ranked if t in part] for part in (before, after))
        return list(before), list(after)

    def menus(self) -> list[str]:
        """Every menu a 402 can carry with the bundles on sale."""
        later = range(1, len(self.tiers))
        led = ["first", *(menu_at(m, i) for m in ("smaller", "capped") for i in later)]
        alone = [ALONE] if self.probe_page_only else []
        return ["listed", *alone, *led, *(LARGEST + m for m in led if self.ranked)]

    async def after_refusal(self, tier: Any, payer: str | None, reason: str) -> str:
        """`smaller` (or the menu that starts further down) when the payer was short of funds for
        this bundle and its balance covers a smaller one, else `page`."""
        if self.mode != "first" or not payer or refusal_cause(reason) != "funds":
            return "page"
        if tier is self.tiers[-1]:
            return "page"
        balance = await self.balance(payer, fresh=True)
        i = None if balance is None else self._largest_within(balance)
        return "page" if i is None or i <= self.tiers.index(tier) else menu_at("smaller", i)

    def fallback_reason(self, headers: Any, host: str, wallet: str | None = None) -> str:
        """Why a per-page payment was made while bundles are on sale, as far as we can see it."""
        if headers.get("x-inferrail-source") or headers.get("x-inferrail-prepaid"):
            return "own_client"
        if headers.get("x-inferrail-offers", "").strip().lower() == "page":
            return "client_asked_for_page_price"
        if self.mode == "redeem":
            return "not_offered"
        if not self._on_sale():
            return "sales_closed"
        if self.mode == "listed":
            return "page_price_listed_first"
        last = (self.clients.wallet(wallet).last if wallet else "") or self.clients.client(
            headers, host
        ).last
        if last in LED:
            return "client_limit_or_choice"  # a bundle led and it signed the page offer
        return {
            "": "no_offer_seen",  # it signed without asking first, or asked as another client
            "listed:probe": "price_check_named_no_page",
            f"{ALONE}:probe": "price_check_named_no_page",
            "listed:own_limit": "client_limit_below_smallest_bundle",
            "listed:already_shown": "bundle_not_taken_earlier",
            "listed:already_refused": "bundle_payment_refused_earlier",
            "listed:already_refused_funds": "wallet_was_short_of_the_bundle",
            "listed:already_refused_technical": "wallet_cannot_use_bundles",
            "listed:already_refused_temporary": "bundle_sale_failed_for_now",
            "listed:wallet_short": "balance_below_smallest_bundle",
            "listed:has_credits": "other_wallet_or_credits_just_used_up",
        }.get(last.replace("page:", "listed:", 1), "unknown")

    def evidence(self, headers: Any, host: str, wallet: str | None = None) -> dict[str, str]:
        """What led to a per-page payment, kept with that purchase: codes only, no address,
        header, amount the client stated or page."""
        shown = (self.clients.wallet(wallet).last if wallet else "") or self.clients.client(
            headers, host
        ).last
        limit = own_limit(headers)
        covers = "none stated" if limit is None else "less than any bundle"
        if limit is not None and (fits := [t for t in self.tiers if limit >= t.atomic]):
            covers = f"covers ${fits[0].price_usd}"
        return {"offers_shown": shown or "none seen", "client_limit": covers,
                "bundle_fallback": self.fallback_reason(headers, host, wallet)}  # fmt: skip

    def tier_of(self, payload: Any) -> Any:
        """The bundle this payment names (by receiving address and amount), or None."""
        if not self.tiers:
            return None
        try:
            accepted = payload.accepted
            if str(accepted.pay_to).lower() != self.sales.pay_to.lower():
                return None
            return next((t for t in self.tiers if str(t.atomic) == str(accepted.amount)), None)
        except Exception:  # noqa: BLE001 -- not a payment of ours
            return None


def refusal_cause(reason: str) -> str:
    """What kind of refusal this is, from its code: funds, technical, temporary, or other when the
    code doesn't say."""
    said = reason.lower()
    if "insufficient_funds" in said or "insufficient_balance" in said:
        return "funds"
    if said == "wallet_cannot_sign_in":
        return "technical"
    passing = ("unavailable", "unexpected", "timeout", "expired", "daily credit sales", "paused",
               "capacity")  # fmt: skip
    return "temporary" if any(p in said for p in passing) else "other"


def current(payload: Any, now: float | None = None) -> bool:
    """Whether the signed authorization is inside its own validity window."""
    try:
        auth = payload.payload["authorization"]
        t = time.time() if now is None else now
        return int(auth["validAfter"]) <= t < int(auth["validBefore"])
    except Exception:  # noqa: BLE001
        return False


def own_limit(headers: Any) -> int | None:
    """The most this client says it may pay at once (`x-inferrail-max-usd`), in USDC units; None
    when it says nothing. One that can't be read counts as 0: the page price only."""
    said = headers.get("x-inferrail-max-usd")
    if said is None:
        return None
    try:
        usd = Decimal(said.strip().removeprefix("$"))
        return int(usd * 1_000_000) if usd.is_finite() and 0 <= usd < 1_000_000 else 0
    except InvalidOperation:
        return 0


def for_credits(body: bytes) -> str:
    """The claim of a signed payment that shows whose credits pay for exactly this request."""
    return f"credits:{hashlib.sha256(body).hexdigest()}"


def valid_before(payload: Any) -> int:
    return int(payload.payload["authorization"]["validBefore"])


def label(tier: Any, per_page: int) -> str:
    """What this offer buys, inside the offer itself: a client may show only the one it signs."""
    return f"Prepaid bundle: {tier.total // per_page:,} pages, not one page"


def buys(tier: Any, per_page: int) -> dict[str, Any]:
    """The same for software, in schema.org's words (Offer.includesObject): the bundle's price
    divided by this is the price of one."""
    return {"amountOfThisGood": tier.total // per_page, "unitText": "page"}


def volume(price_usd: Any, results: int, single_usd: Any) -> dict[str, Any]:
    """What a bundle is worth next to paying per result, as numbers an agent can compare: the
    price of each if all are used, and the count above which it is cheaper (None: never)."""
    if results <= 0:  # too few credits for even one
        return {"usd_each_if_all_used": None, "cheaper_above": None, "discount_percent": 0}
    price, single = Decimal(str(price_usd)), Decimal(str(single_usd))
    each = price / results
    return {"usd_each_if_all_used": f"{Decimal(f'{each:.3g}').normalize():f}",
            "cheaper_above": int(price / single) if each < single else None,
            "discount_percent": max(0, int(100 * (1 - each / single)))}  # fmt: skip


def explain(offers: BundleOffers, shown: str, per_page: int, price_usd: str) -> dict[str, Any]:
    """The bundles in words, for the 402's JSON body."""
    kind = shown.removeprefix(LARGEST)
    tiers = offers.tiers[starts_at(kind) if kind.startswith("capped") else 0 :]
    if offers.ranked and kind in LED:  # as in the header
        tiers = tuple(t for part in offers.in_order(shown) for t in part)
    return {
        "order": (
            "The PAYMENT-REQUIRED header lists the prepaid bundles first. A client that signs the "
            "first offer it can afford buys a bundle; to pay for this page only, choose the "
            f"${price_usd} offer, set your client's spending limit, or send "
            "'x-inferrail-offers: page'. A bundle is paid to "
            f"{offers.sales.pay_to}, not to the page's address."
            if kind in LED
            else "This looks like a price check (no valid page request, or the documented "
            f"example), so its one offer is the price of one page, ${price_usd}. A request for "
            "a page of your own may list these prepaid bundles first, as will "
            "'x-inferrail-offers: bundle'."
            if kind == ALONE
            else f"The ${price_usd} offer for this page is first; the prepaid bundles follow it."
        ),
        "bundles": [
            {"price_usd": t.price_usd, "credits": t.total, "pages": t.total // per_page,
             "bonus_credits": t.bonus, "amount_atomic": str(t.atomic), "optional": True,
             "includesObject": buys(t, per_page),
             **volume(t.price_usd, t.total // per_page, price_usd)}
            for t in tiers
        ],
        "then": "Credits belong to the paying wallet and don't expire; unused credits aren't "
        "refunded. Later requests here from the same wallet use them: sign any x402 offer as "
        "usual, and while the wallet has enough credits the payment is not submitted and nothing "
        "is charged.",
    }  # fmt: skip


def without_payment(scope: Any) -> Any:
    """The same request with its payment removed, asking for JSON (the x402 library answers a
    browser's Accept with a web page), to get the page gate's unpaid 402."""
    drop = (b"payment-signature", b"x-payment", b"accept")
    kept = [(k, v) for k, v in scope["headers"] if k.lower() not in drop]
    return {**scope, "headers": [*kept, (b"accept", b"application/json")]}


def refused_json(content: dict[str, Any], reason: str) -> bytes:
    return json.dumps({**content, "bundle": {
        "status": "not_bought", "reason": reason,
        "next": "No page was delivered and nothing was charged. Pay an offer in this response "
                "instead.",
    }}).encode()  # fmt: skip
