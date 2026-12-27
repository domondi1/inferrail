"""The prepaid bundle at $1 (1,000 credits, 500 Web Read pages) as the deployment sells it.

$1 is the largest single payment the stock x402 SDKs sign without their limit being raised
(@x402/core and Python x402 default to a $1 cap, compared with <=). What must hold:
- the bundle's own offer is one exact payment of 1000000 on its own route, and its unpaid 402
  body says what it is, how the credits are used, when not to buy and what to do when unsure;
- the per-page Web Read offer is exactly what it was: one $0.002 requirement;
- the credits routes' OpenAPI names the bundle as a way to fund them (it said card only);
- every unpaid per-page 402 is counted, with no payer, URL or client.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("x402")
pytest.importorskip("eth_account")

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _x402_fake_facilitator import FakeFacilitator  # noqa: E402

COHOST = Path(__file__).resolve().parents[3] / "hosted" / "budget_gateway" / "cohost.py"
PAY_TO = "0x" + "9" * 40
READ_PAY_TO = "0x" + "7" * 40
ONE_DOLLAR = {
    "BG_X402_BUNDLE_PRICE_USD": "1.00",
    "BG_X402_BUNDLE_CREDITS": "1000",
    "BG_X402_BUNDLE_KEYLESS": "1",
}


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
    monkeypatch.setenv("READ_PAY_TO", READ_PAY_TO)
    monkeypatch.setenv("READ_CREDITS", "1")
    monkeypatch.setenv("BG_OPERATOR_TOKEN", "op")
    cohost = _load("budget_gateway_cohost", COHOST)
    trial_mod, hosted_mod = cohost.load_modules()

    def make(name: str, **env: str):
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
        return cohost.create_combined_app(
            tmp_path / f"trial-{name}",
            settings,
            facilitator=FakeFacilitator(),
            modules=(trial_mod, hosted_mod),
            web_search=None, finder=None, packages=None, domains=None, godmode=None,
            jobs=None, job_search=None, tech=None, contacts=None, robust=None, intel=None,
        )  # fmt: skip

    return make


def _offer(response) -> dict:
    header = response.headers["payment-required"]
    return json.loads(base64.b64decode(header))


def test_the_bundle_402_is_one_dollar_and_its_body_says_what_it_is(build):
    app = build("one", **ONE_DOLLAR)
    with TestClient(app) as c:
        r = c.post("/hosted/v1/credits/x402/bundle", json={})
    assert r.status_code == 402
    (accept,) = _offer(r)["accepts"]
    assert accept["amount"] == "1000000" and accept["payTo"] == PAY_TO
    body = r.json()
    assert body["charged"] is False and body["error"] == "payment_required"
    assert "1,000 Inferrail credits for $1.00" in body["product"]
    assert "500 Web Read pages" in body["product"] and "no expiry" in body["product"]
    assert "/read/credits/v1/page" in body["then"]
    rule = body["only_if"]
    assert "spending policy allows prepaid purchases" in rule and "$0.002 a page" in rule
    assert "(over 500)" in rule and "never spends more than paying per page" in rule
    assert "aren't refunded" in rule
    assert "don't pay again" in body["if_it_fails"]
    assert "/hosted/v1/wallet/key" in body["if_it_fails"] and "api_key" in body["key"]


def test_with_a_one_dollar_bundle_the_per_page_offer_is_unchanged(build):
    app = build("one", **ONE_DOLLAR)
    with TestClient(app) as c:
        r = c.post("/read/v1/page", json={"url": "https://example.com/"})
    assert r.status_code == 402
    (accept,) = _offer(r)["accepts"]
    assert accept["amount"] == "2000" and accept["payTo"] == READ_PAY_TO
    note = r.json()["prepaid"]
    assert note["summary"] == (
        "Retrieve up to 500 supported public webpages or documents for $1 in retrieval costs. "
        "Individual reads remain available at $0.002."
    )
    assert "1,000 credits = $1.00 in one payment" in note["buy"]
    assert note["if_it_fails"].startswith("A purchase refused or failed before it settled")


def test_every_surface_that_offers_the_bundle_says_when_to_buy_it(build):
    # An agent decides from whichever surface it reads: the condition must be on all of them,
    # not only in 402 bodies (a client that pays a 402 itself never shows that body).
    app = build("one", **ONE_DOLLAR)
    with TestClient(app) as c:
        pricing = c.get("/hosted/pricing").json()["credits"]["x402_bundle"]["note"]
        doc = c.get("/openapi.json").json()
        page = c.post("/read/v1/page", json={"url": "https://example.com/"}).json()["prepaid"]
        bundle = c.post("/hosted/v1/credits/x402/bundle", json={}).json()
    described = doc["paths"]["/hosted/v1/credits/x402/bundle"]["post"]["description"]
    for text in (pricing, described, page["only_if"], bundle["only_if"]):
        assert "spending policy allows prepaid purchases" in text
        assert "unless that policy forbids them" in text  # never overrides an operator's no
        assert "would cost more than" in text and "fits your budget" in text
        assert "aren't refunded" in text


@pytest.mark.parametrize("bonus,each,above", [("0", "0.002", None), ("1000", "0.001", 500)])
def test_every_surface_says_what_the_bundle_saves_and_none_denies_it(build, bonus, each, above):
    # With bonus credits the bundle is a discount; without them it isn't, and nothing says it is.
    app = build("two", **ONE_DOLLAR, BG_X402_BUNDLE_BONUS_CREDITS=bonus, READ_MCP="1")
    with TestClient(app) as c:
        pricing = c.get("/hosted/pricing").json()["credits"]["x402_bundle"]["note"]
        doc = c.get("/openapi.json").json()["paths"]["/hosted/v1/credits/x402/bundle"]["post"]
        guide = c.get("/hosted/llms.txt").text
    for text in (pricing, doc["description"], guide):
        assert "price is unchanged" not in text
        assert ("$0.001 a Web Read page if you use all 1,000" in text) is bool(above)
        assert ("cheaper for more than 500 pages" in text) is bool(above)
        assert ("The same $0.002 a Web Read page" in text) is not bool(above)
    offers = sys.modules["web_read_bundle_offers"]
    pages = 1000 if above else 500
    assert offers.volume("1.00", pages, "0.002") == {
        "usd_each_if_all_used": each, "cheaper_above": above,
        "discount_percent": 50 if above else 0}  # fmt: skip


def test_an_uneven_price_is_rounded_and_an_empty_bundle_claims_nothing(build):
    offers = sys.modules["web_read_bundle_offers"]
    value = sys.modules["budget_gateway_service"].bundle_value
    assert offers.volume("1.00", 600, "0.002")["usd_each_if_all_used"] == "0.00167"
    assert value("1.00", 1200).startswith("$0.00167 a Web Read page if you use all 600,")
    assert offers.volume("0.01", 0, "0.002") == {
        "usd_each_if_all_used": None, "cheaper_above": None, "discount_percent": 0}  # fmt: skip
    assert value("0.01", 1) == ""


def test_the_hosted_tool_says_its_price_and_when_prepaying_is_cheaper(build):
    svc = sys.modules["web_read_service"]
    settings = SimpleNamespace(
        price_usd="0.002", resource_url="https://h.test/read/v1/page", mount_prefix="/read"
    )
    task = SimpleNamespace(result_noun="page", prepaid_offer=True, path="/v1/page")
    sale = SimpleNamespace(bundle=("1.00", 2000), top_up={"x402_bundle": "POST https://h.test/b"})
    text = svc.mcp_price_note(settings, task, sale)
    assert text.startswith(" $0.002 per delivered page. For more than 500 pages")
    assert "$1 for 1,000 ($0.001 each if you use them all)" in text
    assert "POST https://h.test/b" in text and "only if your operator allows" in text
    plain = " $0.002 per delivered page."
    sale.bundle = ("1.00", 1000)  # no bonus: no saving, so none is claimed
    assert svc.mcp_price_note(settings, task, sale) == plain
    assert svc.mcp_price_note(settings, task, None) == plain


def test_the_skill_states_the_discount_the_catalog_states():
    root = COHOST.parents[2]
    catalog = json.loads((root / "docs/product-catalog.json").read_text())
    bundle = next(p for p in catalog["products"] if p["id"] == "web-read")["prepaid_bundle"]
    skill = " ".join((root / "skills/inferrail-web-read/SKILL.md").read_text().split())
    assert f"${bundle['usd_per_result_if_all_used']} a page if you use them all" in skill
    assert f"for more than {bundle['cheaper_above_results']} pages" in skill
    assert f"up to {bundle['results']:,} supported public webpages" in skill
    assert "however you pay" not in skill and "ame price per page" not in skill


def test_the_credits_routes_name_the_bundle_as_a_way_to_fund_them(build):
    app = build("one", **ONE_DOLLAR)
    with TestClient(app) as c:
        doc = c.get("/openapi.json").json()
    text = doc["paths"]["/read/credits/v1/page"]["post"]["description"]
    assert "/hosted/v1/credits/x402/bundle: 1,000 credits for $1.00" in text
    assert "no key needed" in text
    assert "card" not in text  # no Stripe in this deployment: never name a rail it lacks


def test_without_a_bundle_the_credits_routes_never_name_one(build):
    app = build("none")
    with TestClient(app) as c:
        doc = c.get("/openapi.json").json()
    text = doc["paths"]["/read/credits/v1/page"]["post"]["description"]
    assert "bundle" not in text and "Fund the workspace before calling." in text


def test_unpaid_per_page_challenges_are_counted_without_who_asked(build):
    app = build("one", **ONE_DOLLAR)
    with TestClient(app) as c:
        for i in range(3):
            assert (
                c.post("/read/v1/page", json={"url": f"https://example.com/{i}"}).status_code == 402
            )
        stats = c.get("/read/v1/operator/stats", headers={"authorization": "Bearer op"})
    assert stats.status_code == 200
    events = stats.json()["events"]
    assert events["x402:unpaid_challenge_prepaid"] == 3
    assert "example.com" not in json.dumps(events) and "0x" not in json.dumps(events)


def test_one_dollar_is_within_the_stock_sdk_default_cap():
    # The bundle is meant to be signable by an x402 SDK as installed; that is a property of the
    # configured price, so the configuration check keeps $0.001 credits at this price too.
    assert Decimal(ONE_DOLLAR["BG_X402_BUNDLE_PRICE_USD"]) * 1000 == int(
        ONE_DOLLAR["BG_X402_BUNDLE_CREDITS"]
    )
    assert Decimal(ONE_DOLLAR["BG_X402_BUNDLE_PRICE_USD"]) <= Decimal("1")


def test_the_machine_guides_state_the_bundle_and_when_to_buy_it(build):
    # An agent that starts from the origin's /llms.txt or Web Read's own guide meets the same
    # terms and the same condition as the 402 body (prepaid_note), bonus included.
    app = build("guides", **ONE_DOLLAR, BG_X402_BUNDLE_BONUS_CREDITS="200")
    with TestClient(app) as c:
        root = c.get("/llms.txt").text
        guide = c.get("/read/llms.txt").text
        note = c.post("/read/v1/page", json={"url": "https://example.com/"}).json()["prepaid"]
    assert "/hosted/v1/credits/x402/bundle` sells 1,200 credits for $1.00" in root
    assert "(600 pages at 2 credits each)" in root and "/read/llms.txt (Prepaid bundle)" in root
    assert "## Prepaid bundle" in guide
    for part in ("summary", "only_if", "then"):
        assert note[part] in guide
    assert "Retrieve up to 600 supported public webpages" in guide
    assert "unless that policy forbids them" in guide  # never overrides an operator's no
    assert "1,000 credits = $1)" in guide  # the pack: no bonus


def test_without_a_bundle_the_guides_never_name_one(build):
    app = build("noguide")
    with TestClient(app) as c:
        root, guide = c.get("/llms.txt").text, c.get("/read/llms.txt").text
    assert "/v1/credits/x402/bundle" not in root and "## Prepaid bundle" not in guide
