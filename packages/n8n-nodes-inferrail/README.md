# @inferrail/n8n-nodes-inferrail

An [n8n](https://n8n.io) community node for Inferrail's pay-per-result web data tools:

| Resource | Operation | What you get | Cost |
|---|---|---|---|
| Web Page | Read | Any public web page or PDF as clean markdown, with title, description, canonical URL, authors, dates and language | 2 credits ($0.002) per delivered page |
| Package | Check | Known vulnerabilities (OSV.dev) for up to 20 package versions: advisory ids, CVEs, severity, fixed versions | 2 credits per check |
| Domain | Lookup | DNS records, SPF and DMARC policy, and registration (registrar, created and expiry dates, status) for one domain | 2 credits per lookup |
| Workspace | Get Balance | Credits left on your key | free |

You're charged only when a result is delivered. A page that can't be read (blocked, missing, bot check, JavaScript-only) or an upstream outage costs nothing. The node works as an AI Agent tool.

## Installation

In n8n, go to **Settings → Community Nodes → Install** and enter `@inferrail/n8n-nodes-inferrail`. See n8n's [community nodes guide](https://docs.n8n.io/integrations/community-nodes/installation/).

## Credentials

1. Open https://inferrail-cost-gateway.onrender.com/hosted/v1/start to create an API key (starts with `irw_`) and fund it once by card. $10 buys 10,000 credits, which is 5,000 pages.
2. In n8n, create an **Inferrail API** credential and paste the key. Leave **Base URL** as it is.
3. The credential test reads your balance and is free.

## Example

**Schedule Trigger → Inferrail (Web Page: Read) → your LLM node**: summarise a competitor's changelog every morning. Use `{{ $json.content_markdown }}` from the Inferrail output as the model's input.

## Errors

- `402 insufficient_credits`: top up the key on the start page above.
- `401`: the key is missing or wrong.
- Anything that isn't a 200 is not charged.

## Development

```bash
npm install
npm run build
npm test
npm run lint
```

## License

Apache-2.0
