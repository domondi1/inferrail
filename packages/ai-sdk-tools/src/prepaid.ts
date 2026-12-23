/**
 * Prepaid-aware purchasing for Web Read: one place that decides, for every read, how it is paid.
 *
 * The order, for every call:
 *   1. credits this payer already holds (a workspace key's balance) are spent first;
 *   2. credits bought with this wallet and no key are recovered (wallet sign-in), never re-bought;
 *   3. a prepaid purchase whose settlement isn't known yet is reconciled before any other one;
 *   4. the $1 bundle is bought when the operator authorized prepaid purchases, the client can
 *      pay it within its own limits and the live offer is the one this package expects;
 *   5. the keyed $1 credit pack, when the bundle isn't offered;
 *   6. the $0.50 bundle, when $1 doesn't fit the allowance, the client's limit or the wallet;
 *   7. otherwise the page is paid per page ($0.002) exactly as before.
 *
 * What this never does:
 * - treat a wallet balance as authority: only an explicit prepaid allowance authorizes a purchase,
 *   and a balance (when known) only rules a purchase out;
 * - raise or bypass the x402 client's own spending limits, or the price guard: a prepaid route is
 *   signed only while this module grants that exact purchase (route, amount, address, network);
 * - buy again while a purchase may still settle: a signed purchase whose answer was lost or not
 *   a success is "pending" until the key's ledger, the wallet's workspace or the authorization's
 *   expiry (validBefore) says what happened;
 * - stop a read: any prepaid path that can't run falls back to the per-page payment in the same call.
 */

import {
  BASE_NETWORK,
  BASE_USDC,
  BUNDLE_PATH,
  creditsFetch,
  guardInferrailPrices,
  ORIGIN,
  PACK_PATH,
  PAGE_PATH,
  paysForCredits,
  PREPAID_PATHS,
  PREPAID_PAY_TO,
  SMALL_BUNDLE_ATOMIC,
  type Fetch,
  type GuardOptions,
  type PrepaidGrant,
} from "./core.js";

/** Credits a delivered Web Read page costs. One credit is $0.001. */
export const CREDITS_PER_PAGE = 2;
const PAGES_PATH = "/read/v1/pages";
const WALLET_KEY_PATH = "/hosted/v1/wallet/key";
const SIWX = "sign-in-with-x";
/** How long "this wallet holds no keyless credits" is believed before it's checked again. */
const WALLET_RECHECK_MS = 60 * 60 * 1000;
/** After a refusal (client limit, smart-contract wallet), how long before a purchase is retried. */
const REFUSAL_BACKOFF_MS = 6 * 60 * 60 * 1000;
/** An unsettled EIP-3009 authorization can't settle after validBefore; this margin covers clocks
 * and the chain reconciler. */
const EXPIRY_MARGIN_S = 120;
/** A pending purchase with no known validBefore is treated as possibly settling for this long. */
const PENDING_UNKNOWN_EXPIRY_S = 15 * 60;

export type PrepaidKind = "bundle" | "pack" | "small_bundle";

/** A prepaid offer as the live price sheet states it, checked against what this package trusts. */
export interface PrepaidTerms {
  kind: PrepaidKind;
  url: string;
  path: string;
  /** USDC base units (6 decimals). */
  amount: bigint;
  /** Credits the purchase grants, bonus included (the live offer's own number). */
  credits: number;
  /** Bought with no key: the answer carries a key for the paying wallet's credits. */
  keyless: boolean;
}

const usdToAtomic = (usd: unknown): bigint | null => {
  const m = /^(\d+)(?:\.(\d{1,6}))?$/.exec(String(usd ?? "").trim());
  return m ? BigInt(m[1]) * 1_000_000n + BigInt((m[2] ?? "").padEnd(6, "0")) : null;
};

/** Parse one rail of GET /hosted/pricing. Anything unexpected makes the offer unavailable. */
export function parseTerms(kind: PrepaidKind, rail: unknown, origin: string = ORIGIN): PrepaidTerms | undefined {
  if (!rail || typeof rail !== "object") return undefined;
  const r = rail as Record<string, unknown>;
  const path = kind === "bundle" ? BUNDLE_PATH : PACK_PATH;
  const amount = usdToAtomic(r.price_usd);
  const credits = Number(kind === "bundle" ? r.credits : r.governed_runs);
  if (
    r.url !== `${origin}${path}` ||
    String(r.pay_to ?? "").toLowerCase() !== PREPAID_PAY_TO.toLowerCase() ||
    r.network !== BASE_NETWORK ||
    r.asset !== "USDC" ||
    amount === null ||
    amount <= 0n ||
    !Number.isInteger(credits) ||
    // Never fewer credits than $0.001 each: an offer that would reprice a read is not used.
    BigInt(credits) * 1000n < amount
  ) {
    return undefined;
  }
  return { kind, url: `${origin}${path}`, path, amount, credits, keyless: kind === "bundle" && r.key_needed === false };
}

/** The $0.50 bundle. It is sold in the page route's own 402, where the live offer (amount, address,
 * network, asset and credits) is checked before anything is signed. */
export const smallBundle = (origin: string = ORIGIN): PrepaidTerms => ({
  kind: "small_bundle", url: `${origin}${PAGE_PATH}`, path: PAGE_PATH, amount: SMALL_BUNDLE_ATOMIC, credits: 500, keyless: true,
});

/** The live prepaid offers (GET /hosted/pricing). A failed lookup means none are offered. */
export async function discoverPrepaidTerms(
  fetchFn: Fetch,
  origin: string = ORIGIN,
): Promise<{ bundle?: PrepaidTerms; pack?: PrepaidTerms }> {
  try {
    const res = await fetchFn(`${origin}/hosted/pricing`, { headers: { accept: "application/json" } });
    if (!res.ok) return {};
    const credits = ((await res.json()) as { credits?: Record<string, unknown> }).credits ?? {};
    return { bundle: parseTerms("bundle", credits.x402_bundle, origin), pack: parseTerms("pack", credits.x402, origin) };
  } catch {
    return {};
  }
}

/** What this payer has, kept between calls (and, with a file store, between runs). */
export interface PrepaidState {
  /** A workspace key (`irw_...`) holding prepaid credits. A secret: store it like one. */
  apiKey?: string;
  /** That key's last known balance; undefined when not known. */
  credits?: number;
  /** Whether the signing wallet holds credits bought with no key (spent by wallet sign-in). */
  walletCredits?: "some" | "none";
  walletCheckedAt?: number;
  /** A signed prepaid purchase whose outcome isn't known yet. */
  pending?: { kind: PrepaidKind; at: number; validBefore?: number };
  /** Prepaid spending so far today (UTC), against the allowance. */
  spent?: { day: string; atomic: string };
  /** A $1 purchase refused for a reason that won't change soon, and until when. */
  refused?: { reason: string; until: number };
  /** The same for the $0.50 bundle: a limit that rules out $1 doesn't rule it out. */
  refusedSmall?: { reason: string; until: number };
}

export interface PrepaidStore {
  load(): PrepaidState;
  save(state: PrepaidState): void;
}

export function memoryStore(initial: PrepaidState = {}): PrepaidStore {
  let state = { ...initial };
  return { load: () => ({ ...state }), save: (s) => void (state = { ...s }) };
}

export type Action = "use_credits" | "recover" | "reconcile" | "buy_bundle" | "buy_pack" | "buy_small_bundle" | "pay_per_page";

export interface SelectionInput {
  state: PrepaidState;
  now: number;
  /** Credits this call needs if paid from credits. */
  creditsNeeded: number;
  terms: { bundle?: PrepaidTerms; pack?: PrepaidTerms; small?: PrepaidTerms };
  /** Purchases already refused for this very call. */
  tried?: readonly PrepaidKind[];
  /** Prepaid spending still authorized today (USDC base units). 0 = prepaid not authorized. */
  allowanceLeft: bigint;
  /** The wallet's USDC on Base, when the caller knows it. Never authority; only a bound. */
  balance?: bigint;
  /** A wallet that can sign in (recover keyless credits, buy with no key). */
  canSignIn: boolean;
}

export interface Selection {
  action: Action;
  /** Why: stable, payload-free codes, safe to count. */
  reason: string;
  terms?: PrepaidTerms;
}

/** Why the bundle (or pack) can't be bought right now, or null when it can. */
export function ineligibility(t: PrepaidTerms | undefined, s: SelectionInput): string | null {
  if (!t) return "not_offered";
  if (s.allowanceLeft <= 0n) return "not_authorized";
  if (s.allowanceLeft < t.amount) return "over_allowance";
  if (s.balance !== undefined && s.balance < t.amount) return "insufficient_balance";
  const refused = t.kind === "small_bundle" ? s.state.refusedSmall : s.state.refused;
  if (refused && refused.until > s.now) return refused.reason;
  if (s.tried?.includes(t.kind)) return "purchase_refused";
  if (t.kind === "small_bundle" && !s.canSignIn) return "wallet_cannot_sign_in";
  if (t.kind === "bundle" && !t.keyless && !s.state.apiKey) return "needs_key";
  if (t.kind === "bundle" && t.keyless && !s.canSignIn && !s.state.apiKey) return "wallet_cannot_sign_in";
  if (t.kind === "pack" && !s.state.apiKey) return "needs_key";
  return null;
}

/** The one purchasing order (see the module doc). Pure: the same input gives the same choice. */
export function selectPayment(s: SelectionInput): Selection {
  const st = s.state;
  if (st.apiKey && (st.credits === undefined || st.credits >= s.creditsNeeded)) {
    return { action: "use_credits", reason: "key_credits" };
  }
  const walletStale = !st.walletCheckedAt || s.now - st.walletCheckedAt > WALLET_RECHECK_MS;
  if (!st.apiKey && s.canSignIn && (st.walletCredits === "some" || walletStale) && !st.pending) {
    // Only worth a sign-in when this call would otherwise consider buying.
    if (s.allowanceLeft > 0n) return { action: "recover", reason: "wallet_credits_unknown" };
  }
  if (st.pending) return { action: "reconcile", reason: "purchase_pending" };
  const bundleWhy = ineligibility(s.terms.bundle, s);
  if (bundleWhy === null) return { action: "buy_bundle", reason: "authorized", terms: s.terms.bundle };
  const packWhy = s.terms.bundle ? "bundle_preferred" : ineligibility(s.terms.pack, s);
  if (packWhy === null) return { action: "buy_pack", reason: "bundle_unavailable", terms: s.terms.pack };
  // Credits a wallet can't sign in for would be out of its reach, at either price.
  if (bundleWhy !== "smart_contract_wallet" && s.terms.small && ineligibility(s.terms.small, s) === null) {
    return { action: "buy_small_bundle", reason: bundleWhy, terms: s.terms.small };
  }
  return { action: "pay_per_page", reason: bundleWhy };
}

/** The account that signs: a viem LocalAccount fits. */
export interface WalletSigner {
  address: `0x${string}`;
  signMessage(args: { message: string }): Promise<`0x${string}`>;
}

/** EIP-55 checksum, needed by SIWE. viem is a peer dependency already. */
async function checksum(address: string): Promise<string> {
  const { getAddress } = await import("viem");
  return getAddress(address);
}

/** Whether a 402 to a signed payment says the wallet didn't hold enough. */
function notEnoughUsdc(res: Response): boolean {
  try {
    return /^(invalid_exact_evm_)?insufficient_(funds|balance)$/.test(String(JSON.parse(atob(res.headers.get("payment-required") ?? "")).error));
  } catch {
    return false;
  }
}

function b64(text: string): string {
  return btoa(String.fromCharCode(...new TextEncoder().encode(text)));
}

/**
 * Answer a `sign-in-with-x` challenge (EIP-4361 message, EIP-191 signature) as the
 * SIGN-IN-WITH-X header value. Only for a challenge from `origin` and for `uri` on it.
 */
export async function signInHeader(
  challenge: unknown,
  signer: WalletSigner,
  origin: string,
  uri: string,
): Promise<string | null> {
  const c = challenge as { info?: Record<string, unknown>; supportedChains?: Array<{ chainId?: string; type?: string }> };
  const info = c?.info;
  if (!info) return null;
  const host = new URL(origin).host;
  if (info.domain !== host || info.uri !== uri) return null; // never sign in for anyone else
  if (!c.supportedChains?.some((x) => x.chainId === BASE_NETWORK && x.type === "eip191")) return null;
  const str = (k: string) => (typeof info[k] === "string" ? (info[k] as string) : undefined);
  const [nonce, issuedAt, version] = [str("nonce"), str("issuedAt"), str("version") ?? "1"];
  if (!nonce || !issuedAt) return null;
  const address = await checksum(signer.address);
  const resources = Array.isArray(info.resources) ? (info.resources as string[]) : undefined;
  const lines = [`${host} wants you to sign in with your Ethereum account:`, address, ""];
  if (str("statement")) lines.push(str("statement")!, "");
  lines.push(`URI: ${uri}`, `Version: ${version}`, `Chain ID: ${BASE_NETWORK.split(":")[1]}`, `Nonce: ${nonce}`, `Issued At: ${issuedAt}`);
  if (str("expirationTime")) lines.push(`Expiration Time: ${str("expirationTime")}`);
  if (resources?.length) lines.push("Resources:", ...resources.map((r) => `- ${r}`));
  const signature = await signer.signMessage({ message: lines.join("\n") });
  const payload: Record<string, unknown> = {
    domain: host, address, uri, version, chainId: BASE_NETWORK, type: "eip191", nonce, issuedAt,
    ...(str("statement") ? { statement: str("statement") } : {}),
    ...(str("expirationTime") ? { expirationTime: str("expirationTime") } : {}),
    ...(resources ? { resources } : {}),
    signature,
  };
  return b64(JSON.stringify(payload));
}

/** Funnel stages a purchaser reports (counts only: no wallet, key, URL or amount). */
export type PrepaidEvent =
  | "bundle_discovered" | "bundle_eligible" | "bundle_ineligible" | "bundle_selected"
  | "payment_attempted" | "payment_refused" | "bundle_settled" | "small_bundle_settled" | "pack_settled"
  | "purchase_pending" | "credits_recovered" | "prepaid_read" | "micropayment_fallback";

/** The x402 client surface this needs: @x402/core's x402Client. */
export interface PayingClient {
  onBeforePaymentCreation(hook: (ctx: any) => Promise<void | { abort: true; reason: string }>): unknown;
  onAfterPaymentCreation(hook: (ctx: any) => Promise<void>): unknown;
}

export interface PrepaidPayerOptions {
  /** Your x402 client (an @x402/core x402Client with your scheme registered). Its spending
   * limits are left exactly as you set them; this adds the price guard and two hooks. */
  client: PayingClient;
  /** The wallet's account, to sign in for credits it holds and to buy with no key. */
  signer?: WalletSigner;
  /** Explicit prepaid authorization: the most this may spend on prepaid credits per UTC day,
   * e.g. "1.00". Unset or "0": nothing is ever bought; existing credits are still used. */
  prepaidMaxUsdPerDay?: string;
  /** Where state (including a purchased key) is kept. Default: memory only. */
  store?: PrepaidStore;
  /** The wallet's Base USDC, if you know it cheaply. Only ever rules a purchase out. */
  balance?: () => Promise<bigint | undefined>;
  /** Also bound by another spending cap (e.g. a daily budget): reserve before a purchase. */
  spend?: { reserve(amount: bigint): boolean; commit(amount: bigint): void; release(amount: bigint): void };
  origin?: string;
  /** The underlying fetch (tests, proxies). Default: the global fetch. */
  fetch?: Fetch;
  /** Called with each funnel stage. Default: nothing. */
  onEvent?: (event: PrepaidEvent, reason?: string) => void;
  now?: () => number;
}

export interface PrepaidPayer {
  /** Pass to inferrailTools({ fetch }) or use directly: pays each Inferrail call the cheapest
   * authorized way. Calls to other origins are paid by your client as usual. */
  fetch: Fetch;
  /** The current state, without the key. */
  status(): Omit<PrepaidState, "apiKey"> & { hasKey: boolean };
  /** Settle a pending purchase now (from the ledger, the wallet or the authorization's expiry). */
  reconcile(): Promise<PrepaidState["pending"]>;
}

const today = (ms: number) => new Date(ms).toISOString().slice(0, 10);

/** Header that tells the service which path this call took (counts only; see the module doc). */
export const PREPAID_HEADER = "x-inferrail-prepaid";

/**
 * Build the prepaid-aware payer. `wrapFetchWithPayment` and `x402HTTPClient` come from
 * @x402/fetch, loaded on first use (a peer dependency, as for paying per page).
 */
export function createPrepaidPayer(options: PrepaidPayerOptions): PrepaidPayer {
  const origin = options.origin ?? ORIGIN;
  const base = options.fetch ?? fetch;
  const store = options.store ?? memoryStore();
  const now = options.now ?? Date.now;
  const sink = options.onEvent ?? (() => {});
  const lastSeen = new Map<string, number>();
  // Discovery and eligibility repeat on every call: each distinct (stage, reason) is reported at
  // most once an hour. Purchases, recoveries and fallbacks are reported every time.
  const emit = (event: PrepaidEvent, reason?: string) => {
    if (event === "bundle_discovered" || event === "bundle_eligible" || event === "bundle_ineligible") {
      const k = `${event}:${reason ?? ""}`;
      const t = (options.now ?? Date.now)();
      if ((lastSeen.get(k) ?? -Infinity) > t - 60 * 60 * 1000) return;
      lastSeen.set(k, t);
    }
    sink(event, reason);
  };
  const allowance = usdToAtomic(options.prepaidMaxUsdPerDay ?? "0") ?? 0n;
  const grants = new Map<string, bigint>();
  const signedFor = new Map<string, number | undefined>(); // prepaid path -> validBefore of the signature
  let purchasing: Promise<unknown> = Promise.resolve();
  let terms: { at: number; value: { bundle?: PrepaidTerms; pack?: PrepaidTerms } } | undefined;
  let paying: Fetch | undefined;

  const guard: GuardOptions = {
    prepaidGrant: (path): PrepaidGrant | undefined => {
      const amount = grants.get(path);
      return amount === undefined ? undefined : { path, amount };
    },
  };
  guardInferrailPrices(options.client, origin, guard);
  options.client.onAfterPaymentCreation(async (ctx) => {
    const url: string | undefined = ctx?.paymentRequired?.resource?.url;
    if (!url?.startsWith(`${origin}/`)) return;
    const path = new URL(url).pathname;
    const small = path === PAGE_PATH && paysForCredits(ctx?.selectedRequirements);
    if (!small && !PREPAID_PATHS.includes(path)) return;
    const vb = Number(ctx?.paymentPayload?.payload?.authorization?.validBefore);
    signedFor.set(path, Number.isFinite(vb) ? vb : undefined);
    // Recorded before the signed request is sent: a lost answer is then never paid again.
    const s = store.load();
    store.save({ ...s, pending: { kind: small ? "small_bundle" : path === BUNDLE_PATH ? "bundle" : "pack", at: now(), validBefore: signedFor.get(path) } });
  });

  async function payingFetch(): Promise<Fetch> {
    if (paying) return paying;
    const { wrapFetchWithPayment, x402HTTPClient } = await import("@x402/fetch");
    const http = new x402HTTPClient(options.client as any);
    http.onPaymentRequired(async ({ paymentRequired, requestUrl }) => {
      // Spend credits this wallet already holds before paying: only on this origin's page route,
      // only when the 402 offers a sign-in, and not when the wallet is known to hold none.
      if (!options.signer || requestUrl !== `${origin}${PAGE_PATH}`) return;
      const s = store.load();
      const fresh = s.walletCheckedAt && now() - s.walletCheckedAt <= WALLET_RECHECK_MS;
      if (s.walletCredits === "none" && fresh) return;
      const header = await signInHeader((paymentRequired as any).extensions?.[SIWX], options.signer, origin, requestUrl);
      return header ? { headers: { "SIGN-IN-WITH-X": header } } : undefined;
    });
    paying = wrapFetchWithPayment(base as typeof fetch, http) as Fetch;
    return paying;
  }

  async function liveTerms() {
    if (!terms || now() - terms.at > 10 * 60 * 1000) {
      terms = { at: now(), value: await discoverPrepaidTerms(base, origin) };
      if (terms.value.bundle) emit("bundle_discovered");
    }
    return terms.value;
  }

  function allowanceLeft(s: PrepaidState): bigint {
    const spent = s.spent?.day === today(now()) ? BigInt(s.spent.atomic) : 0n;
    return allowance > spent ? allowance - spent : 0n;
  }

  async function keyBalance(key: string): Promise<number | undefined> {
    try {
      const r = await base(`${origin}/hosted/v1/workspace`, { headers: { authorization: `Bearer ${key}` } });
      if (r.status === 401) return -1;
      if (!r.ok) return undefined;
      const n = Number(((await r.json()) as { credits_remaining?: unknown }).credits_remaining);
      return Number.isFinite(n) ? n : undefined;
    } catch {
      return undefined;
    }
  }

  /** Sign in with the wallet for a key to credits it bought with no key (no payment possible). */
  async function recover(): Promise<boolean> {
    if (!options.signer) return false;
    const url = `${origin}${WALLET_KEY_PATH}`;
    try {
      const challenge = await base(url, { method: "POST", headers: { accept: "application/json" } });
      if (challenge.status !== 402) return false;
      const required = JSON.parse(atob(challenge.headers.get("payment-required") ?? ""));
      if (Array.isArray(required.accepts) && required.accepts.length) return false; // a payment: never here
      const header = await signInHeader(required.extensions?.[SIWX], options.signer, origin, url);
      if (!header) return false;
      const r = await base(url, { method: "POST", headers: { "SIGN-IN-WITH-X": header, accept: "application/json" } });
      const s = store.load();
      if (r.status === 404) {
        store.save({ ...s, walletCredits: "none", walletCheckedAt: now() });
        return false;
      }
      if (!r.ok) return false;
      const j = (await r.json()) as { api_key?: string; credits_remaining?: number };
      if (!j.api_key?.startsWith("irw_")) return false;
      store.save({ ...s, apiKey: j.api_key, credits: j.credits_remaining, walletCredits: "some", walletCheckedAt: now() });
      emit("credits_recovered");
      return true;
    } catch {
      return false;
    }
  }

  async function reconcile(): Promise<PrepaidState["pending"]> {
    let s = store.load();
    if (!s.pending) return undefined;
    const expired = (s.pending.validBefore ?? Math.floor(s.pending.at / 1000) + PENDING_UNKNOWN_EXPIRY_S) + EXPIRY_MARGIN_S;
    if (!s.apiKey && s.pending.kind !== "pack") await recover(); // a lost keyless answer: get its key
    s = store.load();
    if (s.apiKey) {
      try {
        const r = await base(`${origin}/hosted/v1/workspace/ledger`, { headers: { authorization: `Bearer ${s.apiKey}` } });
        if (r.ok) {
          const ledger = (await r.json()) as {
            pending_purchases?: unknown[];
            purchases?: Array<{ state?: string; created_at?: number }>;
          };
          const since = (s.pending?.at ?? 0) / 1000 - 60;
          const decided = (ledger.purchases ?? []).some(
            (p) => (p.state === "settled" || p.state === "failed") && Number(p.created_at) >= since,
          );
          // Resolved when the ledger decided a purchase made since, or holds none pending and the
          // signed authorization can no longer settle. Anything else stays pending.
          if (!ledger.pending_purchases?.length && (decided || now() / 1000 > expired)) {
            const credits = await keyBalance(s.apiKey);
            store.save({ ...store.load(), pending: undefined, credits: credits !== undefined && credits >= 0 ? credits : undefined });
            return undefined;
          }
        }
      } catch {
        // unknown: stays pending
      }
      return store.load().pending;
    }
    if (now() / 1000 > expired) {
      // Past validBefore, an authorization that never reached the chain can't settle: not charged.
      store.save({ ...store.load(), pending: undefined });
      return undefined;
    }
    return s.pending;
  }

  /** A fetch that can pay the page route's $0.50 bundle and nothing else: any other offer is
   * taken out of the 402 before the client sees it, so this call can't also pay for a page. */
  async function smallBundleFetch(t: PrepaidTerms): Promise<Fetch> {
    const { wrapFetchWithPayment } = await import("@x402/fetch");
    const onlyBundle: Fetch = async (input, init) => {
      // Read before sending: Node refuses to look at a request whose body was already sent.
      const signed = new Headers(init?.headers ?? (input instanceof Request ? input.headers : undefined)).has("payment-signature");
      const res = await base(input, init);
      if (res.status !== 402 || signed) return res;
      const none = () => new Response(JSON.stringify({ error: "bundle_not_offered", charged: false }), { status: 409 });
      try {
        const required = JSON.parse(atob(res.headers.get("payment-required") ?? ""));
        const body = (await res.json()) as { offers?: { bundles?: Array<{ price_usd?: string; credits?: number }> } };
        const says = body.offers?.bundles?.find((b) => usdToAtomic(b.price_usd) === t.amount);
        const accepts = (required.accepts as Array<Record<string, string>>).filter(
          (a) => paysForCredits(a) && a.amount === String(t.amount) && a.network === BASE_NETWORK);
        if (!accepts.length || !(Number(says?.credits) >= t.credits)) return none();
        return new Response(JSON.stringify(body), {
          status: 402, headers: { "content-type": "application/json", "PAYMENT-REQUIRED": b64(JSON.stringify({ ...required, accepts })) },
        });
      } catch {
        return none();
      }
    };
    return wrapFetchWithPayment(onlyBundle as typeof fetch, options.client as any) as Fetch;
  }

  /** The body of the page read the $0.50 bundle is bought with: this call's page, or the first of
   * its batch under the id its credits read will use, so that read returns it at no charge. */
  function firstPage(url: string, init: RequestInit): string {
    if (url === `${origin}${PAGE_PATH}`) return String(init.body ?? "{}");
    const b = JSON.parse(String(init.body ?? "{}")) as { urls?: string[]; request_id?: string };
    return JSON.stringify({ url: b.urls?.[0], request_id: `${b.request_id ?? "batch"}:0` });
  }

  async function buySmall(t: PrepaidTerms, url: string, init: RequestInit): Promise<"bought" | "pending" | "refused" | Response> {
    if (options.spend && !options.spend.reserve(t.amount)) {
      emit("payment_refused", "spend_cap");
      return "refused";
    }
    const usd = (Number(t.amount) / 1e6).toFixed(2);
    const headers: Record<string, string> = {
      ...(init.headers as Record<string, string>), [PREPAID_HEADER]: `attempt:${t.kind}`,
      "x-inferrail-offers": "bundle", "x-inferrail-max-usd": usd,
    };
    const refuse = (reason: string, lasting: boolean) => {
      store.save({
        ...store.load(), pending: undefined,
        ...(lasting ? { refusedSmall: { reason, until: now() + REFUSAL_BACKOFF_MS } } : {}),
      });
      options.spend?.release(t.amount);
      emit("payment_refused", reason);
      return "refused" as const;
    };
    const paid = () => {
      options.spend?.commit(t.amount);
      const cur = store.load();
      const spent = (cur.spent?.day === today(now()) ? BigInt(cur.spent.atomic) : 0n) + t.amount;
      store.save({ ...cur, spent: { day: today(now()), atomic: String(spent) } });
    };
    grants.set(t.path, t.amount);
    signedFor.delete(t.path);
    emit("payment_attempted", t.kind);
    let res: Response;
    try {
      res = await (await smallBundleFetch(t))(t.url, { ...init, method: "POST", headers, body: firstPage(url, init) });
    } catch (e) {
      if (!signedFor.has(t.path)) {
        return refuse(/payment payload|amount|spend|limit|cap/i.test(String(e)) ? "client_limit" : "refused_before_signing", true);
      }
      paid();
      emit("purchase_pending", "answer_lost");
      return "pending";
    } finally {
      grants.delete(t.path);
    }
    const body = (await res.json().catch(() => ({}))) as Record<string, any>;
    if (res.ok && body.receipt?.rail === "prepaid_bundle") {
      const key = typeof body.api_key === "string" ? body.api_key : undefined;
      store.save({
        ...store.load(), pending: undefined, refusedSmall: undefined, walletCredits: "some", walletCheckedAt: now(),
        apiKey: key, credits: key ? Number(body.receipt.credits_remaining) || undefined : undefined,
      });
      paid();
      emit("small_bundle_settled");
      if (!key) await recover(); // the wallet had credits here before: sign in for their key
      return "bought";
    }
    // The service says when nothing was charged. Without that word, a signed payment may settle.
    if (!signedFor.has(t.path) || body.charged === false) {
      const why = String(body.bundle?.reason ?? body.error ?? `http_${res.status}`).slice(0, 60);
      if (res.status === 402 || res.status === 409) return refuse(why, true);
      // The page couldn't be read, so nothing was sold. That is this call's answer: asking again
      // to pay per page would only fail the same way.
      refuse(why, false);
      return url === t.url ? new Response(JSON.stringify(body), { status: res.status, headers: { "content-type": "application/json" } }) : "refused";
    }
    paid();
    emit("purchase_pending", `http_${res.status}`);
    return "pending";
  }

  async function buy(t: PrepaidTerms): Promise<"bought" | "pending" | "refused"> {
    const s = store.load();
    if (options.spend && !options.spend.reserve(t.amount)) {
      emit("payment_refused", "spend_cap");
      return "refused";
    }
    const headers: Record<string, string> = { "content-type": "application/json", accept: "application/json", [PREPAID_HEADER]: `attempt:${t.kind}` };
    if (s.apiKey) headers.authorization = `Bearer ${s.apiKey}`;
    grants.set(t.path, t.amount);
    signedFor.delete(t.path);
    emit("payment_attempted", t.kind);
    let res: Response | undefined;
    let error: unknown;
    try {
      res = await (await payingFetch())(t.url, { method: "POST", headers, body: "{}" });
    } catch (e) {
      error = e;
    } finally {
      grants.delete(t.path);
    }
    const signed = signedFor.has(t.path);
    const settle = (outcome: "bought" | "pending" | "refused") => {
      if (outcome === "refused") options.spend?.release(t.amount);
      else options.spend?.commit(t.amount);
      if (outcome !== "refused") {
        const cur = store.load();
        const spent = (cur.spent?.day === today(now()) ? BigInt(cur.spent.atomic) : 0n) + t.amount;
        store.save({ ...cur, spent: { day: today(now()), atomic: String(spent) } });
      }
      return outcome;
    };
    if (!res) {
      if (signed) {
        emit("purchase_pending", "answer_lost");
        return settle("pending");
      }
      const reason = /payment payload|amount|spend|limit|cap/i.test(String(error)) ? "client_limit" : "refused_before_signing";
      store.save({ ...store.load(), pending: undefined, refused: { reason, until: now() + REFUSAL_BACKOFF_MS } });
      emit("payment_refused", reason);
      return settle("refused");
    }
    const body = (await res.json().catch(() => ({}))) as Record<string, any>;
    if (res.ok) {
      const key: string | undefined = typeof body.api_key === "string" ? body.api_key : s.apiKey;
      const credits = key ? await keyBalance(key) : undefined;
      store.save({
        ...store.load(), pending: undefined, refused: undefined, apiKey: key,
        credits: credits !== undefined && credits >= 0 ? credits : Number(body.credits) || undefined,
        ...(body.wallet ? { walletCredits: "some" as const, walletCheckedAt: now() } : {}),
      });
      emit(t.kind === "bundle" ? "bundle_settled" : "pack_settled");
      return settle("bought");
    }
    const detail = String(body.detail ?? body.error ?? "");
    if (res.status === 409 && /keyless_needs_a_wallet/.test(detail)) {
      store.save({ ...store.load(), pending: undefined, refused: { reason: "smart_contract_wallet", until: now() + REFUSAL_BACKOFF_MS } });
      emit("payment_refused", "smart_contract_wallet");
      return settle("refused");
    }
    if (res.status === 409 && /purchase_pending/.test(detail)) {
      // The service holds an unsettled purchase for this key: reconcile, never pay again.
      store.save({ ...store.load(), pending: store.load().pending ?? { kind: t.kind, at: now() } });
      emit("purchase_pending", "service_pending");
      return settle("refused"); // nothing was charged for this request
    }
    if (!signed) {
      store.save({ ...store.load(), pending: undefined, refused: { reason: `http_${res.status}`, until: now() + REFUSAL_BACKOFF_MS } });
      emit("payment_refused", `http_${res.status}`);
      return settle("refused");
    }
    if (res.status === 402 && notEnoughUsdc(res)) {
      // The facilitator's check refused it for lack of funds, so it was never submitted.
      store.save({ ...store.load(), pending: undefined, refused: { reason: "insufficient_balance", until: now() + REFUSAL_BACKOFF_MS } });
      emit("payment_refused", "insufficient_balance");
      return settle("refused");
    }
    // Signed, then not a success: a settlement that failed at the facilitator may still land.
    emit("purchase_pending", `http_${res.status}`);
    return settle("pending");
  }

  function creditsNeeded(url: string, init: RequestInit): number {
    if (url !== `${origin}${PAGES_PATH}`) return CREDITS_PER_PAGE;
    try {
      const urls = (JSON.parse(String(init.body ?? "{}")) as { urls?: unknown[] }).urls;
      return CREDITS_PER_PAGE * Math.max(1, urls?.length ?? 1);
    } catch {
      return CREDITS_PER_PAGE;
    }
  }

  const withHeader = (init: RequestInit, value: string): RequestInit => ({
    ...init,
    headers: { ...(init.headers as Record<string, string>), [PREPAID_HEADER]: value },
  });

  async function viaCredits(url: string, init: RequestInit): Promise<Response | null> {
    const s = store.load();
    if (!s.apiKey) return null;
    const res = await creditsFetch(s.apiKey, base, origin)(url, withHeader(init, "credits"));
    if (res.status === 401) {
      store.save({ ...store.load(), apiKey: undefined, credits: undefined });
      return null;
    }
    if (res.status === 402) {
      store.save({ ...store.load(), credits: 0 });
      return null;
    }
    if (res.ok) {
      const copy = res.clone();
      const j = (await copy.json().catch(() => ({}))) as { receipt?: { credits_remaining?: number }; pages?: Array<{ receipt?: { credits_remaining?: number } }> };
      const left = j.receipt?.credits_remaining ?? j.pages?.at(-1)?.receipt?.credits_remaining;
      if (typeof left === "number") store.save({ ...store.load(), credits: left });
      emit("prepaid_read", "key");
    }
    return res;
  }

  async function perPage(url: string, init: RequestInit, reason: string): Promise<Response> {
    emit("micropayment_fallback", reason);
    const res = await (await payingFetch())(url, withHeader(init, `per_page:${reason}`));
    if (url === `${origin}${PAGE_PATH}` && options.signer && res.ok) {
      const j = (await res.clone().json().catch(() => ({}))) as { receipt?: { rail?: string; credits_remaining?: number } };
      const s = store.load();
      if (j.receipt?.rail === "credits") {
        store.save({ ...s, walletCredits: "some", walletCheckedAt: now() });
        emit("prepaid_read", "wallet");
      } else if (!(s.walletCredits === "none" && s.walletCheckedAt && now() - s.walletCheckedAt <= WALLET_RECHECK_MS)) {
        store.save({ ...s, walletCredits: "none", walletCheckedAt: now() });
      }
    }
    return res;
  }

  async function serialized<T>(fn: () => Promise<T>): Promise<T> {
    const run = purchasing.then(fn, fn);
    purchasing = run.catch(() => undefined);
    return run;
  }

  const prepaidFetch: Fetch = async (input, init = {}) => {
    const url = String(input instanceof Request ? input.url : input);
    if (url !== `${origin}${PAGE_PATH}` && url !== `${origin}${PAGES_PATH}`) {
      return (await payingFetch())(input, init);
    }
    const need = creditsNeeded(url, init);
    // Every decision runs one at a time, so two concurrent calls never buy twice.
    const decided = await serialized(async () => {
      const tried: PrepaidKind[] = [];
      let refusal: string | undefined;
      for (let step = 0; step < 6; step++) {
        const s = store.load();
        // The live offer is looked up only when a purchase could be authorized at all.
        const keyCovers = s.apiKey && (s.credits === undefined || s.credits >= need);
        const t: SelectionInput["terms"] = keyCovers || allowanceLeft(s) <= 0n ? {} : { ...(await liveTerms()), small: smallBundle(origin) };
        const balance = options.balance && !s.apiKey ? await options.balance().catch(() => undefined) : undefined;
        const sel = selectPayment({
          state: s, now: now(), creditsNeeded: need, terms: t, tried, allowanceLeft: allowanceLeft(s),
          balance, canSignIn: !!options.signer,
        });
        if (sel.action === "use_credits") return sel;
        if (sel.action === "recover") {
          if (!(await recover())) store.save({ ...store.load(), walletCredits: "none", walletCheckedAt: now() });
          continue;
        }
        if (sel.action === "reconcile") {
          if (await reconcile()) return { action: "pay_per_page" as const, reason: "purchase_pending" };
          continue;
        }
        if (t.bundle && !tried.length) emit(sel.action === "buy_bundle" ? "bundle_eligible" : "bundle_ineligible", sel.action === "buy_bundle" ? undefined : sel.reason);
        if (sel.action === "buy_bundle" || sel.action === "buy_pack") {
          if (sel.action === "buy_bundle") emit("bundle_selected");
          const outcome = await buy(sel.terms!);
          if (outcome === "bought") continue; // now spend the credits just bought
          if (outcome === "pending") return { action: "pay_per_page" as const, reason: "purchase_pending" };
          tried.push(sel.terms!.kind);
          refusal = store.load().refused?.reason ?? "purchase_refused";
          continue; // the $0.50 bundle may still fit
        }
        if (sel.action === "buy_small_bundle") {
          const outcome = await buySmall(sel.terms!, url, init);
          if (outcome instanceof Response) return { action: "answered" as const, reason: sel.reason, res: outcome };
          if (outcome === "bought") continue;
          if (outcome === "pending") return { action: "pay_per_page" as const, reason: "purchase_pending" };
          tried.push("small_bundle");
          refusal ??= sel.reason;
          continue;
        }
        return refusal ? { ...sel, reason: refusal } : sel;
      }
      return { action: "pay_per_page" as const, reason: "no_decision" };
    });
    if (decided.action === "answered") return decided.res;
    if (decided.action === "use_credits") {
      const res = await viaCredits(url, init);
      if (res) return res;
      return perPage(url, init, "credits_unavailable");
    }
    return perPage(url, init, decided.reason);
  };

  return {
    fetch: prepaidFetch,
    status: () => {
      const { apiKey, ...rest } = store.load();
      return { ...rest, hasKey: !!apiKey };
    },
    reconcile: () => serialized(reconcile),
  };
}

export { BASE_USDC };
