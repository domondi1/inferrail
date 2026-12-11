---
name: inferrail-address-check
description: Look up a Base address's historical x402 payment profile (role, payments sent and received, counterparties, repeat buying, concentration and measured transaction patterns, with evidence) for $0.01 per delivered profile, paid from a wallet your agent already has (AgentCash or any MPP or x402 client) or, with no wallet, from an Inferrail API key it can create itself. Use before paying, selling to or relying on an agent's wallet you don't know, to see whether a seller's address has real repeat buyers, or to research who is active in machine payments; an address with too few observed payments is answered free. Data runs 7 to 14 days behind; not a credit, security or sanctions verdict.
---

# Inferrail Address Check

One call returns what has been observed about a Base address in x402 machine payments: whether
it mostly receives or pays, how much it moved, how many distinct counterparties it has, whether
buyers come back, how concentrated its activity is, and any measured transaction patterns, each
with its size, the rule that matched and an ordinary explanation it doesn't rule out. It costs
$0.01. You pay only for a delivered profile, and a retry with the same `request_id` never pays
twice.

## When to call it

- Before your agent pays a wallet it doesn't know, or accepts one as a customer: has this
  address taken part in x402 payments before, and in what role?
- When choosing between paid services: does a seller's receiving address have many distinct
  payers who come back, or a few payers moving money in circles?
- When researching the machine economy: who the active buyers and sellers are, and how their
  activity is spread.

## When another tool is better

- **Raw transfers:** a block explorer such as Basescan is free and shows every transfer of an
  address right now. Address Check is worth paying for when you want x402 payments separated
  from everything else, counted, grouped by counterparty and checked for patterns, in one
  structured answer.
- **Fresh activity:** profiles are built from snapshots that run 7 to 14 days behind. Anything
  newer isn't in them.
- **Compliance:** this is not a sanctions, fraud, credit or security screening. Use a dedicated
  screening service for those decisions.

First, the free index (`GET https://inferrail-cost-gateway.onrender.com/intel/v1/index`) shows
the whole market's activity, if that is all you need.

## Paying from your agent (AgentCash wallet)

The steps are the same as for the other Inferrail skills. We haven't paid this endpoint with
AgentCash ourselves yet, so check the price in step 2 before you pay.

1. **Ask your user before the first AgentCash command.** `npx agentcash@0.17.1 balance` creates a
   wallet on this machine (`~/.agentcash/wallet.json`) if there isn't one, so check first:
   `test -f ~/.agentcash/wallet.json`. With a wallet, `balance` shows your USDC (Base and Tempo);
   if it is too low, stop and ask your user to fund it (`npx agentcash@0.17.1 fund` opens the
   funding page). Never pay beyond the budget your user approved.
2. `npx agentcash@0.17.1 check https://inferrail-cost-gateway.onrender.com/intel/v1/address`
   returns the exact request schema and price.
3. Pay and get the result (`--max-amount` caps what one call may cost):

```bash
npx agentcash@0.17.1 fetch https://inferrail-cost-gateway.onrender.com/intel/v1/address -m POST \
  -H "Content-Type: application/json" -H "X-Inferrail-Source: skill" \
  -b '{"address": "0x...", "chain": "base", "request_id": "<unique id>"}' --max-amount 0.02
```

**Who you pay.** Address Check receives payments at `0xC5141Ac1370C96937746E1ea7913e2788B4D6b80` (x402, USDC on Base `eip155:8453`) and at `0xA45140E99E9482a50BC3fA5F6000c02FAAB6F65E` over MPP on Tempo (chain 4217), Inferrail's shared Tempo address. If your wallet allowlists payees, add the one for the rail you use; refuse an offer to any other address.

`X-Inferrail-Source: skill` is optional and says only that the call came from this skill (no
identity).

## Paying with an API key (no wallet)

For an agent with no USDC wallet, or a user who would rather pay by card than hold USDC. Prepaid
credits cost $0.001 each; this costs 10 credits ($0.01) per delivered profile, and nothing when
there is no profile to deliver. The same key and credits also pay for Inferrail's Web Read, Package
Check and Domain Check. Creating an API key and using eligible trial credits requires no wallet or
human intervention. Additional credits can be purchased autonomously using an authorized, compatible
USDC wallet. Without a wallet, purchasing additional credits through card checkout requires a
person.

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
   trial allowance already had one) and needs credits before it can get a profile.
3. Call the same service on its credits route:

```bash
curl -sS -X POST https://inferrail-cost-gateway.onrender.com/intel/credits/v1/address \
  -H "Authorization: Bearer $INFERRAIL_API_KEY" -H "Content-Type: application/json" \
  -H "X-Inferrail-Source: skill" \
  -d '{"address": "0x...", "chain": "base", "request_id": "<unique id>"}'
```

A `402` with `insufficient_credits` means the key's credits are used up (nothing was charged).
Buy more only if your user authorized it:

- By card, a person pays: `POST https://inferrail-cost-gateway.onrender.com/hosted/v1/credits/checkout`
  with the key returns a `checkout_url`. Give it to your user ($10 buys 10,000 credits); the
  credits go on the same key once the card payment is confirmed. Card checkout is always done
  by a person, never by you.
- From a wallet with USDC on Base: `top_up` in the 402 lists the $1 and $2 credit purchases,
  which go on the same key. Otherwise pay per call from your wallet as above.
- With neither, stop and tell your user. Keep the key: credits bought later go on it.

A retry with the same `request_id` returns the delivered result without a second charge.

## How to call it

`POST https://inferrail-cost-gateway.onrender.com/intel/v1/address` with

```json
{"address": "0x...", "chain": "base", "request_id": "<unique id>"}
```

`chain` is optional (`base` is the default). The same profile is also an MCP tool,
`address_intelligence`, at https://inferrail-cost-gateway.onrender.com/intel/mcp/ (streamable
HTTP, paid with x402 in the call's `_meta`).

A Coinbase agentic wallet pays x402 too; we haven't tested that one with this endpoint.

Any x402 or MPP client works the same way: the first response is HTTP 402 with the offers
(x402 on Base, MPP on Tempo). Check that the price is 10000 units ($0.01) before you sign.

## Reading the answer

- `classification.actor_type`: `payment_recipient`, `recipient_and_payer`, `recurring_payer`,
  `occasional_payer`, `many_seller_payer`, `listed_facilitator` or `unknown`, with a
  `confidence` (`high`, `medium` or `low`) and its basis. `unknown` means too few payments,
  not a warning.
- `patterns[]`: each measured transaction pattern with its size, the rule that matched and an
  ordinary explanation it doesn't rule out. **A matched pattern is not proof of common
  ownership, intent or misconduct.**
- Settlements show that money moved, not that a service was delivered or was any good. No
  attempt is made to identify the people behind an address.

## Never charged

- 404 `not_observed` or `insufficient_evidence`: no observed x402 activity, or fewer than 3
  payments. Answered before any payment offer.
- 422: not a valid address. 503: no current snapshot loaded.

Guide: https://inferrail-cost-gateway.onrender.com/intel/llms.txt. Contract:
https://inferrail-cost-gateway.onrender.com/openapi.json.
