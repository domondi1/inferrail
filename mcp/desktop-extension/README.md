# Inferrail Web Read: Claude Desktop extension (`.mcpb`)

A one-click Claude Desktop extension for the local MCP server in
[`@inferrail/ai-sdk-tools`](../../packages/ai-sdk-tools/README.md) (`inferrail-mcp`). Claude
Desktop asks for two settings when you install it:

- **Wallet private key:** marked `sensitive`, so Claude Desktop keeps it in the OS keychain, not
  in a config file. Use a separate wallet that holds only a little USDC on Base. Leave it empty
  to try the tools without paying.
- **Daily budget (USD):** default 0.10. A call that would pass it is refused before anything is
  signed.
- **Prepaid Web Read credits (USD per day):** default 0, which never buys anything prepaid. With a
  wallet key and a value of at least 0.50 (and a daily budget at least 0.01 higher), the extension may
  buy a Web Read bundle from the wallet, at most that much a day: $1 (2,000 credits, 1,000 pages), or
  $0.50 (500 credits, 250 pages) when $1 doesn't fit. Credits the
  wallet already holds are always used first; otherwise each page is paid at $0.002.

Each delivered result costs $0.002. A page that can't be read, a failed check or a refused call
costs nothing.

## Build

```bash
bash build.sh   # -> inferrail-web-read-<version>.mcpb
```

The script installs the **published** `@inferrail/ai-sdk-tools@<manifest version>` from npm,
checks the installed version, then runs `mcpb validate` and `mcpb pack` (`@anthropic-ai/mcpb`
2.1.2). The bundle therefore runs exactly what `npx -y @inferrail/ai-sdk-tools` runs. Bump
`version` in `manifest.json` with each package release.

## Checked (0.6.1)

- Built by `build.sh` from the published `@inferrail/ai-sdk-tools@0.6.1`; `mcpb validate` passes;
  the release asset's SHA-256 matches the build.
- Unpacked and started the way Claude Desktop starts it: no keys starts in not-paid mode and lists 5
  tools; allowance 0 can buy nothing prepaid; allowance 0.50 with a budget of 0.51 logs that prepaid
  credits are authorized; a malformed allowance stops startup.

## Checked (0.6.0)

- Built by `build.sh` from the published `@inferrail/ai-sdk-tools@0.6.0`; `mcpb validate` passes;
  13.5 MB.
- Unpacked and started the way Claude Desktop starts it: no keys starts in not-paid mode and lists 5
  tools; allowance 0 can buy nothing prepaid; allowance 0.50 with a budget of 0.51 logs that prepaid
  credits are authorized; a malformed allowance stops startup.

## Checked (0.5.0)

- Built by `build.sh` from the published `@inferrail/ai-sdk-tools@0.5.0`; `mcpb validate` passes;
  13.4 MB.
- Unpacked and started the way Claude Desktop starts it, with only the manifest's env:
  - No keys: starts in not-paid mode and lists 5 tools.
  - Wallet key, prepaid allowance 0 (the default): pays per result under the daily budget; nothing
    prepaid can be bought.
  - Wallet key, allowance 1 and budget 1: logs that prepaid credits are authorized up to $1 a day.
  - A malformed allowance stops startup instead of being read as 0.

## Checked (0.2.1)

- `mcpb validate`: the manifest is valid. `mcpb pack`: 12.3 MB.
- Unpacked and started the way Claude Desktop starts it (`node <dir>/node_modules/@inferrail/ai-sdk-tools/dist/mcp.js`
  with only the manifest's env):
  - Paying mode: x402 and viem load from the bundle, and `tools/list` returns 4 tools.
  - A call over the daily budget answers `daily_budget` before signing.
  - With an empty key (the user left it blank), the server starts in not-paid mode.
