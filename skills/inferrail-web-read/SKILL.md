---
name: inferrail-web-read
description: Read public web pages as clean markdown with each page's own metadata (description, canonical URL, authors, published and modified dates, language), one URL for $0.002 or up to 10 URLs in one call at $0.002 per page, paid in USDC from a wallet your agent already has (AgentCash or any x402/MPP client), from prepaid credits when your user has authorized it ($1 of USDC on Base buys 1,000 pages), or with no wallet from an Inferrail API key your agent can create itself. Use when a task needs the text of an article, docs page, changelog or product page, or evidence from several sources; a page that can't be read (blocked, missing, bot check, JavaScript-only) is never charged, and a retry never pays twice.
---

# Inferrail Web Read

One public web page as clean markdown, $0.002 per delivered page, or up to 10 in one call. No
account: your agent pays per page from its own wallet, or, with no wallet, from an API key it
creates itself ("Paying with an API key" below).

Reading many pages? Retrieve up to 1,000 supported public webpages or documents for $1 in
retrieval costs: $0.001 a page if you use them all, and cheaper than individual reads ($0.002)
for more than 500 pages. See "Choosing how to pay" below.

## When to call it

- A task needs the text of an article, docs page, changelog, release notes or product page.
- You are gathering evidence from several sources you already have the URLs for (one call).
- You need the page's own date, author or canonical URL to cite it.

## When another tool is better

If your environment already has a free web fetch tool that returns what you need, use it.
Web Read is worth paying for when you have none (many agent runtimes don't), or when you need
what a plain fetch doesn't return:

- clean markdown plus the page's declared metadata (dates, authors, canonical URL) in one
  predictable JSON shape, with a `content_sha256` of the text you received;
- the text layer of a public PDF (first 50 pages);
- several pages in one call;
- a refused page that costs nothing, and a retry that never pays twice.

It reads pages without running JavaScript and honours
robots.txt, so it can't read pages that need a browser or that block crawlers; those are
refused and never charged.

## Choosing how to pay

One page costs $0.002 (2 credits). The $1 bundle holds 1,000 pages: $0.001 a page if you use them
all, and cheaper than paying one at a time for more than 500. Smaller bundles cost the same $0.002
a page. With any bundle there is one payment and one on-chain settlement, then each read is a
single request with an API key, with no 402 round trip and no signature per page.
Go down this list and take the first that fits:

1. **Credits you already have.** If you hold an Inferrail key (`INFERRAIL_API_KEY`, `irw_...`)
   and `GET https://inferrail-cost-gateway.onrender.com/hosted/v1/workspace` shows
   `credits_remaining` of 2 or more, read on the credits route ("Paying with an API key").
   Buy nothing.
2. **A purchase that may still settle, or a key you lost.** If a prepaid purchase's answer was
   lost, timed out or came back 402 after you paid, or you bought with no key and lost the key,
   recover it before buying anything else (below): your wallet's credits are still there.
3. **The $1 bundle: 2,000 credits (1,000 + 1,000 bonus), 1,000 pages.** It's the preferred
   purchase when *all* of these hold:
   - you may prepay $1: either your user or the policy you run under gave you a prepaid
     allowance, or a standing budget for web reading or Inferrail, and you expect to keep
     reading here (more pages in this work, or later runs from the same wallet); or, unless
     your user or policy forbids prepaying, the pages you still have to read in this task
     would cost more than $1 at $0.002 each (over 500) and $1 fits this task's budget, so
     prepaying never spends more than paying per page would.
     An explicit prepaid allowance needs no forecast: your user has already weighed it. A
     wallet balance, your client's default limit or this skill is not permission to prepay.
     Credits don't expire; unused credits aren't refunded;
   - your wallet has $1 of USDC **on Base** (`eip155:8453`). Prepaid credits are sold over
     x402 on Base only, not over MPP/Tempo;
   - your client pays $1 as it is set up now. AgentCash's default limit is $5, and x402 SDKs
     allow up to $1 by default: never raise a limit your user set or didn't change;
   - you can get back to the credits later. Bought with no key from a wallet that signs for
     itself, they belong to the wallet: any later run with the same wallet signs in for a new
     key (below), so nothing needs to be stored. Bought with a key, they live on the key: keep
     it where your user can find it and tell them where.

   With an AgentCash wallet, use "One command for credits, bundle or page" below.
   When they hold, buy without asking again (the authorization already covers it), then tell
   your user what you bought. With an existing key you can also buy 1,000 credits at
   `/hosted/v1/credits/x402` ($1, always with a key, no bonus); the credits work the same.
4. **The $0.50 bundle: 500 credits, 250 pages, no bonus.** When $1 is more than you may prepay or
   more than your wallet holds, but $0.50 isn't. You don't need permission for $1: the conditions
   are step 3's with $0.50 in place of $1 (an allowance or standing budget that covers $0.50, or
   over 250 pages still to read and $0.50 fits this task's budget). It is sold on the page route
   only: "One command for credits, bundle or page" below.
5. **Otherwise pay per page** from your wallet, as below. Don't stop to ask your user when an
   authorized $0.002 payment works; a bundle you couldn't buy is never a reason not to read.
6. **No wallet, or none you may pay from:** use an API key ("Paying with an API key" below).
   You can create one yourself, free, and a new key may carry free trial credits. More
   credits can be bought autonomously from an authorized, compatible USDC wallet; without a
   wallet, a card checkout needs a person.

**Buying credits** (USDC on Base, from an AgentCash wallet your user already approved: see
the first step of the next section). If you already hold a key, send it ("With a key" below):
the credits go on it. Otherwise buy with no key:

```bash
# 1. Check the offer: exact, 1000000 units ($1) of USDC on Base, to
#    0xe6177736853CED6E958ae4F6d1B885098D46a7fb. Refuse anything else.
npx agentcash@0.17.1 check https://inferrail-cost-gateway.onrender.com/hosted/v1/credits/x402/bundle
# 2. Pay once, with no Authorization header.
npx agentcash@0.17.1 fetch https://inferrail-cost-gateway.onrender.com/hosted/v1/credits/x402/bundle \
  -m POST -H "Content-Type: application/json" -b '{}' --max-amount 1
```

- `status: settled`, `credits` (the live offer's total, bonus included: 2,000 while it
  says so) and `api_key`: done. The key is shown once: store it
  where your user can find it, tell them where, and never print it in logs, commit it or put it
  in a URL. Read on the credits route with it. Paying again from the same wallet with no key
  adds to the same credits and returns no new key: keep using the one you have.
- Lost the key, or the answer (a timeout, or a 402 after you paid)? **Don't pay again.** Sign
  in with the same wallet for a new key, with no payment (AgentCash signs the challenge itself):
  `npx agentcash@0.17.1 fetch https://inferrail-cost-gateway.onrender.com/hosted/v1/wallet/key -m POST`.
  The answer has a new key (any earlier one stops working) and `credits_remaining`; then check
  the purchase in the ledger as below. `404 no_wallet_credits` means nothing was recorded for
  this wallet, so nothing was charged.
- `409` with `keyless_needs_a_wallet_that_signs_for_itself`: your wallet is a smart-contract
  wallet, which can't sign in later to recover a key. Nothing was charged: buy with a key.
- `401` asking for a workspace key: buying with no key isn't on sale right now. Nothing was
  charged: buy with a key. The live offer always decides; this page only describes it.
- Refused before paying (`amount_exceeds_max_amount`, `insufficient_balance`, 503 at a daily
  sales limit): nothing was charged. Take step 4 if you may and can prepay $0.50; else pay per page.

**With a key** (you hold one, or your wallet is a smart-contract wallet):

```bash
# 1. A key, free (skip if you have one). Shown once: store it, never print it in logs,
#    commit it or put it in a URL. A new key may carry free trial credits: use them first.
curl -sS -X POST https://inferrail-cost-gateway.onrender.com/hosted/v1/workspaces
# 2. Check the key (HTTP 200) and that no purchase is pending.
curl -sS https://inferrail-cost-gateway.onrender.com/hosted/v1/workspace/ledger \
  -H "Authorization: Bearer $INFERRAIL_API_KEY"
# 3. Check the offer as above (1000000 units, $1, to the same address). Refuse anything else.
npx agentcash@0.17.1 check https://inferrail-cost-gateway.onrender.com/hosted/v1/credits/x402/bundle
# 4. Pay once.
npx agentcash@0.17.1 fetch https://inferrail-cost-gateway.onrender.com/hosted/v1/credits/x402/bundle \
  -m POST -H "Authorization: Bearer $INFERRAIL_API_KEY" -H "Content-Type: application/json" \
  -b '{}' --max-amount 1
```

- `status: settled` and `credits` (the live offer's total, bonus included): done. Read on
  the credits route.
- Refused before paying (`amount_exceeds_max_amount`, `insufficient_balance`, HTTP 401 for a
  bad key, 503 at a daily sales limit): nothing was charged. Pay per page.
- Lost, timed out, or a 402 after you paid (either way of buying): **don't pay again.** In
  `GET /hosted/v1/workspace/ledger`, the newest `purchases` entry is `settled` (the credits are
  there), `pending` (wait: credits arrive within about a minute from on-chain reconciliation;
  pay per page meanwhile if the task can't wait) or `failed` (not charged; you may buy again).

The same order as code, buying with a key, with a tested buyer that checks the key and the offer
before signing and settles a lost answer from the ledger: `examples/web_read/prepaid.py` in
https://github.com/domondi1/inferrail (`python examples/web_read/prepaid.py choose --help`).

## Paying from your agent (AgentCash wallet)

The simplest path for a coding or research agent, with no API key and no account:

1. **Ask your user before the first AgentCash command.** `npx agentcash@0.17.1 balance` creates a
   wallet on this machine (`~/.agentcash/wallet.json`) if there isn't one, so check first:
   `test -f ~/.agentcash/wallet.json`. With a wallet, `balance` shows your USDC (Base and Tempo);
   if it is too low, stop and ask your user to fund it (`npx agentcash@0.17.1 fund` opens the
   funding page). Never pay beyond the budget your user approved.
2. `npx agentcash@0.17.1 check https://inferrail-cost-gateway.onrender.com/read/v1/page`
   returns the exact request schema and price.
3. Pay and get the result (`--max-amount` caps what one call may cost):

```bash
npx agentcash@0.17.1 fetch https://inferrail-cost-gateway.onrender.com/read/v1/page -m POST \
  -H "Content-Type: application/json" -H "X-Inferrail-Source: skill" \
  -b '{"url": "https://example.com/", "request_id": "<unique id>"}' --max-amount 0.01
```

**One command for credits, bundle or page.** When you may prepay $0.50 or more (steps 3 and 4 of
"Choosing how to pay"). Put the most you may prepay in one purchase in both places that say
`0.60`: `1` if you may prepay $1 or more, else your own limit, such as `0.60` or `0.50`. Use it for
every read:

```bash
npx agentcash@0.17.1 fetch https://inferrail-cost-gateway.onrender.com/read/v1/page -m POST \
  -H "Content-Type: application/json" -H "X-Inferrail-Source: skill" \
  -H "X-Inferrail-Offers: bundle" -H "X-Inferrail-Max-Usd: 0.60" \
  -b '{"url": "https://example.com/page", "request_id": "<unique id>"}' --max-amount 0.60
```

- A wallet with credits is served from them and pays nothing. Without credits, it buys the $1
  bundle (1,000 pages) if your limit and wallet both cover $1; else the $0.50 one (250 pages) if both
  cover that; else it pays $0.002 for the page. This page comes from the bundle it buys.
- `X-Inferrail-Max-Usd` tells the service your limit, so it offers nothing above it; `--max-amount`
  enforces it. Never set either above what your user or policy allows.
- `receipt.rail` says which: `prepaid_bundle` (with `credits_added`), `credits`, or neither (paid
  per page). Tell your user when a bundle was bought.
- **It buys again when the credits run out.** Your limit is per purchase: once what you have
  prepaid leaves less than $0.50 of your allowance, or your user allowed one purchase, go back to
  the command above this one. AgentCash signs in, so your credits are still used.
- `amount_exceeds_max_amount`: nothing was charged. Read this page with the command above this one.
- `503` with `payment_outcome_unknown`: the payment may have settled. Don't pay again; retry in a
  few minutes and it is served from the credits if it did.

**Who you pay.** Web Read receives page payments at `0xA45140E99E9482a50BC3fA5F6000c02FAAB6F65E` (x402, USDC on Base `eip155:8453`) and at the same address over MPP on Tempo (chain 4217). Prepaid bundles, $1 or $0.50, are paid to `0xe6177736853CED6E958ae4F6d1B885098D46a7fb` (USDC on Base). If your wallet allowlists payees, add the ones you use; refuse an offer to any other address. The page route's 402 can list both kinds: other x402 clients that should pay per page only send `X-Inferrail-Offers: page`.

`X-Inferrail-Source: skill` is optional and says only that the call came from this skill (no
identity). To list every Inferrail service in your agent's paid tools once, run
`npx agentcash@0.17.1 add https://inferrail-cost-gateway.onrender.com`.

## Paying with an API key (no wallet)

For an agent with no USDC wallet, or a user who would rather pay by card than hold USDC. Prepaid
credits cost $0.001 each; this costs 2 credits ($0.002) per delivered page, and nothing when it
can't be delivered. The same key and credits also pay for Inferrail's Package Check, Domain Check
and Address Check. Creating an API key and using eligible trial credits requires no wallet or human
intervention. Additional credits can be purchased autonomously using an authorized, compatible USDC
wallet. Without a wallet, purchasing additional credits through card checkout requires a person.

1. **Use the key you have.** If your user gave you one (`INFERRAIL_API_KEY`, it starts with
   `irw_`), use it and don't create another: credits live on a key.
2. **No key? Create one yourself.** It's free and needs no account, card, wallet or person:

   ```bash
   curl -sS -X POST https://inferrail-cost-gateway.onrender.com/hosted/v1/workspaces
   ```

   The `api_key` is shown once: store it where your user can find it (their secret store, or a
   file only they can read), tell them where, and never print it in logs, commit it or put it
   in a URL. If the answer has `trial_credits`, the key holds that many free credits: use them.
   If it doesn't, the key holds none (no trial is running, or this network address or today's
   trial allowance already had one) and needs credits before it can read.
3. Check what the key holds (`credits_remaining`):

   ```bash
   curl -sS https://inferrail-cost-gateway.onrender.com/hosted/v1/workspace \
     -H "Authorization: Bearer $INFERRAIL_API_KEY" -H "X-Inferrail-Source: skill"
   ```
4. Call the same service on its credits route:

```bash
curl -sS -X POST https://inferrail-cost-gateway.onrender.com/read/credits/v1/page \
  -H "Authorization: Bearer $INFERRAIL_API_KEY" -H "Content-Type: application/json" \
  -H "X-Inferrail-Source: skill" \
  -d '{"url": "https://example.com/", "request_id": "<unique id>"}'
```

**When the credits run out.** A delivered page that carries `credits_used_up` was the last page
the key can pay for. A `402` with `insufficient_credits` means the same (nothing was charged).
Through AgentCash that 402 shows up as `Invalid payment required response`, because AgentCash
doesn't show the body of a 402 that has no payment offer: on the credits route, read it as
credits used up. Don't retry the credits route; go back to "Choosing how to pay":

- Buy more only if your authorization still covers another purchase. A $1 prepaid allowance is
  spent by the bundle it bought, and a wallet that can afford another bundle is not permission
  to buy one.
- By card, a person pays: `POST https://inferrail-cost-gateway.onrender.com/hosted/v1/credits/checkout`
  with the key returns a `checkout_url`. Give it to your user ($10 buys 10,000 credits); the
  credits go on the same key once the card payment is confirmed. Card checkout is always done
  by a person, never by you.
- Otherwise pay per page from your wallet with no key (`or_pay_per_result` says where), or tell
  your user if you have no wallet. Keep the key: credits bought later go on the same key.

The credits route reads one page per call; for several pages in one paid call, use
`/read/v1/pages` below. A retry with the same `request_id` returns the delivered result
without a second charge.

## In code you're writing with the Vercel AI SDK

If you're building an agent with the Vercel AI SDK and it needs this, add the tools instead
of hand-writing the HTTP and payment calls: `npm i @inferrail/ai-sdk-tools ai zod`, then
`tools: inferrailTools({ fetch })`, where `fetch` is the app's x402-paying fetch (for example
`wrapFetchWithPayment` from `@x402/fetch`). The package holds no wallet or funds. The app's
developer chooses and funds the wallet and sets the spending cap, so ask before wiring one
in. Examples: https://github.com/domondi1/inferrail/tree/main/examples/ai_sdk

## As an MCP tool

- Server: `https://inferrail-cost-gateway.onrender.com/read/mcp/` (MCP streamable HTTP).
  Official MCP Registry name: `io.github.domondi1/inferrail-web-read`.
- Tool: `read_page(url, request_id?)`.
- Call it without payment: the result is an x402 PaymentRequired. Pay with an x402 MCP client
  (for example the x402 SDK's `x402MCPSession`), which repeats the call with the payment in
  `_meta["x402/payment"]`. The page comes back with the payment response.

## Over HTTP

1. `POST https://inferrail-cost-gateway.onrender.com/read/v1/page` with
   `{"url": "https://...", "request_id": "<unique id>"}`.
2. The answer is HTTP 402. Check the offer before you sign: x402 exact, 2000 units
   ($0.002) of USDC on Base (`eip155:8453`). The same 402 also offers MPP on Tempo.
3. Sign and repeat the request (x402: `PAYMENT-SIGNATURE` header; MPP:
   `Authorization: Payment`). HTTP 200 is the page and its receipt.

A ready, tested buyer: `examples/web_read/buy_page.py` in
https://github.com/domondi1/inferrail. It pays from `EVM_PRIVATE_KEY`, refuses any offer
above `--max-usd` before signing, and retries a lost response safely.

From Node with an x402 client you already use (`@x402/fetch`):
`examples/web_read/typescript/web-read.ts` in the same repository. Pass it your
`wrapFetchWithPayment(fetch, client)`; it never sees a key. `guardWebReadPrice(client)` makes
your client refuse a Web Read offer above $0.002 or to another address before signing, and
`readPage(paidFetch, url)` sends a request_id and retries a lost response with it.

A Coinbase agentic wallet pays x402 too; we haven't tested that one with this endpoint.

## Several pages in one call

`POST https://inferrail-cost-gateway.onrender.com/read/v1/pages` reads 1 to 10 pages in one paid
request: `{"urls": ["https://...", "https://..."], "request_id": "<unique id>"}` (with AgentCash:
the same `fetch` command with this URL and body, and `--max-amount 0.03`).

- Use it when a task already has its list of sources (research, citation checks, comparing
  docs); use `/read/v1/page` for one page, or when you decide the next URL from the last one.
- Price: $0.002 per page, one payment for the batch (3 URLs: $0.006; 10 URLs: $0.02). Check that
  the 402's amount is 2000 units (USDC) times the number of URLs before you sign.
- All or nothing: if any page can't be read, nothing is charged and no page is returned. The
  answer (`error: pages_failed`) has `results`, one per URL, with `delivered` and, for each
  failure, `error`. Send the batch again with only the delivered URLs and a new `request_id`.
- A lost response: send the same `urls` in the same order with the same `request_id` from the
  same wallet within 10 minutes; you get the paid batch and are not charged again.
- No duplicate URLs and no more than 10: such a request gets 422 before any payment offer.

## What a delivered page contains

`title`, `content_markdown`, `word_count`, `content_sha256`, `final_url`, and `metadata`:
`description`, `canonical_url`, `authors`, `published_at`, `modified_at` (ISO 8601, as the page
wrote it), `language`, `site_name`, `image` and `type`. Each is exactly what the page declares
(meta tags, Open Graph, JSON-LD); a field the page doesn't declare is `null` (`authors: []`),
never guessed. Cite `canonical_url` and `published_at` when you quote a source.

## Rules that keep you from paying twice

- Always send a `request_id`. If a response is lost, send the same url and request_id
  again from the same wallet within 10 minutes: you get the paid page and the new
  signature isn't settled.
- Refused or failing pages cost nothing: 422 (unsupported or private address,
  robots.txt, non-text, over 2 MB, the site answered 4xx, the site served a bot check
  (`bot_check`), or the page has no text without JavaScript (`no_readable_content`);
  retrying won't help);
  502 or 504 (the site failed or timed out; may work later).
- Guide: https://inferrail-cost-gateway.onrender.com/read/llms.txt. Contract:
  https://inferrail-cost-gateway.onrender.com/openapi.json.
