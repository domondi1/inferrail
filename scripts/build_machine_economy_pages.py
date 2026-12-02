"""Build the Machine Economy Index pages from a published snapshot.

    python scripts/build_machine_economy_pages.py [docs/machine-economy/data/<snapshot>/index.json]

Writes docs/machine-economy/index.html (figures rendered in the HTML, no JavaScript) and docs/machine-economy/methodology/index.html (from methodology.md). The site's header and footer are
taken from docs/checks/index.html so the pages stay consistent with the rest of the site. Uses only
the public snapshot: nothing else is read.
"""

# ruff: noqa: E501  (HTML templates read better unwrapped)
from __future__ import annotations

import html
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
OUT = DOCS / "machine-economy"
SITE = "https://tryinferrail.com/machine-economy/"


def chrome() -> tuple[str, str]:
    """(header through <main>, footer from </main>) of an existing page."""
    page = (DOCS / "checks" / "index.html").read_text()
    head_end = page.index("<body")
    body_start = page.index("<main")
    return page[page.index("<body", head_end): body_start], page[page.index("</main>"):]


def head(title: str, description: str, canonical: str, extra: str = "") -> str:
    t, d = html.escape(title), html.escape(description)
    return f"""<!DOCTYPE html>
<html lang="en">
 <head>
  <meta charset="utf-8"/>
  <meta content="width=device-width, initial-scale=1" name="viewport"/>
  <title>{t}</title>
  <meta content="{d}" name="description"/>
  <link href="{canonical}" rel="canonical"/>
  <meta content="website" property="og:type"/>
  <meta content="{t}" property="og:title"/>
  <meta content="{d}" property="og:description"/>
  <meta content="{canonical}" property="og:url"/>
  <meta content="https://tryinferrail.com/assets/evidence-preview.png" property="og:image"/>
  <meta content="summary_large_image" name="twitter:card"/>
  <link href="/favicon.ico" rel="icon"/>
  <link href="/apple-touch-icon.png" rel="apple-touch-icon"/>
  <link href="/machine-economy/llms.txt" rel="alternate" title="Agent guide to the index" type="text/plain"/>
  <link href="https://fonts.googleapis.com" rel="preconnect"/>
  <link crossorigin="" href="https://fonts.gstatic.com" rel="preconnect"/>
  <link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500&amp;family=IBM+Plex+Sans:wght@400;500;600;700&amp;family=IBM+Plex+Sans+Condensed:wght@600;700&amp;display=swap" rel="stylesheet"/>
  <link href="/site.css" rel="stylesheet"/>
  <link href="/commercial.css" rel="stylesheet"/>
{extra} </head>
"""


def usd(v: float | None, digits: int = 0) -> str:
    if v is None:
        return "n/a"
    return f"${v:,.{digits}f}"


def pct(v: float | None) -> str:
    return "n/a" if v is None else f"{100 * v:.1f}%"


SCENARIOS = {
    "as_published": "As published",
    "dominant_seller_kept": "Dominant seller kept",
    "one_time_same_amount_kept": "One-time same-amount payers kept",
    "same_pattern_kept": "Shared purchase patterns kept",
    "two_way_kept": "Two-way payments kept",
    "many_sellers_from_10": "Seller threshold at 10",
    "many_sellers_from_50": "Seller threshold at 50",
    "single_payer_sellers_removed": "Also without single-payer sellers",
    "fixed_price_sellers_removed": "Also without fixed-price high-volume sellers",
    "strictest": "Strictest combination",
}
RAILS = {"x402-base": "x402 on Base", "mpp-tempo": "MPP on Tempo"}


def _row(label: str, v: dict) -> str:
    cells = "".join(f'<td class="num">{usd(v[f])}</td>' for f in ("gross", "moderate", "conservative"))
    return f"<tr><td>{html.escape(label)}</td>{cells}</tr>"


def index_page(ix: dict) -> str:
    sid, t = ix["snapshot_id"], ix["totals"]
    low = min(v["conservative"] for v in ix["scenarios"].values())
    high = max(v["conservative"] for v in ix["scenarios"].values())
    end = ix["daily"][-1]["date"]
    desc = (f"Machine payments on x402 (Base) and MPP (Tempo), 30 days through {end}: {usd(t['gross'])} "
            f"gross, {usd(t['conservative'])} after conservative filtering ({usd(low)} to {usd(high)} "
            "across scenarios). Open data, recomputable, 7 to 14 days behind.")  # fmt: skip
    dataset = {
        "@context": "https://schema.org", "@type": "Dataset", "name": ix["name"],
        "description": desc, "url": SITE, "version": ix["methodology_version"],
        "license": "https://creativecommons.org/licenses/by/4.0/", "isAccessibleForFree": True,
        "creator": {"@type": "Organization", "name": "Inferrail", "url": "https://tryinferrail.com/"},
        "temporalCoverage": f"{ix['daily'][0]['date']}/{end}",
        "distribution": [{"@type": "DataDownload", "encodingFormat": "application/json",
                          "contentUrl": f"{SITE}data/{sid}/index.json"}],
        "measurementTechnique": SITE + "methodology/",
    }  # fmt: skip
    extra = '  <script type="application/ld+json">' + json.dumps(dataset) + "</script>\n"
    top, foot = chrome()
    scenarios = "\n".join(_row(label, ix["scenarios"][k]) for k, label in SCENARIOS.items())
    rails = "\n".join(_row(RAILS[k], v["as_published"]) for k, v in ix["by_rail"].items())
    who = "\n".join(
        f"    <p><strong>{RAILS[k]}</strong>, after the conservative filter: {p['buyer_wallets']:,} buyer wallets "
        f"({p['buyer_wallets_on_2plus_days']:,} paid on two or more days) and {p['seller_addresses']:,} seller addresses "
        f"({p['seller_addresses_at_100usd_plus']:,} received $100 or more). The top 10 buyers carry {pct(p['top_10_buyer_share'])} "
        f"of the value and the top 10 sellers receive {pct(p['top_10_seller_share'])}. Of {p['first_week_buyers']:,} wallets that "
        f"bought in the first week, {p['first_week_buyers_active_in_last_week']:,} also bought in the last.</p>"
        for k, p in ix["participants_by_rail"].items()
    )
    limits = "".join(f"<li>{html.escape(x)}</li>" for x in ix["limitations"])
    body = f"""  <main id="main">
   <section class="product-hero wrap">
    <p class="eyebrow">Open data / snapshot {sid} / methodology {ix['methodology_version']}</p>
    <h1 class="display">Open Machine Economy Index</h1>
    <p class="lede">Call-sized payments on two open machine-payment rails, and how much survives filtering. Built from public chain data with no hidden inputs, and the code published so anyone can recompute it.</p>
    <div class="button-row">
     <a class="button button-primary" href="/machine-economy/data/{sid}/index.json">Index (JSON)</a>
     <a class="button button-secondary" href="/machine-economy/methodology/">Methodology</a>
    </div>
   </section>
   <section class="section wrap" aria-labelledby="headline">
    <h2 class="section-title" id="headline">30 days through {end}</h2>
    <div class="card metrics">
     <div class="metric"><span class="metric-value">{usd(t['gross'])}</span><span class="metric-label">Gross: every counted payment</span></div>
     <div class="metric"><span class="metric-value">{usd(t['moderate'])}</span><span class="metric-label">Moderate: five measured patterns set aside</span></div>
     <div class="metric"><span class="metric-value">{usd(t['conservative'])}</span><span class="metric-label">Conservative: payers of 20+ sellers also set aside. {usd(low)} to {usd(high)} across the scenarios below</span></div>
    </div>
    <p><strong>This is not real time.</strong> Data normally runs 7 to 14 days behind. It suits trends and background checks, not decisions that depend on this week.</p>
   </section>
   <section class="section wrap" aria-labelledby="scenarios">
    <h2 class="section-title" id="scenarios">How much the judgments matter</h2>
    <p class="section-lede">The same payments under different rules. Quote the range, not one number.</p>
    <div class="table-scroll"><table class="calls-table">
     <thead><tr><th>Scenario</th><th class="num">Gross</th><th class="num">Moderate</th><th class="num">Conservative</th></tr></thead>
     <tbody>
{scenarios}
     </tbody>
    </table></div>
   </section>
   <section class="section wrap" aria-labelledby="rails">
    <h2 class="section-title" id="rails">By rail</h2>
    <div class="table-scroll"><table class="calls-table">
     <thead><tr><th>Rail</th><th class="num">Gross</th><th class="num">Moderate</th><th class="num">Conservative</th></tr></thead>
     <tbody>
{rails}
     </tbody>
    </table></div>
   </section>
   <section class="section wrap" aria-labelledby="who">
    <h2 class="section-title" id="who">Buyers and sellers</h2>
{who}
    <p>A wallet is not a customer.</p>
   </section>
   <section class="section wrap" aria-labelledby="use">
    <h2 class="section-title" id="use">Recompute and cite it</h2>
    <ul>
     <li>Aggregate cells: <a href="/machine-economy/data/{sid}/summary.json">summary.json</a>. Full recomputation runs from the chain. Steps: <a href="/machine-economy/methodology/#6-recompute-it">methodology, section 6</a>.</li>
     <li>Paper: <a href="/machine-economy/paper.md">method and first findings</a> (not peer reviewed). Agent guide: <a href="/machine-economy/llms.txt">llms.txt</a>.</li>
     <li>CC BY 4.0. Cite as: <em>{html.escape(ix['citation'])}</em></li>
    </ul>
   </section>
   <section class="section wrap" aria-labelledby="limits">
    <h2 class="section-title" id="limits">Limitations</h2>
    <ul>{limits}</ul>
   </section>
"""
    return head("Open Machine Economy Index: x402 and MPP payments, filtered | Inferrail", desc,
                SITE, extra) + top + body + foot  # fmt: skip


def md_to_html(md: str) -> str:
    """Enough Markdown for methodology.md: headings, paragraphs, lists, tables, quotes, code, links,
    bold. Kept here so the site needs no build dependency."""
    out: list[str] = []
    lines = md.splitlines()
    i = 0

    def inline(s: str) -> str:
        s = html.escape(s, quote=False)
        s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
        s = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', s)
        s = re.sub(r"(?<![\"=>])(https://[^\s<)]+)", r'<a href="\1">\1</a>', s)
        return s

    def slug(s: str) -> str:
        return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")

    while i < len(lines):
        line = lines[i]
        if line.startswith("#"):
            level = len(line) - len(line.lstrip("#"))
            text = line[level:].strip()
            n = min(level, 4)
            out.append(f'<h{n} id="{slug(text)}">{inline(text)}</h{n}>')
            i += 1
        elif line.startswith("|"):
            rows = []
            while i < len(lines) and lines[i].startswith("|"):
                rows.append([c.strip() for c in lines[i].strip("|").split("|")])
                i += 1
            head_row, body_rows = rows[0], [r for r in rows[2:]]
            out.append('<div class="table-scroll"><table class="calls-table"><thead><tr>'
                       + "".join(f"<th>{inline(c)}</th>" for c in head_row) + "</tr></thead><tbody>"
                       + "".join("<tr>" + "".join(f"<td>{inline(c)}</td>" for c in r) + "</tr>"
                                 for r in body_rows) + "</tbody></table></div>")  # fmt: skip
        elif line.startswith("- "):
            items = []
            while i < len(lines) and (lines[i].startswith("- ") or lines[i].startswith("  ")):
                if lines[i].startswith("- "):
                    items.append(lines[i][2:])
                else:
                    items[-1] += " " + lines[i].strip()
                i += 1
            out.append("<ul>" + "".join(f"<li>{inline(x)}</li>" for x in items) + "</ul>")
        elif line.startswith(">"):
            quote = []
            while i < len(lines) and lines[i].startswith(">"):
                quote.append(lines[i].lstrip("> "))
                i += 1
            out.append("<blockquote><p>" + inline(" ".join(quote)) + "</p></blockquote>")
        elif not line.strip():
            i += 1
        else:
            para = []
            while i < len(lines) and lines[i].strip() and not lines[i].startswith(("#", "|", "- ", ">")):
                para.append(lines[i])
                i += 1
            out.append("<p>" + inline(" ".join(para)) + "</p>")
    return "\n".join(out)


def methodology_page() -> str:
    md = (OUT / "methodology.md").read_text()
    top, foot = chrome()
    body = ('  <main id="main">\n   <section class="section wrap methodology">\n'
            + md_to_html(md) + "\n   </section>\n")  # fmt: skip
    return head("Machine Economy Index methodology | Inferrail",
                "How the Inferrail Open Machine Economy Index observes, attributes and filters "
                "x402 and MPP machine payments, and how address profiles are classified.",
                SITE + "methodology/") + top + body + foot  # fmt: skip


def main() -> None:
    snap = Path(sys.argv[1]) if len(sys.argv) > 1 else max((OUT / "data").glob("20*/index.json"))
    ix = json.loads(snap.read_text())
    (OUT / "index.html").write_text(index_page(ix))
    (OUT / "methodology").mkdir(exist_ok=True)
    (OUT / "methodology" / "index.html").write_text(methodology_page())
    print("wrote", OUT / "index.html", OUT / "methodology" / "index.html")


if __name__ == "__main__":
    main()
