# Inferrail Open Machine Economy Index: methodology

Methodology version **3.0.0**. Canonical URL: https://tryinferrail.com/machine-economy/methodology/ ·
Markdown: https://tryinferrail.com/machine-economy/methodology.md · Index data: CC BY 4.0.

The index measures call-sized payments on two open machine-payment rails, and how much of that
survives filtering. It is built only from public chain data and one open facilitator list. There are
no hidden inputs: no seller directory, hand-made label, exclusion list or customer data takes part.

## 1. What is counted

| Rail | Source | A payment is |
|---|---|---|
| x402 on Base | [AWS Public Blockchain Data](https://registry.opendata.aws/aws-public-blockchain/), Base tables maintained by SonarX | A USDC transfer inside a transaction submitted by an address on the facilitator list |
| MPP on Tempo | Tempo's public RPC | A USDC.e or pathUSD transfer whose memo carries the MPP marker. The memo also identifies the service |

Both are limited to amounts above $0 and up to $1. Stablecoins are valued at par. The window is 30
full UTC days.

Counting by submitter includes x402 payments made through Permit2 contracts, which leave no
EIP-3009 authorization log. When one transaction pays through a contract, the second leg is
dropped, so the value is counted once and the contract stands in for the seller.

**Not observed:** other networks; facilitators missing from the list; larger payments; MPP sessions
(single requests are off-chain); card, API-key and prepaid-credit purchases; other tokens. Their
absence here is not evidence that they are small.

**A settlement shows that money moved.** It does not show that a service was delivered, that it was
useful, or that the buyer was an AI agent rather than a script.

## 2. How late the data is

The Base tables are published about seven days after the chain. With a weekly refresh, an index or
profile is normally 7 to 14 days behind. Nothing after `window.end` is reflected. The data suits
trend, concentration and background questions. It does not suit decisions that depend on what an
address did this week: a new wallet, a fresh incident or a sudden change will not appear yet.

## 3. Measured patterns

Each (payer, seller) pair is checked for seven patterns. Each rail is computed on its own, so leaving
one out never changes the other.

| Pattern | What is measured | It could also be |
|---|---|---|
| `self_payment` | The payer and the seller are the same address | A wallet test |
| `dominant_seller` | The seller alone receives more than 50% of the rail's gross value | A popular service |
| `one_time_same_amount` | The seller has 100 or more payers, at least 95% paid once, and at least 90% of payers made the same single payment | A launch, an onboarding step or a one-off fee |
| `two_way` | The seller also paid this payer in the window, on the same chain. Plain Tempo transfers are read for this only | A refund, or services that use each other |
| `same_pattern` | 25 or more payers of one seller share the same payment count (3 to 19) and amount; or 8 or more share a near-identical pattern at 20 or more payments (same most common amount, same number of active days, counts within about 5%) | One app that gives each user a wallet, or a fixed schedule |
| `single_payer_seller` | One wallet provides 80% or more of the seller's receipts | A service with one large customer |
| `fixed_price_seller` | 100,000 or more payments, at least 99.5% at one price | A flat-priced API with heavy use |

A payer's **seller count** is also recorded: how many distinct sellers it paid on that rail.

| Filter | What it keeps |
|---|---|
| gross | Every counted payment |
| moderate | Pairs matching none of the first five patterns |
| conservative | The same, from payers of fewer than 20 sellers |

The last two patterns are measured and reported, but the published filters don't remove them.

**These are descriptions of transactions.** They do not establish common ownership, coordination,
intent or misconduct. Nobody behind an address is identified or contacted.

## 4. Scenarios, not one number

The result depends on judgments, so every snapshot recomputes the totals with one changed at a time:
each of the main patterns kept, the seller threshold at 10 and 50, the last two patterns removed, and
the strictest combination. Quote the range when quoting the conservative figure.

**The dominant-seller rule matters most.** In the first snapshot one seller receives 62% of Base
gross value, and setting it apart more than halves the conservative figure. The rule is arithmetic:
it needs no opinion about that seller. We did read its public documents. They describe buyer
incentives for part of its activity and say other calls earn none. The chain can't separate the two,
the rule doesn't use this, and we name no one. `dominant_seller_kept` shows the result without it.

## 5. Address profiles (paid, Base only)

Profiles cover Base. Paying for one works on either rail. A profile states:

- **What the address was seen doing.** `actor_type` is one of:

| Type | Rule |
|---|---|
| `payment_recipient` | Receives at least as much as it pays |
| `recipient_and_payer` | The same, and pays 3 or more others 25% or more of what it receives |
| `many_seller_payer` | Pays 20 or more distinct sellers |
| `recurring_payer` | At least half its spend goes to sellers it paid on 3 or more days over 7 or more days |
| `occasional_payer` | Pays, with no long-running purchase relationship |
| `listed_facilitator` | On the facilitator list, with no counted payments of its own |
| `unknown` | Fewer than 3 payments |

- **Which patterns its payments match**, each with the counterparties and value matched, the share of
  that side, the rule, an ordinary explanation it doesn't rule out, and a confidence about the match
  (not the cause). A pattern never changes `actor_type`.
- **The window and the age of the data.** A snapshot older than 21 days is not sold.

An address with no observed activity, or fewer than 3 payments, is answered free. The publisher's own
addresses are not profiled.

## 6. Recompute it

The code is in https://github.com/domondi1/inferrail under `hosted/machine_intel/`. Python 3.11 or
later; `duckdb` for the Base collector only.

**The arithmetic, from the published summary** (a second, offline):

    python -m hosted.machine_intel.index build summary.json > index.json

`summary.json` holds aggregate cells: how many pairs, payments and dollars share one outcome across
all scenarios. No address, date or single payment is in it. That is the least that keeps every figure
exact.

**Everything, from the chain** (about an hour, mostly waiting on Tempo):

    python -m hosted.machine_intel.collect_base hosted/machine_intel/data/facilitators_base.json OUT DAYS
    python -m hosted.machine_intel.collect_tempo OUT DAYS
    python -m hosted.machine_intel.pairs pairs.jsonl.gz START_DATE 30 OUT
    python -m hosted.machine_intel.index summarize pairs.jsonl.gz window.json > summary.json

Or one command for the newest available window: `python -m hosted.machine_intel.refresh RAW OUT
--site SOME_EMPTY_DIRECTORY`. The same command runs weekly in this repository's public GitHub Actions
(`machine-economy-index.yml`), so each new snapshot is rebuilt in the open.

`DAYS` is the 30 dates of the window. The result should equal the published `summary.json`, and
`pairs_sha256` in it is a fingerprint of the pair rows. If a source has revised its data since, the
fingerprint will differ and the totals should still be close. Add `--chain base` to `pairs` to check
the Base rail alone.

**What the summary still reveals.** It is not a guarantee of anonymity. Some cells and pattern counts
cover very few pairs: in the first snapshot, 3 of 38 cells cover 6 pairs. Their totals can be
matched to public chain data by anyone who looks. They add nothing that the chain doesn't already show.

## 7. Known weaknesses

- A wallet is not a customer. One operator can run many wallets; one wallet can serve many users.
- The patterns make errors in both directions. Self-dealing spread over many careful wallets matches
  none. Real customers who behave alike can match several.
- Thresholds were set by judgment after seeing this data, and not fitted to labeled cases. No error
  rate is known.
- The facilitator list is maintained by others and can lag. On 2026-11-24, listed facilitators
  submitted 94% of the value of direct x402-style payments of $1 or less ($3,774 of $4,010).
- Sellers have no names or categories here.
- The publisher's own payments are not removed. They change no figure materially.

## 8. Related public measurements

x402stats, x402watch, TRM Labs, Visa with Artemis, and others measure x402 with different scopes and
filters, so headline numbers differ. This is neither the first nor the only such index. On the pages
we read, none combined MPP on Tempo with code that recomputes the published totals.

## 9. Sources and licences

- Base: AWS Public Blockchain Data. The dataset entry names this licence:
  https://github.com/aws-samples/digital-assets-examples/blob/main/LICENSE
- Facilitator list: Merit-Systems/x402scan, MIT, copied with its licence in
  `hosted/machine_intel/data/`.
- Tempo: public RPC. We found no terms restricting reuse, and no express grant either.

## Changelog

- **3.0.0:** first published version. Earlier drafts were never published.
