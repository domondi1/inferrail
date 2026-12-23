/**
 * The framework-free core shared by the AI SDK tools and the MCP server: origin, prices,
 * receiving addresses, the request helper and the price guard. No dependencies.
 */
export const ORIGIN = "https://inferrail-cost-gateway.onrender.com";
/** $0.002 in USDC base units (6 decimals): the price of one page, check, lookup or answer. */
export const PRICE_ATOMIC = 2000n;
/** $0.01 in USDC base units: the price of one address profile. */
export const ADDRESS_PRICE_ATOMIC = 10000n;
/** Each service's receiving address on Base, as its 402 names it. */
export const PAY_TO = {
  read: "0xA45140E99E9482a50BC3fA5F6000c02FAAB6F65E",
  find: "0x54BF9C490112CD6a54Cb8f22D6bf83621ABe77CF",
  packages: "0xe9c1249648257C1C1D70F8b7682851C377bb8f53",
  domains: "0xb95D56f169324A0B23B82bd3975635Cf0187ce07",
  addresses: "0xC5141Ac1370C96937746E1ea7913e2788B4D6b80",
} as const;

/** Path -> (receiving address, most units one request can buy, price of one unit). */
export const ROUTES: Record<string, { payTo: string; maxUnits: bigint; unitPrice: bigint }> = {
  "/read/v1/page": { payTo: PAY_TO.read, maxUnits: 1n, unitPrice: PRICE_ATOMIC },
  "/read/v1/pages": { payTo: PAY_TO.read, maxUnits: 10n, unitPrice: PRICE_ATOMIC },
  "/find/v1/find": { payTo: PAY_TO.find, maxUnits: 1n, unitPrice: PRICE_ATOMIC },
  "/pkg/v1/check": { payTo: PAY_TO.packages, maxUnits: 1n, unitPrice: PRICE_ATOMIC },
  "/domain/v1/lookup": { payTo: PAY_TO.domains, maxUnits: 1n, unitPrice: PRICE_ATOMIC },
  "/intel/v1/address": { payTo: PAY_TO.addresses, maxUnits: 1n, unitPrice: ADDRESS_PRICE_ATOMIC },
};

/** Sent with every call so the services can count this channel; nothing about you. */
export const SOURCE_HEADER = { "x-inferrail-source": "ai-sdk" } as const;

export type Fetch = (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>;

export type Result =
  | ({ ok: true } & Record<string, unknown>)
  | {
      ok: false;
      charged: false;
      status: number;
      error: string;
      detail?: string;
      results?: Array<{ url: string; delivered: boolean; error?: string; detail?: string }>;
    };

function randomId(): string {
  return globalThis.crypto?.randomUUID?.() ?? `ai-sdk-${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

export interface CallOptions {
  /** The integration sending the request, for the services' per-channel counts. */
  source?: string;
  /** What a 402 (not paid) result tells the caller to do. */
  unpaidDetail?: string;
}

/** POST one paid request. Never throws for an HTTP answer: the model gets a result it can use. */
export async function call(
  paidFetch: Fetch,
  path: string,
  body: Record<string, unknown>,
  origin: string = ORIGIN,
  options: CallOptions = {},
): Promise<Result> {
  const payload = JSON.stringify({ ...body, request_id: randomId() });
  const init: RequestInit = {
    method: "POST",
    headers: {
      "content-type": "application/json",
      accept: "application/json",
      "x-inferrail-source": options.source ?? SOURCE_HEADER["x-inferrail-source"],
    },
    body: payload,
  };
  let res: Response;
  try {
    res = await paidFetch(`${origin}${path}`, init);
  } catch {
    // Same request_id: a request that was paid and delivered is answered again, not charged again.
    res = await paidFetch(`${origin}${path}`, init);
  }
  let json: Record<string, unknown> = {};
  try {
    json = (await res.json()) as Record<string, unknown>;
  } catch {
    // a non-JSON answer: reported by status below
  }
  if (res.ok) return { ok: true, ...json };
  if (res.status === 402 && json.error === "insufficient_credits") {
    const topUp = (json.top_up ?? {}) as Record<string, string>;
    return {
      ok: false,
      charged: false,
      status: 402,
      error: "insufficient_credits",
      detail:
        `Not enough Inferrail credits (this needs ${json.credits_needed}, ${json.credits_remaining} left). ` +
        `A person tops up the workspace once: ${topUp.card ?? topUp.x402 ?? "see the docs"}.`,
    };
  }
  if (res.status === 402) {
    return {
      ok: false,
      charged: false,
      status: 402,
      error: String(json.error ?? "payment_required"),
      detail:
        options.unpaidDetail ??
        "Not paid. The fetch given to inferrailTools must pay x402 offers (e.g. wrapFetchWithPayment " +
          "from @x402/fetch with a funded Base USDC wallet).",
    };
  }
  const detail = json.detail ?? json.message;
  return {
    ok: false,
    charged: false,
    status: res.status,
    error: String(json.error ?? `http_${res.status}`),
    ...(detail === undefined ? {} : { detail: String(detail).slice(0, 300) }),
    // A batch refusal lists which URLs failed, so the caller can resend without them.
    ...(Array.isArray(json.results) ? { results: json.results.slice(0, 10) } : {}),
  };
}

/** Prepaid credits are sold on Base in USDC to this address (the bundle and the keyed pack). */
export const PREPAID_PAY_TO = "0xe6177736853CED6E958ae4F6d1B885098D46a7fb";
export const BASE_NETWORK = "eip155:8453";
export const BASE_USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913";
/** The prepaid purchase routes. Never paid unless the payer granted this exact purchase. */
export const BUNDLE_PATH = "/hosted/v1/credits/x402/bundle";
export const PACK_PATH = "/hosted/v1/credits/x402";
export const PREPAID_PATHS: readonly string[] = [BUNDLE_PATH, PACK_PATH];
/** Web Read's page route also sells the $0.50 bundle, to the same address, in its own 402. */
export const PAGE_PATH = "/read/v1/page";
export const SMALL_BUNDLE_ATOMIC = 500_000n;
/** Whether an offer pays the prepaid-credits address (never a page's own payment). */
export const paysForCredits = (o: { payTo?: string } | undefined): boolean =>
  o?.payTo?.toLowerCase() === PREPAID_PAY_TO.toLowerCase();

/** One authorized prepaid purchase: this route, exactly this amount (USDC base units). */
export interface PrepaidGrant {
  path: string;
  amount: bigint;
}

export interface GuardOptions {
  /** The prepaid purchase authorized right now for `path`, if any. Without one, a prepaid
   * route is refused like any unknown route: the guard is never wider than before. */
  prepaidGrant?: (path: string) => PrepaidGrant | undefined;
}

type Offer = { amount: string; payTo: string; network?: string; asset?: string };

/** Minimal shape of an @x402/core x402Client (or x402HTTPClient) that the guard needs. */
export interface HookableClient {
  onBeforePaymentCreation(
    hook: (ctx: {
      paymentRequired: { resource?: { url?: string } };
      selectedRequirements: Offer;
    }) => Promise<void | { abort: true; reason: string }>,
  ): unknown;
}

function checkPrepaidOffer(
  path: string,
  requirements: Offer,
  options: GuardOptions,
): void | { abort: true; reason: string } {
  const grant = options.prepaidGrant?.(path);
  if (!grant || grant.path !== path) {
    return { abort: true, reason: `inferrail: prepaid purchase at ${path} not authorized` };
  }
  if (requirements.payTo.toLowerCase() !== PREPAID_PAY_TO.toLowerCase()) {
    return { abort: true, reason: `inferrail: ${path} must pay ${PREPAID_PAY_TO}` };
  }
  if (requirements.network !== BASE_NETWORK) {
    return { abort: true, reason: `inferrail: ${path} is paid on ${BASE_NETWORK} only` };
  }
  if (requirements.asset?.toLowerCase() !== BASE_USDC.toLowerCase()) {
    return { abort: true, reason: `inferrail: ${path} is paid in USDC on Base only` };
  }
  let amount: bigint;
  try {
    amount = BigInt(requirements.amount);
  } catch {
    return { abort: true, reason: "inferrail: unreadable amount" };
  }
  if (amount !== grant.amount) {
    return { abort: true, reason: `inferrail: ${path} offer is ${amount}, authorized ${grant.amount}` };
  }
}

/** The guard's decision for one offer (exported for tests and for clients with other hooks). */
export function checkOffer(
  resourceUrl: string | undefined,
  requirements: Offer,
  origin: string = ORIGIN,
  options: GuardOptions = {},
): void | { abort: true; reason: string } {
  if (!resourceUrl?.startsWith(`${origin}/`)) return; // another seller: not ours to judge
  const path = new URL(resourceUrl).pathname;
  if (PREPAID_PATHS.includes(path) || (path === PAGE_PATH && paysForCredits(requirements))) {
    return checkPrepaidOffer(path, requirements, options);
  }
  const route = ROUTES[path];
  if (!route) return { abort: true, reason: `inferrail: unknown paid route ${path}` };
  if (requirements.payTo.toLowerCase() !== route.payTo.toLowerCase()) {
    return { abort: true, reason: `inferrail: ${path} must pay ${route.payTo}` };
  }
  let amount: bigint;
  try {
    amount = BigInt(requirements.amount);
  } catch {
    return { abort: true, reason: "inferrail: unreadable amount" };
  }
  const most = route.unitPrice * route.maxUnits;
  if (amount <= 0n || amount > most) {
    return { abort: true, reason: `inferrail: ${path} costs at most ${most}` };
  }
}

/** Make `client` refuse any Inferrail offer above the listed price or to another address. A
 * prepaid purchase is signed only while `options.prepaidGrant` authorizes that exact one. */
export function guardInferrailPrices<T extends HookableClient>(
  client: T,
  origin: string = ORIGIN,
  options: GuardOptions = {},
): T {
  client.onBeforePaymentCreation(async (ctx) =>
    checkOffer(ctx.paymentRequired.resource?.url, ctx.selectedRequirements, origin, options),
  );
  return client;
}

/** Web Read's API-key route: pages paid from prepaid workspace credits (2 credits = $0.002). */
export const CREDITS_PAGE_PATH = "/read/credits/v1/page";

/** The other services' API-key routes, by their x402 route (2 credits = $0.002 per result;
 * an address profile is 10 credits, $0.01). */
export const CREDIT_ROUTES: Record<string, string> = {
  "/pkg/v1/check": "/pkg/credits/v1/check",
  "/domain/v1/lookup": "/domain/credits/v1/lookup",
  "/intel/v1/address": "/intel/credits/v1/address",
};

/**
 * A fetch that pays Web Read from prepaid Inferrail credits with a workspace key (`irw_...`)
 * instead of signing a payment per request. Page reads go to the credits route; a batch
 * (`/read/v1/pages`) is read page by page, so each delivered page is charged and failures are
 * listed. Package Check, Domain Check and Address Intelligence go to their own credits routes.
 * Anything else (the x402 Finder) has no credits route and passes through unpaid (402).
 */
export function creditsFetch(apiKey: string, base: Fetch = fetch, origin: string = ORIGIN): Fetch {
  if (!apiKey.startsWith("irw_")) throw new Error("an Inferrail workspace key starts with irw_");
  const auth = { authorization: `Bearer ${apiKey}` };
  const page = (init: RequestInit, body: Record<string, unknown>) =>
    base(`${origin}${CREDITS_PAGE_PATH}`, {
      ...init,
      headers: { ...(init.headers as Record<string, string>), ...auth },
      body: JSON.stringify(body),
    });
  return async (input, init = {}) => {
    const url = String(input instanceof Request ? input.url : input);
    if (url === `${origin}/read/v1/page`) {
      return page(init, JSON.parse(String(init.body ?? "{}")));
    }
    const credited = CREDIT_ROUTES[url.slice(origin.length)];
    if (url.startsWith(origin) && credited) {
      return base(`${origin}${credited}`, {
        ...init,
        headers: { ...(init.headers as Record<string, string>), ...auth },
      });
    }
    if (url === `${origin}/read/v1/pages`) {
      const body = JSON.parse(String(init.body ?? "{}")) as { urls?: string[]; request_id?: string };
      const urls = body.urls ?? [];
      const answers = await Promise.all(
        urls.map(async (u, i) => {
          const r = await page(init, { url: u, request_id: `${body.request_id ?? "batch"}:${i}` });
          return { url: u, status: r.status, json: (await r.json().catch(() => ({}))) as Record<string, unknown> };
        }),
      );
      const delivered = answers.some((a) => a.status === 200);
      // A refusal that applies to the whole call (bad key, no credits) is returned as itself,
      // so the caller learns what to fix instead of a per-page list of the same error.
      for (const status of [401, 402]) {
        const whole = answers.find((a) => a.status === status);
        if (whole && !delivered) return new Response(JSON.stringify(whole.json), { status });
      }
      const pages = answers.filter((a) => a.status === 200).map((a) => a.json);
      const failed = answers
        .filter((a) => a.status !== 200)
        .map((a) => ({ url: a.url, error: String(a.json.error ?? `http_${a.status}`) }));
      if (!pages.length) {
        const results = failed.map((f) => ({ url: f.url, delivered: false, error: f.error }));
        return new Response(JSON.stringify({ error: "pages_failed", charged: false, results }), { status: 422 });
      }
      const out = { pages, count: pages.length, failed, charged_pages: pages.length };
      return new Response(JSON.stringify(out), { status: 200 });
    }
    return base(input, init);
  };
}
