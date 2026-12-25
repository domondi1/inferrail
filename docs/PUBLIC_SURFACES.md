# Public product change checklist

Production-generated contracts remain authoritative for activated services and rails.
[product-catalog.json](product-catalog.json) is a dated inventory of verified public facts,
not a runtime feature flag or an assumption that every merged capability is deployed.
Commercial activation and developer-preview maturity are separate fields.

For a change to an endpoint, price, payment path, guarantee or installable release:

1. Verify the deployed endpoint with an unpaid request and inspect generated OpenAPI, service
   `llms.txt` and pricing. Do not purchase or consume balances to validate marketing copy.
2. Check actual npm/PyPI/Registry versions and Desktop release assets. Source versions are
   insufficient. Coordinate with release work already in progress.
3. Update the inventory's evidence/date and availability; then review the homepage/product
   page, pricing, developer onboarding, README, both `llms.txt` files, affected skill/plugin
   descriptions and production discovery generation. Preserve disabled-rail conditions.
4. Run `python scripts/check_public_surfaces.py` and the applicable service/metadata tests.
   With network access, run `python scripts/check_public_surfaces.py --live`. Investigate
   mismatches rather than automatically enabling a product or changing a price.
5. Review the rendered pages at mobile/tablet/desktop widths. Check the unpaid first request,
   CTA destinations, copy buttons, keyboard navigation and error instructions.
6. Review the full public diff and run `bash scripts/check_no_internal_content.sh` before push.
   Recheck production availability before release; do not merge or deploy unreviewed claims.

The offline validator runs in CI. It checks local links/anchors, image alternatives, headings,
canonical URLs, inventory evidence and essential payment/discovery consistency. It deliberately
does not depend on live services or assert that static documentation proves deployment.
The optional live mode sends no credentials and cannot authorize a purchase.

## Verification: 2026-12-25

- Released: npm `@inferrail/ai-sdk-tools` 0.6.1 (trusted publishing with provenance; a clean install
  from npm checked signatures, the integrity of the built tarball and the MCP server), MCP Registry
  entries 1.2.6 for Web Read (listing npm 0.6.1), Robust Read and Address Intelligence, and Desktop
  extension 0.6.1, built from npm 0.6.1. The Claude Code plugin (1.4.14) starts npm 0.6.1. PyPI
  stays 0.4.18. 0.6.1 changes wording only: the $1 bundle's terms, 2,000 credits (1,000 pages).
- Web Read's own 402 (`/read/v1/page`) offers prepaid bundles next to the page: $1 (2,000 credits,
  1,000 pages) and $0.50 (500 credits, 250 pages), then $0.002 for one page. `x-inferrail-offers: page`
  asks for the page price only; `x-inferrail-max-usd` offers nothing above the stated amount.
- Wallet mode (since 0.6.0) uses held credits first, then buys the $1 bundle, or the $0.50 one when $1
  doesn't fit, only under an explicit prepaid allowance (default 0); otherwise $0.002 per page. No
  purchase was made for this check.

## Verification: 2026-12-15

- Released: npm `@inferrail/ai-sdk-tools` 0.5.0 (trusted publishing with provenance; the
  workflow's clean install checked integrity, signatures, the tools and the MCP server), MCP
  Registry entries 1.2.4 for Web Read (listing npm 0.5.0), Robust Read and Address Intelligence
  (all three latest), and Desktop extension 0.5.0, built from npm 0.5.0. PyPI stays 0.4.18.
- 0.5.0 wallet mode uses Web Read credits the wallet already holds first, and buys the $1 bundle
  only under an explicit prepaid allowance (`INFERRAIL_PREPAID_MAX_USD_PER_DAY`, default 0);
  otherwise it pays $0.002 per page. The Desktop extension exposes that allowance as a setting
  with default 0.
- Web Read's per-page offer is unchanged ($0.002 on Base, same recipient); its description
  now ends with the bundle's terms ("Or prepay $1 for 600 pages."). No purchase was made.

## Verification: 2026-12-14

- Bundle bonus live: `POST /hosted/v1/credits/x402/bundle` is the same one x402 offer of $1.00 on
  Base; its terms are 1,200 credits (1,000 + 200 bonus, 600 Web Read pages), as live Hosted
  pricing states (`credits.x402_bundle`: credits 1200, paid_credits 1000, bonus_credits 200).
- Web Read's per-page 402 (`/read/v1/page`) carries a `sign-in-with-x` offer next to the
  unchanged $0.002 x402 offer: a wallet holding prepaid credits signs in and reads from them.
- Unchanged: the $1/1,000 USDC pack (no bonus); Web Read page and batch $0.002. No purchase was
  made.

## Verification: 2026-12-10

- Keyless bundle live: the unpaid 402 of `POST /hosted/v1/credits/x402/bundle` is the same one
  x402 offer of $1.00 (1,000 credits) on Base, and its description now says no key is needed
  from a wallet that signs for itself (smart-contract wallets send a key).
- `POST /hosted/v1/wallet/key` answers 402 with a sign-in-with-x challenge and no payment offer
  (`accepts: []`); a sign-in for another domain or URI, an expired, replayed or wrongly signed
  one, and one from a wallet that bought nothing are all refused, none returns a key.
- Unchanged in the same probe: the $1 pack; Web Read $0.002 (x402 plus two Tempo MPP
  challenges); Robust Read $0.009; Package Check, Domain Check, Finder $0.002; Address
  Intelligence $0.01; Web Read credits route 401. No purchase was made.

## Verification: 2026-12-09

- Optional USDC bundle live: `POST /hosted/v1/credits/x402/bundle` answers 402 with one x402
  offer of $1.00 (1,000 credits) on Base, its own resource URL and Bazaar metadata. Listed in
  live Hosted pricing (`credits.x402_bundle`). No bundle purchase was made.
- Unchanged in the same probe: the $1/1,000 USDC pack; Web Read page $0.002 and batch
  $0.002/page (x402 plus two Tempo MPP challenges of 2000); Robust Read $0.009; Package Check,
  Domain Check, Finder $0.002; Address Intelligence $0.01; Web Read credits route 401 with
  2 credits/page; MCP servers 1.2.3.

## Verification baseline: 2026-11-28

- Web Read: live 402 Base/Tempo challenge and 401 API-key route, 2 credits/$0.002.
- Card: live Hosted pricing lists $10/10,000 credits; USDC $1/1,000 credits. No paid checkout
  was completed; Stripe fulfillment was not independently exercised in this workstream.
- Package Check, Domain Check, Finder: live wallet 402s, $0.002/result.
- Package/Domain credits: merged in #260; fresh probes after the concurrent deployment
  return 401 workspace_key_required, 2 credits/$0.002. Both native HTTP paths are live.
  Published npm 0.4.0 pays Web Read, Package Check, Domain Check and Address Intelligence in credit mode.
- npm 0.4.0, PyPI 0.4.18, MCP Registry entries 1.2.3 and Desktop 0.4.0 are published.
  The Desktop asset contains SDK 0.4.0.
- Ten public Apify listings expose pay-per-event prices. No Actor run was purchased.
- AWS route 404; extra networks, Dify marketplace release and current third-party directory
  indexing are unverified. Browser start page #262 merged and its GET page is live.
- Existing team affiliations are individual background statements, not endorsements; their
  independent credential verification is outside these API/registry checks. The prior physical
  office address is omitted rather than republished without verification. Email contact remains.
