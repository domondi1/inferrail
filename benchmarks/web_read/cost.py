"""What reading pages as Markdown costs at published list prices, without a subscription.

    python3 benchmarks/web_read/cost.py
    python3 benchmarks/web_read/cost.py --pages 5000 --pdfs 200 --pdf-pages 30

Arithmetic over prices.json (dated, with sources). It calls no provider and says nothing about
extraction quality. Usage is priced at the unit rate; a purchase minimum is shown, not added. A
provider's free monthly pages are applied to web pages first.
"""

from __future__ import annotations

import argparse
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

PRICES = Path(__file__).with_name("prices.json")


def cost(offer: dict[str, Any], pages: int, pdfs: int = 0, pdf_pages: int = 0) -> Decimal | None:
    """USD for `pages` web pages and `pdfs` documents of `pdf_pages` pages; None if unpublished.

    For PDFs, a per-PDF-page price counts only those pages, not the base charge as well, so the
    result is a lower bound for such a provider."""
    unit = Decimal(offer["page_usd"])
    billed = max(0, pages - int(offer.get("free_pages_month", 0)))
    total = unit * billed
    if pdfs:
        if offer["pdf_page_usd"] is None:
            return None
        per_page = Decimal(offer["pdf_page_usd"])
        total += pdfs * (per_page * pdf_pages if per_page else unit)
    return total


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pages", type=int, default=5000)
    parser.add_argument("--pdfs", type=int, default=0)
    parser.add_argument("--pdf-pages", type=int, default=20)
    args = parser.parse_args()
    data = json.loads(PRICES.read_text())
    print(f"List prices checked {data['checked']}")
    for offer in data["offers"]:
        usd = cost(offer, args.pages, args.pdfs, args.pdf_pages)
        shown = "not published" if usd is None else f"${usd:,.2f}"
        minimum = offer["minimum_usd"]
        print(f"{offer['name']:<38} {shown:>14}   minimum purchase "
              + (f"${minimum}" if minimum else "not stated"))  # fmt: skip


if __name__ == "__main__":
    main()
