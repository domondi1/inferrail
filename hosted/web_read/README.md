<!-- Commercial availability is verified independently from source. -->

Customer paths: [Web Read](https://tryinferrail.com/web-read/) ·
[API-key / wallet quickstart](https://tryinferrail.com/developers/) ·
[Dated availability inventory](https://tryinferrail.com/product-catalog.json).
The implementation below includes optional rails; only production-generated contracts and
live endpoint behavior establish their activation. AWS and extra networks are not advertised
as live. Package/Domain credit routes are verified live after the concurrent deployment.
Published SDK 0.6.1 pays Web Read, Package Check, Domain Check and Address Intelligence from credits.

# Inferrail Web Read

Read one public web page as clean markdown, paid per page with x402. Built for agents that
need a page's text to finish a task: research, citation checks, docs lookups, extraction.

- **Request:** `POST /read/v1/page` with `{"url": "https://...", "request_id": "optional"}`.
- **Result:** `title`, `content_markdown` (main text, headings, lists, links; navigation,
  footers, scripts and cookie banners removed), `word_count`, `content_sha256`, `final_url`,
  `fetched_at`, `metadata` and a `receipt` (`payment_ref`, `price_usd`, your `request_id`).
- **Metadata:** `description`, `canonical_url`, `authors`, `published_at`, `modified_at`,
  `language`, `site_name`, `image`, `type`: what the page itself declares (meta tags, Open
  Graph, JSON-LD), in a documented order of precedence (`meta.py`). Undeclared or malformed
  values are `null` (`authors: []`), never guessed. Dates are ISO 8601 as the page wrote them.
- **Price:** $0.002 per delivered page, USDC on Base (`eip155:8453`), x402 `exact`.
- **Several pages (off by default, `READ_BATCH=1`):** `POST /read/v1/pages` with
  `{"urls": [...], "request_id": "..."}` (1-10 URLs, no duplicates) returns `pages` in the
  order given, each as above. The 402 quotes N x $0.002 (x402 `exact` and MPP); it settles only
  when every page is delivered. If any page fails, nothing is charged, no content is returned,
  and `results` says which URLs failed so you can send again without them (`batch.py`).
- **Prepaid bundles in the same 402 (off by default, `READ_BUNDLE_OFFERS=listed` or `first`):**
  the `PAYMENT-REQUIRED` header also offers prepaid bundles (for example $1.00 for 1,000 pages), so
  a client can choose one there. One signed payment buys the bundle, adds the credits to the
  paying wallet and reads the page from them. `listed` keeps the page price first; `first` puts
  the bundles first; a client that doesn't take one gets the page price first on its next try.
    A wallet that signs in before it pays is shown the bundle it can afford first.
  - **To pay for one page only:** choose the $0.002 offer, set your client's spending limit, or
    send `x-inferrail-offers: page`. The JSON body of the 402 says the same under `offers`, and
    each bundle offer says in `extra.offer` how many pages it buys.
  - **To be offered the bundles first every time:** send `x-inferrail-offers: bundle`.
  - **To say the most you may pay at once:** send `x-inferrail-max-usd: 0.60`. Nothing above it is
    offered, so a wallet that holds more than its owner allows is led with the $0.50 bundle, not
    the $1 one. It authorizes nothing: keep your client's own spending limit.
  - **Two receiving addresses:** a bundle is paid to the credits address, a page to Web Read's. A
    client that allows only Web Read's address should send `x-inferrail-offers: page`.
  - **A wallet with enough credits is never charged.** Sign any x402 offer as usual: the signature
    shows whose credits to use, and the payment is not submitted. (MPP payments don't use credits.)
  - A bundle payment that can't be taken charges nothing, and the answer offers the page price.
  - **To stop offering bundles after some were sold, use `READ_BUNDLE_OFFERS=redeem`, not `off`.**
    The 402 is the page price only, and wallets that hold credits still use them by signing as
    usual. With `off` they need a sign-in or their key, so an ordinary client would pay again.
  - Needs `BG_X402_BUNDLE_KEYLESS=1`, `READ_CREDITS=1` and `READ_SIWX_CREDITS=accept` or `on`.
    `BG_X402_SMALL_BUNDLE_PRICE_USD=0.50` adds a second, smaller bundle (500 credits, no bonus).
    `BG_X402_STARTER_BUNDLES_USD=0.10,0.02` (default none) adds still smaller ones at the same
    $0.001 a credit, for clients whose limit per payment is a few cents.
    `READ_BUNDLE_ORDER=0.01,0.10,1.00,0.50` (default largest first) puts the bundles in another
    order, with `READ_BUNDLE_OFFERS=first` only. It must name each one on sale once. A client that sends `x-inferrail-offers: bundle`
    still gets the largest first.
    `READ_BUNDLE_PROBE=page` (default `listed`) answers a price check (an empty or invalid
    request, or the documented example address) with the page price alone, for catalogs that take
    the dearest offer as the price; the JSON body still lists the bundles. With
    `READ_BUNDLE_OFFERS=first` only.
    Preflight checks the resulting offers (`bundle_offers.py`).
- **You pay only for a delivered page.** The payment settles after the page has been fetched
  and converted. Refusals return an error and nothing is charged:
  - 422 (retrying the same URL won't help): `unsupported_url`, `non_public_address`,
    `dns_failed`, `disallowed_by_robots_txt`, `unsupported_content_type`, `too_large` (over
    2 MB), `too_many_redirects`, `no_readable_content` (the page has no text without running
    JavaScript), `bot_check` (the site served a known bot-check page: Amazon, Cloudflare,
    DataDome or HUMAN), and `upstream_status` when the site answered 4xx (missing,
    gone, forbidden; `detail` is its status);
  - 502 (may succeed later): `upstream_status` when the site answered 5xx, 408 or 429, and
    `fetch_failed` (connection or TLS);
  - 504: `timeout` (15 s).

## How an agent buys a page

1. `POST /read/v1/page` with the JSON body. The response is HTTP 402 with a `PAYMENT-REQUIRED`
   header (x402 v2).
2. Sign it with the agent's wallet and repeat the same request with `PAYMENT-SIGNATURE`.
3. HTTP 200 means delivered and paid. Any other status means not charged.

**A retry never pays twice.** If the response is lost (timeout, dropped connection, crashed
process), send the same `url` and `request_id` again from the same wallet within 10 minutes. Most
x402 clients will sign a new payment when they do; Web Read checks that signature locally, returns
the page you already paid for (with the original `receipt` and `"recovered": true`, header
`x-inferrail-recovered: 1`), and never submits the new payment. A request that arrives while the
first one is still settling waits for it. A different `request_id`, a different URL or a different
wallet is a new read.

**Also payable with MPP on Tempo** when the operator turns it on (`READ_MPP_CHAIN_ID`). The same
402 carries a `WWW-Authenticate: Payment` challenge next to x402's `PAYMENT-REQUIRED`; an MPP
client repeats the request with `Authorization: Payment <credential>`. The signed transfer is
validated first and **broadcast only after the page is delivered**, so the promise is the same
on both rails. (A client that broadcasts the transfer itself and sends only its hash has already
paid; if that page can't be delivered the response says `"refund": "owed"`.) Used transaction
hashes are kept in `mpp_replay.sqlite3` in `READ_DATA_DIR`, so one transfer buys one page even
across restarts.

With AgentCash: `npx agentcash fetch <origin>/read/v1/page -m POST -b '{"url":"https://..."}'`.
The operation is listed in the origin's `/openapi.json` with its price and schemas, and
`GET /read/llms.txt` has the same instructions in plain text.

## How pages are fetched

Directly from the public web, with no third-party data supplier:
- the user agent identifies Inferrail Web Read, and robots.txt is honored (a 5xx or unreachable
  robots.txt means disallowed, per RFC 9309);
- only http(s) on ports 80/443, and every hop must resolve to public addresses (private,
  loopback, link-local and cloud-metadata addresses are refused, and the connected peer is
  re-checked before any body is read);
- no logins, cookies or paywall workarounds; text content types only.

The ledger keeps the URL, sizes, a content hash and the payment reference. The delivered page
itself is kept only for the recovery window (10 minutes by default) so the paying wallet can get
it back; it is deleted when the next request arrives after the window ends.

## Running it (operators)

It mounts at `/read` on the shared host (`hosted/budget_gateway/cohost.py`) only when
`READ_PAY_TO` is set. A configuration error is logged, Web Read stays unmounted, and Hosted
and the trial keep serving.

| Variable | Meaning |
|---|---|
| `READ_PAY_TO` | Receiving address. Must differ from Hosted's (`BG_X402_PAY_TO`) and Search's (`SEARCH_PAY_TO`). |
| `READ_NETWORK` | Defaults to Hosted's network. `eip155:8453` also needs `READ_MAINNET_APPROVED=1`. |
| `READ_PRICE_USD` | Default `0.002`; allowed range 0.001–1. |
| `READ_DATA_DIR` | Default: `web-read` next to `BG_DATA_DIR` (the persistent disk). |
| `READ_MPP_CHAIN_ID` | Unset (MPP off) by default. `42431` = Tempo testnet, `4217` = Tempo mainnet (also needs `READ_MPP_MAINNET_APPROVED=1`). Payments go to `READ_PAY_TO` on Tempo. |
| `READ_ALLOW_GET` | Unset (off) by default. `1` also sells `GET <route>?url=...&request_id=...`, for clients and catalog probes that use GET. Same price, payment checks, recovery and refusals as POST. Page responses are `Cache-Control: no-store`. Query strings can reach access logs, so the agent notes recommend POST for URLs that carry secrets. |
| `READ_ICON_URL` | Defaults to `https://tryinferrail.com/favicon-192x192.png`. The service icon in the x402 offer (`resource.iconUrl`), shown by discovery indexes such as the CDP Bazaar. Must be an absolute https URL to a PNG, JPEG, WebP or GIF (not SVG); set it empty to send no icon. |
| `READ_X402_EXTRA_NETWORKS` | Unset (off) by default. Other x402 networks to accept next to `READ_NETWORK`, each with its own receiving address: `network=payTo,network=payTo`. Supported: `eip155:137` (Polygon USDC) and `solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp` / `solana:EtWTRABZaYq6iMfeYKouRu166VU2xqa1` (Solana mainnet / devnet USDC). The 402 then offers one option per network at the same price; payments are verified and settled by the facilitator, keyed in the ledger per payer and payment (EVM: EIP-3009 nonce; Solana: transaction message hash), and a retry from the same wallet is answered without a second charge on every network. Solana needs the SDK's `svm` extra (`x402[svm]`, with `solana==0.39.0`), which the production requirements don't install yet. |
| `READ_X402_EXTRA_MAINNET_APPROVED` | Required (`1`) for any mainnet entry in `READ_X402_EXTRA_NETWORKS`, separately from `READ_MAINNET_APPROVED`. The pre-deploy check also needs `--expect-read-extra network=payTo` for each extra network and stops the deploy if an address differs or the facilitator doesn't support `exact` on that network. |
| `READ_MCP` | Unset (off) by default. `1` also sells the page as a paid MCP tool, `read_page(url, request_id?)`, at `<prefix>/mcp/` (MCP streamable HTTP, stateless, JSON responses). Payment is x402's MCP transport: an unpaid call returns the x402 PaymentRequired (same networks, receiving addresses and price as the HTTP route); an x402 MCP client pays in `_meta["x402/payment"]`. The tool settles only after a delivered page (a refused or failed page cancels the payment), records into the same ledger and events, and never delivers or settles one payment twice. Tested with the official MCP Python SDK client and x402's `x402MCPSession`. A client that connects with an Inferrail key (`Authorization: Bearer irw_...` or `x-api-key`) uses that key's credits instead, on hosts that mount the credits route. It never falls back to a payment: a wrong, disabled or empty key gets an error and no x402 offer, also when the header is written slightly wrong (no `Bearer`, quotes). A call that carries an x402 payment uses that payment, with or without a key. |
| `PUBLIC_EXTRA_HOSTS` | Empty by default. Other hostnames that reach this service, separated by commas (`api.example.com`). The paid MCP tools then answer on them too; without it they refuse any host but the main one. A malformed entry is logged and left out, and the pre-deploy check stops on it. Offers keep the main address. Applies to every product on the host. |
| `READ_RECOVERY_S` | Default `600`; 0–3600. How long a paid page can be recovered without paying again. `0` turns recovery off and keeps no page content. |

The facilitator is the same CDP configuration Hosted uses. The pre-deploy check
(`preflight.py --expect-read-pay-to <address>`) builds Web Read and stops the deploy if it
wouldn't mount. `GET /read/v1/operator/stats` (with `BG_OPERATOR_TOKEN`) reports settled reads,
distinct and repeat payers, revenue, refusals by reason, and a `funnel`: unsigned 402s (price
checks), requests carrying a payment, rejected payments, recoveries and settled reads, each split
by client family taken from the User-Agent (for example `x402scan`, `agentcash`, `python`). No
IPs, URLs or bodies are recorded in it.

## AWS Marketplace Agentic Commerce (off by default)

Web Read can also be sold to agents that pay through Amazon Bedrock AgentCore payments: the
charge lands on the buyer's AWS bill, and the buyer needs no account or credential from us. It is
served at `<mount prefix>/aws/v1/page` (on the hosted origin: `/read/aws/v1/page`) with x402's
`exact` scheme on network `aws:base`, using AWS's seller SDK (`fiat-extension-for-x402`).
The USDC (Base) and MPP (Tempo) routes are unchanged.

AWS takes the payment when it issues the buyer's payment token, before the page is delivered. So
that a page which can't be read is still never charged, an unpaid request is read first: an
unreadable page gets its usual free refusal and no quote at all; a readable one gets a signed
quote and is held for 10 minutes for the paid retry. Each payment is used once (its `payment_id`
is stored), and a retry with the same payment returns the stored result. A paid request that
can't be delivered is answered `502` with `"refund_due": true` and recorded for a refund.

To turn it on, list an Agentic Commerce product in AWS Marketplace with the endpoint URL and the
JWKS URL below, then set:

| Variable | Value |
|---|---|
| `READ_AWS_PRODUCT_ID` | the product ID, `prod-...` |
| `READ_AWS_APPROVED` | `1` (required; selling here is a deliberate step) |
| `READ_AWS_QUOTE_KEY_PEM` or `READ_AWS_QUOTE_KEY_FILE` | the private quote-signing key, PEM |
| `READ_AWS_KEY_ID` | its key ID (default `inferrail-quote-1`) |

Create the key with
`openssl ecparam -name secp384r1 -genkey -noout | openssl pkcs8 -topk8 -nocrypt -out quote-key.pem`
and keep it in the host's secret store, never in the repository. The public key is served at
`<mount prefix>/aws/.well-known/jwks.json` (register the base, `https://<host>/read/aws`, as the
JWKS URL). A configuration error leaves only this rail off and is logged.
