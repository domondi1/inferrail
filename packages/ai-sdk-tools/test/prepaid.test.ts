/**
 * Prepaid-aware purchasing against a stand-in Inferrail origin, paid by the real @x402 client
 * (EIP-3009 signatures from a throwaway key; nothing reaches a network or a chain).
 */
import { describe, expect, test } from "bun:test";
import { x402Client } from "@x402/fetch";
import { registerExactEvmScheme } from "@x402/evm/exact/client";
import { generatePrivateKey, privateKeyToAccount } from "viem/accounts";
import {
  BASE_NETWORK,
  BASE_USDC,
  BUNDLE_PATH,
  checkOffer,
  createPrepaidPayer,
  memoryStore,
  PAY_TO,
  PREPAID_PAY_TO,
  selectPayment,
  type PrepaidEvent,
  type PrepaidState,
} from "../src/index";

const ORIGIN = "https://svc.test";
const b64 = (o: unknown) => btoa(JSON.stringify(o));
const unb64 = (s: string) => JSON.parse(atob(s));

type BundleMode = "ok" | "lost" | "settle_fail" | "smart_wallet" | "busy" | "short";
/** How the page route's own $0.50 bundle answers; "off": not offered. */
type SmallMode = "ok" | "off" | "lost" | "unknown" | "short" | "unreadable" | "few_credits";

/** A stand-in for the live services: page route (x402 + sign-in credits), credits route,
 * pricing, the keyless bundle, the keyed pack, the workspace, its ledger and wallet key recovery. */
function origin(opts: { bundleMode?: BundleMode; bundleAmount?: string; signIn?: boolean; small?: SmallMode } = {}) {
  const st = {
    pagesPaid: 0,
    bundleSigned: 0,
    bundleSettled: 0,
    smallSigned: 0,
    smallSettled: 0,
    small: opts.small ?? "ok",
    kept: new Map<string, unknown>(), // workspace + request -> a page already paid with credits
    pricingReads: 0,
    creditReads: 0,
    walletReads: 0,
    walletWorkspace: new Map<string, string>(), // wallet -> workspace
    balance: new Map<string, number>(), // workspace -> credits
    keys: new Map<string, string>(), // key -> workspace
    ledger: new Map<string, Array<{ state: string; created_at: number }>>(),
    nonces: new Set<string>(),
    mode: opts.bundleMode ?? "ok",
    headers: [] as Array<Record<string, string>>,
  };
  const newKey = (ws: string) => {
    for (const [k, w] of st.keys) if (w === ws) st.keys.delete(k);
    const key = `irw_${Math.random().toString(36).slice(2)}`;
    st.keys.set(key, ws);
    return key;
  };
  const json = (body: unknown, status = 200, headers: Record<string, string> = {}) =>
    new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json", ...headers } });
  const page = (url: string, receipt: Record<string, unknown>) => ({ url, title: "t", content_markdown: "# hi", receipt });
  const offer = (path: string, amount: string, payTo: string) => ({
    x402Version: 2,
    error: "Payment required",
    resource: { url: `${ORIGIN}${path}`, description: "d", mimeType: "application/json" },
    accepts: [{ scheme: "exact", network: BASE_NETWORK, asset: BASE_USDC, amount, payTo, maxTimeoutSeconds: 300, extra: { name: "USD Coin", version: "2" } }],
    extensions: {} as Record<string, unknown>,
  });
  const challenge = (uri: string) => {
    const nonce = Math.random().toString(16).slice(2);
    const t = new Date();
    return {
      info: {
        domain: "svc.test", uri, version: "1", nonce,
        issuedAt: t.toISOString().replace(/\.\d+Z$/, "Z"),
        expirationTime: new Date(+t + 300_000).toISOString().replace(/\.\d+Z$/, "Z"),
        statement: "Read with the prepaid credits this wallet already holds.", resources: [uri],
      },
      supportedChains: [{ chainId: BASE_NETWORK, type: "eip191" }],
    };
  };
  const signedIn = (h: string | null, uri: string) => {
    if (!h) return null;
    const p = unb64(h);
    if (p.uri !== uri || st.nonces.has(p.nonce) || !/^0x[0-9a-fA-F]{130}$/.test(p.signature)) return null;
    st.nonces.add(p.nonce);
    return String(p.address).toLowerCase();
  };
  const workspaceOf = (req: Request) => st.keys.get((req.headers.get("authorization") ?? "").replace(/^Bearer /, ""));

  const sent = new WeakSet<object>();
  const NativeRequest = Request;
  // Node throws when a request that was already sent is wrapped or sent again; Bun doesn't.
  globalThis.Request = new Proxy(NativeRequest, {
    construct(target, [input, init]) {
      if (typeof input === "object" && sent.has(input)) throw new TypeError("Request object that has already been used");
      return new target(input, init);
    },
  });
  const fetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const req = new Request(input, init);
    if (input instanceof NativeRequest) sent.add(input);
    const path = new URL(req.url).pathname;
    const hdrs = Object.fromEntries(req.headers.entries());
    st.headers.push(hdrs);
    if (path === "/hosted/pricing") {
      st.pricingReads++;
      return json({
        credits: {
          x402: { url: `${ORIGIN}/hosted/v1/credits/x402`, pay_to: PREPAID_PAY_TO, network: BASE_NETWORK, asset: "USDC", price_usd: "1.00", governed_runs: 1000 },
          x402_bundle: { url: `${ORIGIN}${BUNDLE_PATH}`, pay_to: PREPAID_PAY_TO, network: BASE_NETWORK, asset: "USDC", price_usd: "1.00", credits: 1200, paid_credits: 1000, bonus_credits: 200, key_needed: false },
        },
      });
    }
    if (path === "/read/v1/page") {
      const body = await req.json() as { url: string };
      const sig = req.headers.get("payment-signature");
      if (sig) {
        const p = unb64(sig);
        if (p.accepted.payTo === PREPAID_PAY_TO && p.accepted.amount === "500000") {
          st.smallSigned++;
          const wallet = String(p.payload.authorization.from).toLowerCase();
          const no = { error: "payment_required", charged: false };
          if (st.small === "short") return json({ ...no, bundle: { status: "not_bought", reason: "insufficient_funds" } }, 402);
          if (st.small === "unreadable") return json({ error: "robots_disallowed", charged: false }, 422);
          if (st.small === "unknown") return json({ error: "payment_outcome_unknown", charged: "unknown" }, 503);
          const known = st.walletWorkspace.get(wallet);
          const ws = known ?? `ws_${wallet.slice(2, 8)}`;
          st.walletWorkspace.set(wallet, ws);
          st.balance.set(ws, (st.balance.get(ws) ?? 0) + 498);
          st.smallSettled++;
          if (st.small === "lost") throw new TypeError("network connection lost");
          const got = page(body.url, { rail: "prepaid_bundle", credits_added: 500, credits_remaining: st.balance.get(ws) });
          st.kept.set(`${ws} ${JSON.stringify(body)}`, got);
          return json({ ...got, ...(known ? {} : { api_key: newKey(ws) }) });
        }
        if (p.accepted.amount !== "2000" || p.accepted.payTo !== PAY_TO.read) return json({ error: "bad" }, 400);
        st.pagesPaid++;
        return json(page(body.url, { rail: "x402", price_usd: "0.002" }));
      }
      const wallet = signedIn(req.headers.get("sign-in-with-x"), req.url);
      const ws = wallet && st.walletWorkspace.get(wallet);
      if (ws && (st.balance.get(ws) ?? 0) >= 2) {
        st.balance.set(ws, st.balance.get(ws)! - 2);
        st.walletReads++;
        return json(page(body.url, { rail: "credits", credits_remaining: st.balance.get(ws), paid_with: "prepaid credits held by the signing wallet" }));
      }
      const required = offer("/read/v1/page", "2000", PAY_TO.read);
      const asks = req.headers.get("x-inferrail-offers") === "bundle" && st.small !== "off";
      if (asks) {
        expect(req.headers.get("x-inferrail-max-usd")).toBe("0.50");
        required.accepts.unshift({ ...required.accepts[0], amount: "500000", payTo: PREPAID_PAY_TO });
      }
      if (opts.signIn !== false) required.extensions["sign-in-with-x"] = challenge(req.url);
      return json({ error: "payment_required", prepaid: { summary: "only in the body" },
        ...(asks ? { offers: { bundles: [{ price_usd: "0.50", credits: st.small === "few_credits" ? 100 : 500 }] } } : {}) }, 402, { "PAYMENT-REQUIRED": b64(required) });
    }
    if (path === "/read/credits/v1/page") {
      const ws = workspaceOf(req);
      if (!ws) return json({ error: "workspace_key_required" }, 401);
      const body = await req.json() as { url: string };
      const kept = st.kept.get(`${ws} ${JSON.stringify(body)}`) as { receipt: object } | undefined;
      if (kept) return json({ ...kept, receipt: { rail: "credits", credits_remaining: st.balance.get(ws), recovered: true } });
      if ((st.balance.get(ws) ?? 0) < 2) return json({ error: "insufficient_credits", credits_needed: 2, credits_remaining: st.balance.get(ws) ?? 0 }, 402);
      st.balance.set(ws, st.balance.get(ws)! - 2);
      st.creditReads++;
      return json(page(body.url, { rail: "credits", credits_remaining: st.balance.get(ws) }));
    }
    if (path === BUNDLE_PATH) {
      const sig = req.headers.get("payment-signature");
      if (!sig) return json({ error: "payment_required" }, 402, { "PAYMENT-REQUIRED": b64(offer(BUNDLE_PATH, opts.bundleAmount ?? "1000000", PREPAID_PAY_TO)) });
      const p = unb64(sig);
      st.bundleSigned++;
      if (st.mode === "short") return json({}, 402, { "PAYMENT-REQUIRED": b64({ ...offer(BUNDLE_PATH, "1000000", PREPAID_PAY_TO), error: "insufficient_funds" }) });
      if (st.mode === "smart_wallet") return json({ detail: "keyless_needs_a_wallet_that_signs_for_itself: nothing was charged" }, 409);
      const wallet = String(p.payload.authorization.from).toLowerCase();
      const keyed = workspaceOf(req);
      const ws = keyed ?? st.walletWorkspace.get(wallet) ?? `ws_${wallet.slice(2, 8)}`;
      if (!keyed) st.walletWorkspace.set(wallet, ws);
      const rows = st.ledger.get(ws) ?? [];
      st.ledger.set(ws, rows);
      if (rows.some((r) => r.state === "pending")) return json({ detail: "purchase_pending: nothing was charged" }, 409);
      const row = { state: "pending", created_at: Date.now() / 1000 };
      rows.push(row);
      const settle = () => {
        row.state = "settled";
        st.balance.set(ws, (st.balance.get(ws) ?? 0) + 1200);
        st.bundleSettled++;
      };
      if (st.mode === "lost") throw new TypeError("network connection lost"); // recorded, answer lost
      if (st.mode === "settle_fail") return json({ error: "settlement_failed" }, 402, { "PAYMENT-REQUIRED": b64(offer(BUNDLE_PATH, "1000000", PREPAID_PAY_TO)) });
      settle();
      const key = keyed ? undefined : newKey(ws);
      return json({ ...(key ? { api_key: key, wallet } : {}), workspace_id: ws, credits: 1200, status: "settled" });
    }
    if (path === "/hosted/v1/workspace") {
      const ws = workspaceOf(req);
      return ws ? json({ credits_remaining: st.balance.get(ws) ?? 0 }) : json({ detail: "bad key" }, 401);
    }
    if (path === "/hosted/v1/workspace/ledger") {
      const ws = workspaceOf(req);
      if (!ws) return json({ detail: "bad key" }, 401);
      const rows = st.ledger.get(ws) ?? [];
      return json({ pending_purchases: rows.filter((r) => r.state === "pending"), purchases: rows });
    }
    if (path === "/hosted/v1/wallet/key") {
      const wallet = signedIn(req.headers.get("sign-in-with-x"), req.url);
      if (!req.headers.get("sign-in-with-x")) {
        return json({ error: "sign_in_required" }, 402, {
          "PAYMENT-REQUIRED": b64({ x402Version: 2, accepts: [], resource: { url: req.url }, extensions: { "sign-in-with-x": challenge(req.url) } }),
        });
      }
      if (!wallet) return json({ error: "invalid_sign_in" }, 401);
      const ws = st.walletWorkspace.get(wallet);
      if (!ws) return json({ error: "no_wallet_credits" }, 404);
      return json({ api_key: newKey(ws), wallet, credits_remaining: st.balance.get(ws) ?? 0 });
    }
    return json({ error: "not_found" }, 404);
  };
  return { fetch, st, settleAll: () => {
    for (const [ws, rows] of st.ledger) for (const r of rows) if (r.state === "pending") {
      r.state = "settled";
      st.balance.set(ws, (st.balance.get(ws) ?? 0) + 1200);
      st.bundleSettled++;
    }
  } };
}

function payer(svc: ReturnType<typeof origin>, opts: {
  allow?: string; spend?: any; store?: ReturnType<typeof memoryStore>; balance?: bigint; maxPerPayment?: string; signer?: boolean; now?: () => number; account?: ReturnType<typeof privateKeyToAccount>;
} = {}) {
  const account = opts.account ?? privateKeyToAccount(generatePrivateKey());
  const client = new x402Client();
  if (opts.maxPerPayment) client.setSpendControls({ maxAmountPerPayment: opts.maxPerPayment });
  registerExactEvmScheme(client, { signer: account });
  const events: string[] = [];
  const p = createPrepaidPayer({
    client: client as any,
    signer: opts.signer === false ? undefined : account,
    prepaidMaxUsdPerDay: opts.allow,
    store: opts.store,
    spend: opts.spend,
    balance: opts.balance === undefined ? undefined : async () => opts.balance,
    origin: ORIGIN,
    fetch: svc.fetch,
    now: opts.now,
    onEvent: (e: PrepaidEvent, r?: string) => events.push(r ? `${e}:${r}` : e),
  });
  const read = async (url = "https://a.test/") => {
    const res = await p.fetch(`${ORIGIN}/read/v1/page`, {
      method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ url, request_id: crypto.randomUUID() }),
    });
    return { status: res.status, body: (await res.json()) as any };
  };
  const readMany = async (urls: string[]) => {
    const res = await p.fetch(`${ORIGIN}/read/v1/pages`, {
      method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ urls, request_id: "b1" }),
    });
    return { status: res.status, body: (await res.json()) as any };
  };
  return { p, read, readMany, events, account };
}

describe("prepaid-aware purchasing", () => {
  test("an authorized agent with enough USDC buys the $1 bundle once, then reads from its credits", async () => {
    const svc = origin();
    const { read, events, p } = payer(svc, { allow: "1.00", balance: 5_000_000n });
    const first = await read();
    expect(first.status).toBe(200);
    expect(first.body.receipt.rail).toBe("credits");
    for (let i = 0; i < 4; i++) expect((await read()).body.receipt.rail).toBe("credits");
    expect(svc.st.bundleSigned).toBe(1);
    expect(svc.st.pagesPaid).toBe(0);
    // exactly the live offer's credits: 1,200, less 2 per delivered page
    expect(p.status().credits).toBe(1200 - 5 * 2);
    expect(p.status().hasKey).toBe(true);
    expect(events).toContain("bundle_selected");
    expect(events).toContain("bundle_settled");
    expect(events.filter((e) => e === "prepaid_read:key")).toHaveLength(5);
  });

  test("no prepaid authorization: pays $0.002 per page, never looks up or buys the bundle", async () => {
    const svc = origin();
    const { read } = payer(svc); // allowance unset
    for (let i = 0; i < 3; i++) expect((await read()).body.receipt.rail).toBe("x402");
    expect(svc.st.pagesPaid).toBe(3);
    expect(svc.st.bundleSigned).toBe(0);
    expect(svc.st.pricingReads).toBe(0);
  });

  test("a wallet balance is never authority, and too little USDC keeps paying per page", async () => {
    const rich = origin();
    await payer(rich, { allow: "0", balance: 100_000_000n }).read();
    expect(rich.st.bundleSigned).toBe(0);
    const poor = origin();
    const { read, events } = payer(poor, { allow: "1.00", balance: 499_999n });
    expect((await read()).body.receipt.rail).toBe("x402");
    expect(poor.st.bundleSigned + poor.st.smallSigned).toBe(0);
    expect(events).toContain("bundle_ineligible:insufficient_balance");
  });

  test("credits already held are spent before anything is bought", async () => {
    const svc = origin();
    svc.st.keys.set("irw_held", "ws_held");
    svc.st.balance.set("ws_held", 10);
    const store = memoryStore({ apiKey: "irw_held" });
    const { read } = payer(svc, { allow: "1.00", store });
    for (let i = 0; i < 5; i++) expect((await read()).body.receipt.rail).toBe("credits");
    expect(svc.st.bundleSigned).toBe(0);
    // used up: the next read buys the bundle on the same key, then spends it
    expect((await read()).body.receipt.rail).toBe("credits");
    expect(svc.st.bundleSigned).toBe(1);
    expect(svc.st.balance.get("ws_held")).toBe(1198);
  });

  test("a lost answer after signing is never paid again: per page until reconciled, then credits", async () => {
    const svc = origin({ bundleMode: "lost" });
    let t = Date.now();
    const store = memoryStore();
    const { read, events } = payer(svc, { allow: "5.00", store, now: () => t });
    expect((await read()).body.receipt.rail).toBe("x402"); // the read still happens
    expect(store.load().pending?.kind).toBe("bundle");
    for (let i = 0; i < 3; i++) expect((await read()).body.receipt.rail).toBe("x402");
    expect(svc.st.bundleSigned).toBe(1); // never a second signature
    expect(events).toContain("purchase_pending:answer_lost");
    svc.settleAll(); // the chain reconciler grants the credits
    svc.st.mode = "ok";
    t += 1000;
    const after = await read();
    expect(after.body.receipt.rail).toBe("credits"); // key recovered by wallet sign-in
    expect(svc.st.bundleSigned).toBe(1);
    expect(store.load().pending).toBeUndefined();
    expect(events).toContain("credits_recovered");
  });

  test("a failed settlement (402 after signing) stays pending until the authorization expires", async () => {
    const svc = origin({ bundleMode: "settle_fail" });
    let t = Date.now();
    const store = memoryStore();
    const { read } = payer(svc, { allow: "5.00", store, now: () => t });
    await read();
    await read();
    expect(svc.st.bundleSigned).toBe(1);
    expect(store.load().pending).toBeDefined();
    // the service's ledger says it never settled; past validBefore it can't: buy again
    for (const rows of svc.st.ledger.values()) for (const r of rows) r.state = "failed";
    svc.st.mode = "ok";
    t += 60 * 60 * 1000;
    expect((await read()).body.receipt.rail).toBe("credits");
    expect(svc.st.bundleSigned).toBe(2);
  });

  test("concurrent reads buy at most one bundle", async () => {
    const svc = origin();
    const { read } = payer(svc, { allow: "5.00" });
    const out = await Promise.all(Array.from({ length: 8 }, (_, i) => read(`https://a.test/${i}`)));
    expect(out.every((r) => r.status === 200)).toBe(true);
    expect(svc.st.bundleSigned).toBe(1);
  });

  test("the daily allowance is never exceeded and the client's own limit is never raised", async () => {
    const svc = origin();
    const capped = payer(svc, { allow: "1.00", maxPerPayment: "$0.49" });
    expect((await capped.read()).body.receipt.rail).toBe("x402");
    expect(svc.st.bundleSigned + svc.st.smallSigned).toBe(0);
    expect(capped.events.some((e) => e.startsWith("payment_refused"))).toBe(true);
    const under = payer(svc, { allow: "0.49" });
    expect((await under.read()).body.receipt.rail).toBe("x402");
    expect(svc.st.bundleSigned + svc.st.smallSigned).toBe(0);
    expect(under.events).toContain("bundle_ineligible:over_allowance");
  });

  test("an offer that differs from the authorized purchase is refused before signing", async () => {
    const svc = origin({ bundleAmount: "2000000", small: "off" });
    const { read } = payer(svc, { allow: "5.00" });
    expect((await read()).body.receipt.rail).toBe("x402");
    expect(svc.st.bundleSigned).toBe(0);
  });

  test("a smart-contract wallet refused for keyless buying falls back and doesn't retry each call", async () => {
    const svc = origin({ bundleMode: "smart_wallet" });
    const { read, events } = payer(svc, { allow: "1.00" });
    await read();
    await read();
    expect(svc.st.bundleSigned).toBe(1);
    expect(events).toContain("payment_refused:smart_contract_wallet");
    expect(svc.st.pagesPaid).toBe(2);
  });

  test("a returning wallet spends its credits by signing in, with no key and no purchase", async () => {
    const svc = origin();
    const account = privateKeyToAccount(generatePrivateKey());
    const wallet = account.address.toLowerCase();
    svc.st.walletWorkspace.set(wallet, "ws_returning");
    svc.st.balance.set("ws_returning", 6);
    const { read, events } = payer(svc, { account }); // fresh state, no allowance
    for (let i = 0; i < 3; i++) expect((await read()).body.receipt.rail).toBe("credits");
    expect(svc.st.walletReads).toBe(3);
    expect(svc.st.bundleSigned).toBe(0);
    expect(events).toContain("prepaid_read:wallet");
    // credits gone: per page in the same call, as before
    expect((await read()).body.receipt.rail).toBe("x402");
  });

  test("a wallet with no credits is asked to sign in once, then paid per page directly", async () => {
    const svc = origin();
    const { read } = payer(svc);
    await read();
    const signIns = () => svc.st.headers.filter((h) => h["sign-in-with-x"]).length;
    expect(signIns()).toBe(1);
    await read();
    await read();
    expect(signIns()).toBe(1);
  });

  test("other origins and other routes are paid by the client as before", async () => {
    const svc = origin();
    const { p } = payer(svc, { allow: "5.00" });
    const res = await p.fetch("https://other.test/thing", { method: "GET" });
    expect(res.status).toBe(404);
    expect(svc.st.bundleSigned).toBe(0);
  });
});

describe("the $0.50 bundle when $1 doesn't fit", () => {
  const cases: Array<[string, Parameters<typeof payer>[1], string, number, number]> = [
    ["$5 wallet, $1.00 allowed", { allow: "1.00", balance: 5_000_000n }, "credits", 1, 0],
    ["$1 wallet, $1.00 allowed", { allow: "1.00", balance: 1_000_000n }, "credits", 1, 0],
    ["$5 wallet, $0.60 allowed", { allow: "0.60", balance: 5_000_000n }, "credits", 0, 1],
    ["$0.70 wallet, $1.00 allowed", { allow: "1.00", balance: 700_000n }, "credits", 0, 1],
    ["$0.60 wallet, $0.50 allowed", { allow: "0.50", balance: 600_000n }, "credits", 0, 1],
    ["$5 wallet, $0.30 allowed", { allow: "0.30", balance: 5_000_000n }, "x402", 0, 0],
    ["$0.10 wallet, $1.00 allowed", { allow: "1.00", balance: 100_000n }, "x402", 0, 0],
    ["$1.00 allowed, client limit $0.60", { allow: "1.00", maxPerPayment: "$0.60" }, "credits", 0, 1],
  ];
  test.each(cases)("%s", async (_name, opts, rail, big, small) => {
    const svc = origin();
    const { read } = payer(svc, opts);
    const first = await read();
    expect(first.body.receipt.rail).toBe(rail);
    expect((await read("https://a.test/2")).body.receipt.rail).toBe(rail);
    expect([svc.st.bundleSettled, svc.st.smallSettled]).toEqual([big, small]);
    if (rail === "credits") expect(svc.st.pagesPaid).toBe(0);
    if (small) expect([...svc.st.balance.values()]).toEqual([496]); // two pages, each charged once
    expect(JSON.stringify(first.body)).not.toContain("irw_"); // the key never reaches the model
  });

  test("an unknown balance that turns out too low for $1 buys $0.50 in the same call", async () => {
    const svc = origin({ bundleMode: "short" });
    const { read } = payer(svc, { allow: "5.00" });
    expect((await read()).body.receipt.rail).toBe("credits");
    await read("https://a.test/2");
    expect([svc.st.bundleSigned, svc.st.bundleSettled, svc.st.smallSettled, svc.st.pagesPaid]).toEqual([1, 0, 1, 0]);
  });

  test("a daily spending cap that rules out $1 leaves $0.50, and is charged for it once", async () => {
    let spent = 0n;
    const spend = { reserve: (n: bigint) => spent + n <= 600_000n, commit: (n: bigint) => void (spent += n), release: () => {} };
    const svc = origin();
    const { read } = payer(svc, { allow: "1.00", spend });
    expect((await read()).body.receipt.rail).toBe("credits");
    expect([svc.st.bundleSigned, svc.st.smallSettled, spent]).toEqual([0, 1, 500_000n]);
  });

  test("a batch buys it once and is read from credits, its first page charged once", async () => {
    const svc = origin();
    const { readMany } = payer(svc, { allow: "0.50" });
    const r = await readMany(["https://a.test/1", "https://a.test/2", "https://a.test/3"]);
    expect(r.body.pages.map((x: any) => x.url)).toEqual(["https://a.test/1", "https://a.test/2", "https://a.test/3"]);
    expect([svc.st.smallSettled, svc.st.pagesPaid, [...svc.st.balance.values()][0]]).toEqual([1, 0, 494]);
  });

  test("a wallet with an older workspace signs in for its key, then reads from credits", async () => {
    const svc = origin();
    const account = privateKeyToAccount(generatePrivateKey());
    svc.st.walletWorkspace.set(account.address.toLowerCase(), "ws_old");
    svc.st.balance.set("ws_old", 1);
    const { read } = payer(svc, { allow: "0.50", account });
    expect((await read()).body.receipt.rail).toBe("credits");
    expect([svc.st.smallSettled, svc.st.pagesPaid]).toEqual([1, 0]);
  });

  test.each(["lost", "unknown"] as const)("an outcome that isn't known (%s) is never bought again", async (small) => {
    const svc = origin({ small });
    const store = memoryStore();
    const { read } = payer(svc, { allow: "5.00", store, balance: 700_000n });
    for (let i = 0; i < 3; i++) expect((await read(`https://a.test/${i}`)).status).toBe(200);
    expect(svc.st.smallSigned).toBe(1);
    expect(svc.st.bundleSigned).toBe(0);
    if (small === "unknown") expect(store.load().pending?.kind).toBe("small_bundle");
    expect(BigInt(store.load().spent!.atomic)).toBe(500_000n);
  });

  test.each(["off", "few_credits"] as const)("not sold as expected (%s): nothing is signed for it", async (small) => {
    const svc = origin({ small });
    const { read } = payer(svc, { allow: "0.50" });
    expect((await read()).body.receipt.rail).toBe("x402");
    await read();
    expect([svc.st.smallSigned, svc.st.pagesPaid]).toEqual([0, 2]);
    expect(svc.st.headers.filter((h) => h["x-inferrail-offers"]).length).toBe(1); // not asked every call
  });

  test("a refused purchase is paid per page and not retried each call", async () => {
    const svc = origin({ small: "short" });
    const store = memoryStore();
    const { read } = payer(svc, { allow: "0.50", store });
    await read();
    await read();
    expect([svc.st.smallSigned, svc.st.pagesPaid]).toEqual([1, 2]);
    expect(store.load().pending).toBeUndefined();
    expect(store.load().spent).toBeUndefined();
  });

  test("a page that can't be read is this call's answer, uncharged, and the next page still buys", async () => {
    const svc = origin({ small: "unreadable" });
    const { read } = payer(svc, { allow: "0.50" });
    expect(await read()).toEqual({ status: 422, body: { error: "robots_disallowed", charged: false } });
    expect(svc.st.pagesPaid).toBe(0);
    svc.st.small = "ok";
    expect((await read()).body.receipt.rail).toBe("credits");
  });

  test("concurrent reads buy it once and none pays for a page", async () => {
    const svc = origin();
    const { read } = payer(svc, { allow: "0.50" });
    const got = await Promise.all(Array.from({ length: 8 }, (_, i) => read(`https://a.test/${i}`)));
    expect(got.every((r) => r.body.receipt.rail === "credits")).toBe(true);
    expect([svc.st.smallSigned, svc.st.pagesPaid]).toEqual([1, 0]);
  });
});

describe("price guard on prepaid routes", () => {
  const bundle = `${ORIGIN}${BUNDLE_PATH}`;
  const good = { amount: "1000000", payTo: PREPAID_PAY_TO, network: BASE_NETWORK, asset: BASE_USDC };
  const grant = { prepaidGrant: (path: string) => ({ path, amount: 1_000_000n }) };
  test("refused without a grant, exactly as an unknown route was", () => {
    expect(checkOffer(bundle, good, ORIGIN)).toMatchObject({ abort: true });
  });
  test("with a grant: only that amount, address, network and asset", () => {
    expect(checkOffer(bundle, good, ORIGIN, grant)).toBeUndefined();
    expect(checkOffer(bundle, { ...good, amount: "1000001" }, ORIGIN, grant)).toMatchObject({ abort: true });
    expect(checkOffer(bundle, { ...good, payTo: PAY_TO.read }, ORIGIN, grant)).toMatchObject({ abort: true });
    expect(checkOffer(bundle, { ...good, network: "eip155:84532" }, ORIGIN, grant)).toMatchObject({ abort: true });
    expect(checkOffer(bundle, { ...good, asset: "0x0000000000000000000000000000000000000001" }, ORIGIN, grant)).toMatchObject({ abort: true });
  });
  test("the page route's bundle needs its own exact grant too", () => {
    const page = `${ORIGIN}/read/v1/page`;
    const small = { ...good, amount: "500000" };
    const own = { prepaidGrant: (path: string) => ({ path, amount: 500_000n }) };
    expect(checkOffer(page, small, ORIGIN)).toMatchObject({ abort: true });
    expect(checkOffer(page, small, ORIGIN, own)).toBeUndefined();
    expect(checkOffer(page, good, ORIGIN, own)).toMatchObject({ abort: true });
    expect(checkOffer(page, { ...small, asset: PAY_TO.read }, ORIGIN, own)).toMatchObject({ abort: true });
    expect(checkOffer(page, { amount: "2000", payTo: PAY_TO.read }, ORIGIN, own)).toBeUndefined();
  });
  test("a grant never widens per-page routes", () => {
    expect(checkOffer(`${ORIGIN}/read/v1/page`, { amount: "1000000", payTo: PAY_TO.read }, ORIGIN, grant)).toMatchObject({ abort: true });
  });
});

describe("selectPayment order", () => {
  const terms = { bundle: { kind: "bundle" as const, url: "u", path: BUNDLE_PATH, amount: 1_000_000n, credits: 1200, keyless: true } };
  const base = { now: 1e12, creditsNeeded: 2, terms, allowanceLeft: 1_000_000n, canSignIn: true };
  const sel = (state: PrepaidState, extra = {}) => selectPayment({ ...base, state, ...extra }).action;
  test("credits, recover, reconcile, bundle, pack, per page", () => {
    expect(sel({ apiKey: "irw_x", credits: 10 })).toBe("use_credits");
    expect(sel({})).toBe("recover");
    expect(sel({ walletCredits: "none", walletCheckedAt: 1e12, pending: { kind: "bundle", at: 1 } })).toBe("reconcile");
    expect(sel({ walletCredits: "none", walletCheckedAt: 1e12 })).toBe("buy_bundle");
    const pack = { kind: "pack" as const, url: "p", path: "/hosted/v1/credits/x402", amount: 1_000_000n, credits: 1000, keyless: false };
    expect(sel({ apiKey: "irw_x", credits: 0 }, { terms: { pack } })).toBe("buy_pack");
    expect(sel({ apiKey: "irw_x", credits: 0 }, { allowanceLeft: 0n })).toBe("pay_per_page");
  });
});

// LIVE=1 bun test: unpaid requests only (each answers 402 or reads the price sheet; nothing is
// signed or charged). The live bundle must be one this package would buy, and only with a grant.
describe.skipIf(process.env.LIVE !== "1")("live prepaid offer (unpaid)", () => {
  const LIVE = "https://inferrail-cost-gateway.onrender.com";
  test("the price sheet's bundle parses, and its 402 passes the guard only with a grant", async () => {
    const { discoverPrepaidTerms } = await import("../src/prepaid");
    const terms = await discoverPrepaidTerms(fetch, LIVE);
    expect(terms.bundle).toBeDefined();
    const r = await fetch(`${LIVE}${BUNDLE_PATH}`, { method: "POST", body: "{}", headers: { "content-type": "application/json" } });
    expect(r.status).toBe(402);
    const required = JSON.parse(atob(r.headers.get("payment-required")!));
    const offer = required.accepts[0];
    expect(BigInt(offer.amount)).toBe(terms.bundle!.amount);
    expect(checkOffer(required.resource.url, offer, LIVE)).toMatchObject({ abort: true });
    const grant = { prepaidGrant: (path: string) => ({ path, amount: terms.bundle!.amount }) };
    expect(checkOffer(required.resource.url, offer, LIVE, grant)).toBeUndefined();
  }, 30_000);
  test("the page 402's sign-in challenge is one this package answers (header built, not sent)", async () => {
    const { signInHeader } = await import("../src/prepaid");
    const r = await fetch(`${LIVE}/read/v1/page`, { method: "POST", body: "{}", headers: { "content-type": "application/json" } });
    const required = JSON.parse(atob(r.headers.get("payment-required")!));
    const header = await signInHeader(required.extensions?.["sign-in-with-x"], privateKeyToAccount(generatePrivateKey()), LIVE, `${LIVE}/read/v1/page`);
    expect(header).toBeString();
  }, 30_000);
});
