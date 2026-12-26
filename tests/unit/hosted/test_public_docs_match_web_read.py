"""The README's Web Read facts come from the service, so a price or route change can't leave
them stale."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_the_readme_states_web_reads_price_route_and_recovery_window():
    svc = _load("web_read_service_docs", ROOT / "hosted" / "web_read" / "service.py")
    cohost = _load("budget_gateway_cohost_docs", ROOT / "hosted" / "budget_gateway" / "cohost.py")
    readme = (ROOT / "README.md").read_text()
    # Onboarding now precedes agent distribution. Facts must remain present regardless of
    # section order, line wrapping or emphasis.
    text = " ".join(readme.replace("**", "").split())
    defaults = svc.Settings(pay_to="0x" + "0" * 40)
    assert f"${defaults.price_usd} per delivered page" in text
    assert f"{cohost.READ_PREFIX}/v1/page" in text
    assert f"within {defaults.recovery_s // 60} minutes" in text


def test_product_surfaces_state_live_prices_allowances_and_structured_offers():
    import json
    import re

    svc = _load("web_read_service_site", ROOT / "hosted" / "web_read" / "service.py")
    hosted = _load("budget_gateway_service_site", ROOT / "hosted" / "budget_gateway" / "service.py")
    page = (ROOT / "docs" / "index.html").read_text()
    text = " ".join(page.split())
    price = svc.Settings(pay_to="0x" + "0" * 40).price_usd
    free_runs = hosted.Settings.__dataclass_fields__["free_runs_per_month"].default

    assert f"${price} per delivered page" in text
    # Hosted's allowance belongs on its own product page; it is not free Web Read credit.
    hosted_page = (ROOT / "docs" / "hosted" / "index.html").read_text()
    assert f"{free_runs} runs a month free" in " ".join(hosted_page.split())
    product = (ROOT / "docs" / "web-read" / "index.html").read_text()
    ld = json.loads(
        re.search(r'<script type="application/ld\+json">(.*?)</script>', product, re.S)[1]
    )
    (web_read,) = [g for g in ld["@graph"] if g["name"] == "Inferrail Web Read"]
    one, bundle = web_read["offers"]
    assert one["price"] == price and one["includesObject"]["amountOfThisGood"] == 1
    assert (bundle["price"], bundle["includesObject"]["amountOfThisGood"]) == ("1.00", 1000)
