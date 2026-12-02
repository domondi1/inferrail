# Measuring call-sized machine payments on x402 and MPP: method and first findings

Inferrail, December 2026. Snapshot 2026-11-26, methodology 3.0.0. Not peer reviewed. CC BY 4.0.

## Abstract

We count stablecoin payments of at most $1 on two open machine-payment rails, x402 on Base and MPP on
Tempo, for the 30 days from 2026-10-27 to 2026-11-25. We observe $125,371 gross. Setting aside five
measured transaction patterns leaves $43,917. Also setting aside payers of 20 or more sellers leaves
$38,677. That last figure runs from $20,635 to $88,964 depending on which rules are applied. One
rule, about a single seller that receives 62% of Base value, accounts for most of the upper range. The
method has no hidden inputs and can be repeated from public chain data.

## 1. Questions

1. How much call-sized payment activity is observable on these rails?
2. How much is left after setting aside patterns that often aren't ordinary repeat commerce?
3. How sensitive is the answer to those choices?

We do not ask whether buyers are AI agents. The chain does not show that.

## 2. Data

Base: USDC transfers in transactions submitted by 128 listed facilitator addresses, from AWS Public
Blockchain Data (SonarX tables). Tempo: USDC.e and pathUSD transfers carrying an MPP memo, from the
public RPC. Plain Tempo transfers are read only to detect two-way payments. No seller directory,
exclusion list or manual label is used.

Coverage check, 2026-11-24: listed facilitators submitted $3,774 of $4,010 (94%) of direct x402-style
payments of $1 or less. Collection check, same day: an earlier collection through a different route
agreed exactly, in count and value, on 8,977 of 9,001 payer-seller pairs seen by both. Where we
examined differences, they came from payments without an EIP-3009 authorization, which the earlier
route could not see, or from submitters that are not on the list.

## 3. Method

Each payer-seller pair is checked for seven measurable patterns. Moderate totals leave out pairs that
match any of five; conservative totals also leave out payers of 20 or more sellers. Each rail is
computed separately. Definitions, thresholds and an ordinary explanation for each pattern are in the
[methodology](https://tryinferrail.com/machine-economy/methodology/). The thresholds were set by
judgment after seeing the data, so we have no measured error rate.

## 4. Findings

| | Gross | Moderate | Conservative |
|---|---|---|---|
| x402 on Base | $118,517 | $39,829 | $35,658 |
| MPP on Tempo | $6,855 | $4,087 | $3,019 |
| **Total** | **$125,371** | **$43,917** | **$38,677** |

| Scenario | Conservative |
|---|---|
| As published | $38,677 |
| Dominant seller kept | $88,964 |
| One-time same-amount payers kept | $40,086 |
| Shared purchase patterns kept | $44,560 |
| Two-way payments kept | $38,999 |
| Seller threshold at 10 | $37,562 |
| Seller threshold at 50 | $40,325 |
| Also without single-payer sellers | $27,923 |
| Also without fixed-price high-volume sellers | $29,030 |
| Strictest combination | $20,635 |

**One seller matters most.** A single Base seller receives 62% of that rail's gross value. Its public
documents describe buyer incentives for part of its activity and say other calls earn none, and the
chain can't separate them. We set it apart by arithmetic, not by that reading, and we name no one.

**Concentration.** On Base, after the conservative filter, the top 10 of 10,128 buyer wallets carry
38% of the value and the top 10 of 3,323 seller addresses receive 71%. Only 37 seller addresses
received $100 or more in 30 days. On Tempo the same shares are 76% and 92%.

**Return.** On Base, 1,379 of 3,925 wallets (35%) that bought in the first seven days also bought in
the last seven. Wallets active before the window are counted as starting in it.

**Trend.** Conservative value over four consecutive weeks from 2026-10-27 was $8,000, $9,171, $7,257
and $11,254. Four weeks are too few to call a trend.

## 5. Limitations

- The data is 7 to 14 days old by the time it is published. It is historical.
- Two rails only. Other networks, larger payments, MPP sessions, and card or API-key purchases are
  absent, not zero.
- A wallet is not a customer. Self-dealing spread across many wallets can match no pattern, and real
  customers who behave alike can match several.
- A settlement is not proof of delivery or usefulness.
- Patterns describe transactions. They are not findings about ownership, coordination or intent.
- Tempo data comes from a public RPC offered as best effort.

## 6. Reproduce it

    git clone https://github.com/domondi1/inferrail && cd inferrail
    D=docs/machine-economy/data/2026-11-26
    python -m hosted.machine_intel.index build $D/summary.json | cmp - $D/index.json

`cmp` prints nothing when the files are identical. That checks the arithmetic. Collecting and
summarizing from the chain checks everything else; the steps are in section 6 of the methodology.

## 7. Related work

x402stats publishes filtered x402 figures as open data. x402watch publishes its own classification of
x402 activity across several networks and describes its method. TRM Labs, and Visa with Artemis, have
published filtered estimates of x402 volume. Scopes and filters differ, so totals are not comparable
without aligning them. We claim neither priority nor full market coverage.

## References

1. AWS Public Blockchain Data. https://registry.opendata.aws/aws-public-blockchain/
2. x402scan facilitator list (MIT). https://github.com/Merit-Systems/x402scan
3. x402stats methodology. https://x402stats.io/methodology
4. x402watch. https://github.com/printmoneylab/x402watch
5. TRM Labs, "Who's Actually Paying? Measuring AI Agent Payments Onchain".
   https://www.trmlabs.com/trm-tech-blog/whos-actually-paying-measuring-ai-agent-payments-onchain
6. Tempo JSON-RPC. https://tempo.com/developers/docs/api/rpc.md
