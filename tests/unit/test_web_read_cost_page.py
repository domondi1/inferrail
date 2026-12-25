"""The public cost page shows the same numbers its script computes, and names its sources."""

from __future__ import annotations

import importlib.util
import json
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PAGE = (ROOT / "docs" / "web-read" / "cost" / "index.html").read_text(encoding="utf-8")
DATA = json.loads((ROOT / "benchmarks" / "web_read" / "prices.json").read_text())
OFFERS = {offer["id"]: offer for offer in DATA["offers"]}

spec = importlib.util.spec_from_file_location("cost", ROOT / "benchmarks" / "web_read" / "cost.py")
assert spec and spec.loader
cost_script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cost_script)
cost = cost_script.cost


def row(name: str) -> str:
    return next(r for r in PAGE.split("<tr>") if name in r)


def test_page_shows_the_computed_prices_date_and_sources():
    assert DATA["checked"] in PAGE
    rows = {
        "inferrail_card": "</a>, card", "inferrail_usdc": "USDC bundle",
        "firecrawl_payg": "Firecrawl</a>, pay", "webcrawlerapi_payg": "WebCrawlerAPI</a>",
    }  # fmt: skip
    assert rows.keys() == OFFERS.keys()
    for key, name in rows.items():
        per_1000 = Decimal(OFFERS[key]["page_usd"]) * 1000
        assert f"${per_1000:.2f}" in row(name), key
        pdfs = cost(OFFERS[key], 0, 100, 20)
        assert (f"${pdfs:.2f}" if pdfs is not None else "Not stated") in row(name), key
    for key in ("firecrawl_payg", "webcrawlerapi_payg"):
        assert OFFERS[key]["source"] in PAGE


def test_free_pages_and_unpublished_prices():
    assert cost(OFFERS["firecrawl_payg"], 1000) == 0
    assert cost(OFFERS["firecrawl_payg"], 1500) == Decimal("1.000")
    assert cost(OFFERS["webcrawlerapi_payg"], 10, 1, 5) is None


def test_our_prices_match_the_product_inventory():
    catalog = json.loads((ROOT / "docs" / "product-catalog.json").read_text())
    read = next(p for p in catalog["products"] if p["id"] == "web-read")
    assert OFFERS["inferrail_card"]["page_usd"] == read["price_usd"]
    bundle = read["prepaid_bundle"]
    per_page = Decimal(bundle["price_usd"]) / bundle["results"]
    assert Decimal(OFFERS["inferrail_usdc"]["page_usd"]) == per_page
