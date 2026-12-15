"""The prepaid bundle is said where an agent paying per page already reads, and nothing it pays
for changes: the x402 offer in the PAYMENT-REQUIRED header, the price and the settlement are
exactly what they were. A key whose credits run out is told both ways on: add credits, or pay
for the page with no key."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

pytest.importorskip("x402")
pytest.importorskip("eth_account")

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _x402_fake_facilitator import (  # noqa: E402
    FakeFacilitator,
    decode_payment_required,
    settle_failure,
    sign_payment,
)

ROOT = Path(__file__).resolve().parents[3]
PAY_TO = "0x" + "7" * 40
SUMMARY = (
    "Retrieve up to 1,000 supported public webpages or documents for $2 in retrieval costs. "
    "Individual reads remain available at $0.002."
)
PAGE = """<html><head><title>Agent payments</title></head><body><main><h1>Paying per call</h1>
<p>Agents pay for results, not subscriptions.</p></main></body></html>"""


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


svc = _load("web_read_service", ROOT / "hosted" / "web_read" / "service.py")
fetch = sys.modules["web_read_fetch"]
ws = _load("workspaces", ROOT / "hosted" / "budget_gateway" / "workspaces.py")


def _site() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        if request.url.path.startswith("/p"):
            return httpx.Response(200, text=PAGE, headers={"content-type": "text/html"})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


async def _dns(host: str, port: int) -> list[str]:
    return ["93.184.216.34"]


class Credits:
    """cohost.HostedCredits' shape over a real ledger, selling the $2 bundle or not."""

    units_per_result = 2

    def __init__(self, ledger, bundle=("2.00", 2000)):
        self.ledger, self.bundle = ledger, bundle
        self.top_up = {
            "create_key": "POST https://h.test/hosted/v1/workspaces",
            "x402": "POST https://h.test/hosted/v1/credits/x402 (USDC on Base, 1,000 credits = $1)",
        }
        if bundle:
            self.top_up["x402_bundle"] = (
                "POST https://h.test/hosted/v1/credits/x402/bundle (USDC on Base, 2,000 credits "
                "= $2.00 in one payment)"
            )

    def authenticate(self, key):
        return self.ledger.authenticate(key)

    def hold(self, workspace_id, ref, units, fresh_after_s=None):  # window: see the ledger
        return self.ledger.hold_spend(workspace_id, ref, units)

    def finish(self, ref, delivered):
        self.ledger.finish_spend(ref, delivered)


def _app(tmp_path, credits, fac=None, task=None):
    settings = svc.Settings(pay_to=PAY_TO, resource_url="http://testserver/v1/page",
                            data_dir=tmp_path / "read", operator_token="op")  # fmt: skip
    reader = fetch.Fetcher(settings.user_agent, transport=_site(), resolve=_dns)
    fac = fac or FakeFacilitator()
    app = svc.create_app(settings, facilitator=fac, fetcher=reader, credits=credits, task=task)
    return TestClient(app), fac


@pytest.fixture
def ledger(tmp_path):
    return ws.WorkspaceLedger(tmp_path / "w.sqlite3", free_runs_per_month=1000)


def _offer(c, url="https://site.test/p"):
    unpaid = c.post("/v1/page", json={"url": url})
    assert unpaid.status_code == 402
    return unpaid, decode_payment_required(unpaid)


def test_the_unpaid_402_body_mentions_the_bundle_and_the_offer_is_unchanged(tmp_path, ledger):
    with_bundle, _ = _app(tmp_path / "a", Credits(ledger))
    without, _ = _app(tmp_path / "b", Credits(ledger, bundle=None))
    a, offer_a = _offer(with_bundle)
    b, offer_b = _offer(without)
    note = a.json()["prepaid"]
    assert note["summary"] == SUMMARY
    assert "/hosted/v1/credits/x402/bundle" in note["buy"]
    assert "http://testserver/credits/v1/page" in note["then"]
    assert "spending policy allows prepaid purchases" in note["only_if"]
    assert "prepaid" not in b.json()
    # The x402 offer a client pays is byte for byte what it was: one exact $0.002 requirement.
    assert [r.model_dump() for r in offer_a.accepts] == [r.model_dump() for r in offer_b.accepts]
    assert len(offer_a.accepts) == 1 and offer_a.accepts[0].amount == "2000"
    assert "x402Version" not in a.json()  # x402 clients never read this body as an offer


def test_a_paid_page_says_it_once_settled_and_is_charged_only_its_price(tmp_path, ledger):
    c, fac = _app(tmp_path, Credits(ledger))
    _, offer = _offer(c)
    signed = sign_payment(offer)
    assert signed.payload.accepted.amount == "2000"  # what settles: the page's price
    r = c.post("/v1/page", json={"url": "https://site.test/p"},
               headers={"PAYMENT-SIGNATURE": signed.header})  # fmt: skip
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["prepaid"]["summary"] == SUMMARY
    assert body["receipt"]["price_usd"] == "0.002" and body["title"] == "Agent payments"
    assert len(fac.calls_to("settle")) == 1


def test_a_refused_or_unsettled_page_carries_no_offer_and_no_charge(tmp_path, ledger):
    c, fac = _app(
        tmp_path, Credits(ledger), fac=FakeFacilitator(settle_outcomes=[settle_failure()])
    )
    _, offer = _offer(c)
    r = c.post("/v1/page", json={"url": "https://site.test/p"},
               headers={"PAYMENT-SIGNATURE": sign_payment(offer).header})  # fmt: skip
    assert r.status_code == 402 and "prepaid" not in r.text


def test_nothing_is_said_without_a_bundle_or_for_another_product(tmp_path, ledger):
    c, _ = _app(tmp_path / "a", Credits(ledger, bundle=None))
    _, offer = _offer(c)
    r = c.post("/v1/page", json={"url": "https://site.test/p"},
               headers={"PAYMENT-SIGNATURE": sign_payment(offer).header})  # fmt: skip
    assert r.status_code == 200 and "prepaid" not in r.json()
    other = svc.page_task(fetch.Fetcher("ua", transport=_site(), resolve=_dns))
    other = type(other)(**{**other.__dict__, "prepaid_offer": False, "path": "/v1/other"})
    assert svc.prepaid_note(svc.Settings(pay_to=PAY_TO), other, Credits(ledger)) is None


def test_the_last_page_a_key_can_pay_for_says_both_ways_on(tmp_path, ledger):
    c, _ = _app(tmp_path, Credits(ledger))
    workspace, key = ledger.create_workspace()
    ledger.grant("x402", "bundle-1", workspace, 4, 1)
    auth = {"authorization": f"Bearer {key}"}
    first = c.post("/credits/v1/page", json={"url": "https://site.test/p1"}, headers=auth)
    assert first.status_code == 200 and "credits_used_up" not in first.json()
    last = c.post("/credits/v1/page", json={"url": "https://site.test/p2"}, headers=auth)
    assert last.status_code == 200
    used_up = last.json()["credits_used_up"]
    assert "x402_bundle" in used_up["add_credits"]
    assert used_up["or_pay_per_result"].startswith("POST http://testserver/v1/page with no key")
    more = c.post("/credits/v1/page", json={"url": "https://site.test/p3"}, headers=auth)
    assert more.status_code == 402 and more.json()["charged"] is False
    assert more.json()["or_pay_per_result"] == used_up["or_pay_per_result"]
    assert ledger.balance(workspace) == 0


@pytest.mark.parametrize("reads_left", [1000, 999, 500, 1, 0])
def test_a_customer_reads_exactly_what_is_left_then_is_told_both_ways_on(
    tmp_path, ledger, reads_left
):
    """1,000, 999, 500, 1 or 0 reads left: each is delivered at 2 credits, the last one says the
    credits are used up, and the next is refused without a charge, naming both continuations.
    Then a second bundle (bought after depletion) reads again."""
    c, _ = _app(tmp_path, Credits(ledger))
    workspace, key = ledger.create_workspace()
    auth = {"authorization": f"Bearer {key}"}
    if reads_left:
        ledger.grant("x402", "bundle-1", workspace, 2 * reads_left, 2 * reads_left // 10)
    for i in range(reads_left):
        r = c.post("/credits/v1/page", json={"url": f"https://s{i % 40}.test/p{i}"}, headers=auth)
        assert r.status_code == 200, (i, r.text)
        assert ("credits_used_up" in r.json()) == (i == reads_left - 1)
    refused = c.post("/credits/v1/page", json={"url": "https://site.test/pz"}, headers=auth)
    assert refused.status_code == 402 and refused.json()["charged"] is False
    assert "x402_bundle" in refused.json()["top_up"] and refused.json()["or_pay_per_result"]
    assert ledger.balance(workspace) == 0
    ledger.grant("x402", "bundle-2", workspace, 2000, 200)  # bought again after depletion
    again = c.post("/credits/v1/page", json={"url": "https://site.test/pz"}, headers=auth)
    assert again.status_code == 200 and ledger.balance(workspace) == 1998


def test_with_credits_left_paying_per_page_is_never_needed(tmp_path, ledger):
    """A key with credits reads on the credits route: no x402 offer, no on-chain payment."""
    c, fac = _app(tmp_path, Credits(ledger))
    workspace, key = ledger.create_workspace()
    ledger.grant("x402", "bundle-1", workspace, 2000, 200)
    r = c.post("/credits/v1/page", json={"url": "https://site.test/p"},
               headers={"authorization": f"Bearer {key}"})  # fmt: skip
    assert r.status_code == 200 and "PAYMENT-REQUIRED" not in r.headers
    assert fac.calls_to("verify") == [] and fac.calls_to("settle") == []


def test_the_funnel_counts_offers_and_depletion_and_records_nothing_about_the_buyer(
    tmp_path, ledger
):
    """Operator stats count how often the prepaid offer and the used-up notice reach a buyer:
    counts only, no payer, key or URL. Nothing is counted without a bundle on sale."""
    c, _ = _app(tmp_path / "a", Credits(ledger))
    _, offer = _offer(c, "https://site.test/p-secret")
    paid = c.post("/v1/page", json={"url": "https://site.test/p-secret"},
                  headers={"PAYMENT-SIGNATURE": sign_payment(offer).header})  # fmt: skip
    assert paid.status_code == 200
    workspace, key = ledger.create_workspace()
    ledger.grant("x402", "bundle-1", workspace, 2, 1)
    auth = {"authorization": f"Bearer {key}"}
    assert "credits_used_up" in c.post(
        "/credits/v1/page", json={"url": "https://site.test/p1"}, headers=auth
    ).json()
    stats = c.get("/v1/operator/stats", headers={"authorization": "Bearer op"}).json()
    events = stats["events"]
    assert events["prepaid:offered_paid_x402"] == 1
    assert events["credits:used_up_shown"] == 1
    assert not any("p-secret" in k or key in k or "0x" in k for k in events)

    without, _ = _app(tmp_path / "b", Credits(ledger, bundle=None))
    _, offer = _offer(without)
    without.post("/v1/page", json={"url": "https://site.test/p"},
                 headers={"PAYMENT-SIGNATURE": sign_payment(offer).header})  # fmt: skip
    none = without.get("/v1/operator/stats", headers={"authorization": "Bearer op"}).json()
    assert not any(k.startswith("prepaid:") for k in none["events"])


class KeylessCredits(Credits):
    """The same credits with keyless bundle sales on: a wallet buys with no key first."""

    keyless_recover = "POST https://h.test/hosted/v1/wallet/key"


def test_with_keyless_sales_the_note_skips_the_key_and_the_offer_is_unchanged(tmp_path, ledger):
    keyless, _ = _app(tmp_path / "a", KeylessCredits(ledger))
    keyed, _ = _app(tmp_path / "b", Credits(ledger))
    a, offer_a = _offer(keyless)
    b, offer_b = _offer(keyed)
    note, before = a.json()["prepaid"], b.json()["prepaid"]
    assert note["buy"] == (
        "POST https://h.test/hosted/v1/credits/x402/bundle (USDC on Base, 2,000 credits = $2.00 "
        "in one payment) from your wallet with no key: the answer includes an API key for the "
        "credits, shown once (lost it? sign in with the same wallet at POST "
        "https://h.test/hosted/v1/wallet/key). A smart-contract wallet sends a workspace key as "
        "'Authorization: Bearer irw_...' (a new key: POST https://h.test/hosted/v1/workspaces)"
    )
    # Without keyless sales the note is exactly what it was.
    assert before["buy"] == (
        "POST https://h.test/hosted/v1/credits/x402/bundle (USDC on Base, 2,000 credits = $2.00 "
        "in one payment), with a workspace key as 'Authorization: Bearer irw_...' (a new key: "
        "POST https://h.test/hosted/v1/workspaces)"
    )
    for k in ("summary", "then"):
        assert note[k] == before[k]
    for n in (note, before):  # still conditional: an operator's policy, or no extra spend
        assert "spending policy allows prepaid purchases" in n["only_if"]
        assert "(over 1,000)" in n["only_if"]  # a $2.00 bundle = 1,000 pages at $0.002
        assert "never spends more than paying per page" in n["only_if"]
        assert "keep paying per page" in n["only_if"] and "aren't refunded" in n["only_if"]
        assert n["if_it_fails"].startswith("A purchase refused or failed before it settled")
    # Keyless credits belong to the wallet (a later run signs in for a new key); keyed ones to
    # the key, so a buyer must be able to keep it. Either way: never pay again when unsure.
    assert "can always get a new key by signing in" in note["only_if"]
    assert "you can keep the key" in before["only_if"]
    assert "https://h.test/hosted/v1/wallet/key" in note["if_it_fails"]
    assert "ledger" in before["if_it_fails"] and "don't pay again" in before["if_it_fails"]
    assert [r.model_dump() for r in offer_a.accepts] == [r.model_dump() for r in offer_b.accepts]
    assert len(offer_a.accepts) == 1 and offer_a.accepts[0].amount == "2000"


WALLET_KEY = "POST https://h.test/hosted/v1/wallet/key"


class WalletCredits(KeylessCredits):
    """Keyless credits that can say what a paying wallet already holds (cohost.HostedCredits)."""

    wallet_key_url = WALLET_KEY

    def wallet_credits(self, address):
        workspace = self.ledger.wallet_workspace(address)
        return None if workspace is None else self.ledger.balance(workspace)


def _pay(c, account=None, url="https://site.test/p", headers=None):
    from eth_account import Account

    account = account or Account.create()
    _, offer = _offer(c, url)
    signed = sign_payment(offer, account)
    assert signed.payload.accepted.amount == "2000"  # the per-page price, never the bundle's
    return c.post("/v1/page", json={"url": url},
                  headers={"PAYMENT-SIGNATURE": signed.header, **(headers or {})})  # fmt: skip


def _wallet_with_credits(ledger, credits=2000):
    from eth_account import Account

    account = Account.create()
    workspace, _ = ledger.wallet_workspace_for_purchase(account.address)
    if credits:
        ledger.grant("x402", f"{account.address.lower()}:bundle", workspace, credits, credits // 10)
    return account, workspace


def test_a_paying_wallet_that_already_holds_credits_is_told_so_instead_of_offered_more(
    tmp_path, ledger
):
    c, fac = _app(tmp_path, WalletCredits(ledger))
    account, workspace = _wallet_with_credits(ledger, 1998)
    r = _pay(c, account)
    assert r.status_code == 200, r.text
    body = r.json()
    assert "prepaid" not in body  # no offer to buy more while credits are held
    held = body["entitlement"]
    assert held["credits_remaining"] == 1998
    assert held["summary"] == (
        "This wallet already holds 1,998 prepaid credits here (enough for 999 pages); you do "
        "not need to buy more while they last."
    )
    assert held["use_them"].startswith("POST http://testserver/credits/v1/page with")
    assert WALLET_KEY in held["lost_key"] and "costs nothing" in held["lost_key"]
    assert "credits were not used" in held["this_page"]
    # The page was paid at its own price, settled once, and the credits were not touched.
    assert body["receipt"]["price_usd"] == "0.002" and len(fac.calls_to("settle")) == 1
    assert ledger.balance(workspace) == 1998


def test_no_other_wallet_and_no_unpaid_402_ever_sees_a_balance(tmp_path, ledger):
    c, _ = _app(tmp_path, WalletCredits(ledger))
    owner, _ = _wallet_with_credits(ledger)
    unpaid, _ = _offer(c)
    assert "entitlement" not in unpaid.json() and "2,000" not in unpaid.text.replace(
        "2,000 credits", ""
    )
    # Another wallet pays, naming the owner's address every way a caller could: still the offer.
    named = {"x-wallet": owner.address, "x-payer": owner.address}
    other = _pay(c, headers=named)
    assert other.status_code == 200
    assert "entitlement" not in other.json() and "prepaid" in other.json()


def test_a_keyed_workspace_a_wallet_topped_up_is_never_reported_to_that_wallet(tmp_path, ledger):
    from eth_account import Account

    c, _ = _app(tmp_path, WalletCredits(ledger))
    account = Account.create()
    workspace, _ = ledger.create_workspace()
    ledger.grant("x402", f"{account.address.lower()}:n1", workspace, 2000, 200)
    r = _pay(c, account)
    assert r.status_code == 200 and "entitlement" not in r.json() and "prepaid" in r.json()


@pytest.mark.parametrize("left", [0, 1])
def test_fewer_credits_than_a_page_costs_get_the_usual_offer(tmp_path, ledger, left):
    c, _ = _app(tmp_path, WalletCredits(ledger))
    account, _ = _wallet_with_credits(ledger, left)
    r = _pay(c, account)
    assert r.status_code == 200 and "entitlement" not in r.json()
    assert r.json()["prepaid"]["summary"] == SUMMARY


def test_a_failing_lookup_never_breaks_a_paid_page(tmp_path, ledger):
    class Broken(WalletCredits):
        def wallet_credits(self, address):
            raise RuntimeError("ledger unavailable")

    c, fac = _app(tmp_path, Broken(ledger))
    r = _pay(c)
    assert r.status_code == 200, r.text
    assert r.json()["title"] == "Agent payments" and r.json()["prepaid"]["summary"] == SUMMARY
    assert "entitlement" not in r.json() and len(fac.calls_to("settle")) == 1


def test_an_unsettled_payment_discloses_nothing(tmp_path, ledger):
    c, _ = _app(
        tmp_path, WalletCredits(ledger), fac=FakeFacilitator(settle_outcomes=[settle_failure()])
    )
    account, _ = _wallet_with_credits(ledger)
    r = _pay(c, account)
    assert r.status_code == 402
    assert "entitlement" not in r.text and "1,000" not in r.text.replace("1,000 supported", "")


def test_without_the_sign_in_route_no_recovery_is_promised(tmp_path, ledger):
    class NoSignIn(WalletCredits):
        wallet_key_url = None

    c, _ = _app(tmp_path, NoSignIn(ledger))
    account, _ = _wallet_with_credits(ledger)
    held = _pay(c, account).json()["entitlement"]
    assert "lost_key" not in held and held["credits_remaining"] == 2000


def test_the_entitlement_is_counted_without_the_payer_and_not_stored_for_recovery(
    tmp_path, ledger
):
    c, _ = _app(tmp_path, WalletCredits(ledger))
    account, _ = _wallet_with_credits(ledger)
    assert "entitlement" in _pay(c, account).json()
    events = c.get("/v1/operator/stats", headers={"authorization": "Bearer op"}).json()["events"]
    assert events["prepaid:entitlement_paid_x402"] == 1
    assert "prepaid:offered_paid_x402" not in events
    assert not any("0x" in k for k in events)


def test_the_listed_description_names_the_bundle_only_while_it_is_on_sale(tmp_path, ledger):
    # The Bazaar lists the per-page route from this text before anyone pays; the bundle's own
    # route is listed only after a sale. So the per-page text ends with the bundle's live terms,
    # within the longest description that has settled, and the offer itself doesn't change.
    with_bundle, _ = _app(tmp_path / "a", Credits(ledger))
    without, _ = _app(tmp_path / "b", Credits(ledger, bundle=None))
    _, offer_a = _offer(with_bundle)
    _, offer_b = _offer(without)
    text = offer_a.resource.description
    assert text == svc.DESCRIPTION + " Or prepay $2 for 1,000 pages."
    assert text.startswith(svc.DESCRIPTION) and len(text) <= svc.OFFER_DESCRIPTION_MAX
    assert offer_b.resource.description == svc.DESCRIPTION
    assert [r.model_dump() for r in offer_a.accepts] == [r.model_dump() for r in offer_b.accepts]
    # Production's terms ($1, 1,200 credits at 2 a page) fit too.
    live = Credits(ledger, bundle=("1.00", 1200))
    settings = svc.Settings(pay_to=PAY_TO, resource_url="http://testserver/v1/page",
                            data_dir=tmp_path / "c")  # fmt: skip
    listed = svc.listed_description(settings, svc.page_task(None), live)
    assert listed == svc.DESCRIPTION + " Or prepay $1 for 600 pages."
    assert len(listed) <= svc.OFFER_DESCRIPTION_MAX


def test_a_description_with_no_room_for_the_bundle_is_left_unchanged(tmp_path, ledger):
    import dataclasses

    full = dataclasses.replace(svc.page_task(None), description="x" * svc.OFFER_DESCRIPTION_MAX)
    settings = svc.Settings(pay_to=PAY_TO, resource_url="http://testserver/v1/page",
                            data_dir=tmp_path / "c")  # fmt: skip
    assert svc.listed_description(settings, full, Credits(ledger)) == full.description
