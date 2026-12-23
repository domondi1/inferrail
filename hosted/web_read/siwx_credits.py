"""A wallet's prepaid credits on the paid route by Sign-In-With-X (READ_SIWX_CREDITS, default off).

A wallet that bought credits with no key (the keyless bundle) holds them in a workspace bound to
that wallet. Without this, it can spend them only with a key, and getting a new key (signing in at
/hosted/v1/wallet/key) retires any earlier one. With it, the wallet signs in on the route it
already calls, and the page is paid from its credits: no key, no key rotation, no payment.

Modes (READ_SIWX_CREDITS):
- `off` (default): nothing here runs; the route is exactly as before.
- `accept`: a SIGN-IN-WITH-X header on the paid route is honoured, but the unpaid 402 is unchanged
  (no sign-in is advertised). For a canary: only a client that already knows signs in.
- `on`: the unpaid 402 also advertises a `sign-in-with-x` extension, so clients that sign in
  before paying (AgentCash) use the wallet's credits automatically.

What holds in every mode:
- The payment offer is unchanged: the same accepts, resource and discovery extension. In `on`, the
  402 has one more extension; nothing else changes.
- A paid request never carries the sign-in onward. The SIGN-IN-WITH-X header is dropped, and a
  `sign-in-with-x` key that a client echoed into its payment payload is removed before the x402
  gate (and so the facilitator) sees it. Clients echo every extension of the 402, and an echoed
  field the facilitator refused stopped every Web Read sale on 2026-11-23.
- A sign-in is checked with the x402 library's own SIWX validation and signature verification:
  domain and URI bound to this route, issued within 5 minutes, unexpired, on this route's network,
  and signed by the wallet. Its nonce is used once, in the workspace ledger (persistent, shared by
  every worker), and only when the sign-in is granted. The signature check (tens of ms) runs only
  for a sign-in that would be granted; a wallet with no or too few credits is refused on its
  claimed address alone, which grants nothing, so a buyer without credits pays no extra latency
  beyond one round trip.
- Only the signing wallet's own keyless workspace can be read or spent. Keyed workspaces a wallet
  once topped up are never bound to it.
- Credits are spent by the existing credits route: held before the read, billed only on delivery,
  released otherwise, and the same request_id is recovered free. A request is never charged both
  ways: a sign-in is served from credits only when no payment is attached, and a request with a
  payment is never served from credits.
- Too few credits, an invalid or replayed sign-in, or a wallet with no keyless credits gets the
  ordinary paid route ($0.002) in the same request. If the credits run out between the check and
  the hold, the request is answered by the paid route too.
- Existing API keys are never changed.

Counts only (no wallet, URL or client), on Web Read's funnel: prepaid:siwx_seen, siwx_invalid,
siwx_replayed, siwx_no_wallet_credits, siwx_too_few_credits, siwx_credit_read,
siwx_credit_fallback_paid, siwx_credit_error, siwx_echo_stripped.

Why not the library's SIWX request hook: it grants a route to a wallet that paid for it before,
and the granted request is then served by the paid handler with nothing charged. Here a grant must
spend credits, which the credits route already does atomically, so the sign-in is checked with the
library's functions and the request is handed to that route.
"""

from __future__ import annotations

import base64
import json
import logging
import secrets
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlsplit

log = logging.getLogger(__name__)

EXT = "sign-in-with-x"
CHALLENGE_TTL_S = 300
MODES = ("off", "accept", "on")
SCOPE_MARK = "inferrail.siwx_credits"  # set on a request the credits route serves for a sign-in
PAID_WITH = "prepaid credits held by the signing wallet (no payment was taken)"


def mode_from_env(value: str | None) -> str:
    v = (value or "off").strip().strip("\"'").strip().lower()
    if v in ("1", "true"):
        v = "on"
    if v not in MODES:
        # Never silently: a value that isn't a mode leaves the feature off, and says so.
        log.error(
            "READ_SIWX_CREDITS=%r is not one of off, accept, on: sign-in credits are off",
            (value or "")[:32],
        )
        return "off"
    return v


def _b64json(value: str) -> Any:
    return json.loads(base64.b64decode(value + "=" * (-len(value) % 4)))


def _enc(obj: Any) -> str:
    return base64.b64encode(json.dumps(obj, separators=(",", ":")).encode()).decode()


class _Tokens:
    """One-request credentials for the credits route, minted and revoked inside this module and
    never sent to anyone."""

    PREFIX = "siwx_"

    def __init__(self) -> None:
        self._live: dict[str, str] = {}
        self._lock = threading.Lock()

    def mint(self, workspace_id: str) -> str:
        token = self.PREFIX + secrets.token_urlsafe(32)
        with self._lock:
            self._live[token] = workspace_id
        return token

    def resolve(self, token: str) -> str | None:
        with self._lock:
            return self._live.get(token)

    def revoke(self, token: str) -> None:
        with self._lock:
            self._live.pop(token, None)


class WalletAwareCredits:
    """The host's credits adapter, also accepting this module's one-request tokens. A real key
    never starts with the token prefix (workspace keys start with `irw_`)."""

    def __init__(self, inner: Any, tokens: _Tokens) -> None:
        self._inner = inner
        self._tokens = tokens

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def authenticate(self, api_key: str) -> str | None:
        if api_key.startswith(_Tokens.PREFIX):
            return self._tokens.resolve(api_key)
        return self._inner.authenticate(api_key)


def supported(credits: Any) -> bool:
    """Whether the host's credits adapter can serve sign-ins (wallet lookup, balance, nonces)."""
    return all(
        callable(getattr(credits, n, None))
        for n in ("wallet_workspace", "workspace_balance", "use_siwx_nonce")
    )


class SiwxCredits:
    """ASGI middleware around the Web Read app (added last, so it runs before the x402 gate)."""

    def __init__(
        self,
        app: Any,
        *,
        mode: str,
        page_path: str,
        task_path: str,
        resource_url: str,
        network: str,
        credits: Any,
        tokens: _Tokens,
        per_result: int,
        max_units: int,
        batch: bool = False,
        event: Callable[[str, str], None],
        signed_payment: Any = None,
    ) -> None:
        from x402.extensions.sign_in_with_x import normalize_configured_origin

        self.app = app
        self.advertise = mode == "on"
        self.page_path = page_path  # the paid route as routed here (mount prefix + task path)
        self.task_path = task_path
        self.resource_url = resource_url
        parts = urlsplit(resource_url)
        self.domain = parts.netloc
        self.origin = normalize_configured_origin(f"{parts.scheme}://{parts.netloc}")
        self.network = network
        self.credits = credits
        self.tokens = tokens
        self.per_result = per_result
        self.max_units = max_units
        self.batch = batch  # the task prices per URL (`urls`); else one result per request
        self.event = event
        # With bundles offered in the 402 (bundle_offers.py): how a signed payment is handled.
        self.signed_payment = signed_payment

    # -- the advertised challenge ------------------------------------------------------------
    def _challenge(self) -> dict[str, Any]:
        from x402.extensions.sign_in_with_x import declare_siwx_extension
        from x402.extensions.sign_in_with_x.types import DeclareSIWxOptions

        declared = declare_siwx_extension(
            DeclareSIWxOptions(
                network=self.network,
                statement="Read with the prepaid Inferrail credits this wallet already holds "
                f"({self.per_result} credits a page). Signing in pays nothing; without enough "
                "credits, pay per page as offered.",
            )
        )[EXT]
        declared.pop("_options", None)
        declared["supportedChains"] = [  # no null fields: clients copy them into what they sign
            {k: v for k, v in chain.items() if v is not None}
            for chain in declared["supportedChains"]
        ]
        now = time.time()
        stamp = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))  # noqa: E731
        declared["info"].update(
            {
                "domain": self.domain,
                "uri": self.resource_url,
                "nonce": secrets.token_hex(16),
                "issuedAt": stamp(now),
                "expirationTime": stamp(now + CHALLENGE_TTL_S),
                "resources": [self.resource_url],
            }
        )
        return declared

    # -- a sign-in -----------------------------------------------------------------------------
    async def _claimed(self, header: str) -> tuple[Any, str | None]:
        """(message, claimed wallet) for a sign-in bound to this route, before any signature
        check: parsing and binding are cheap, the signature check is not (it is done only for a
        sign-in that would be granted). (None, reason) when it is not for this route."""
        from x402.extensions.sign_in_with_x import parse_siwx_header, validate_siwx_message

        try:
            signed = parse_siwx_header(header)
            valid = await validate_siwx_message(signed, self.origin)
            if not valid.is_valid:
                return None, str(valid.invalid_reason)
            if signed.uri != self.resource_url or signed.chain_id != self.network:
                return None, "wrong route or network"
            if not str(signed.address).startswith("0x"):
                return None, "not an EVM wallet"
            return signed, str(signed.address)
        except Exception:  # noqa: BLE001 -- any unreadable sign-in just gets the paid route
            log.info("siwx sign-in unreadable", exc_info=True)
            return None, "unreadable"

    async def _signed_by(self, signed: Any, claimed: str) -> bool:
        """Whether the claimed wallet signed it (the x402 library's SIWE verification)."""
        from x402.extensions.sign_in_with_x import verify_siwx_signature

        try:
            verified = await verify_siwx_signature(signed)
        except Exception:  # noqa: BLE001
            log.info("siwx signature unreadable", exc_info=True)
            return False
        payer = str(verified.payer or "")
        return bool(verified.is_valid) and payer.lower() == claimed.lower()

    async def _naming(self, plain: Any, signed: Any, claimed: str) -> Any:
        """The request, naming the wallet that signed in with no credits to use: which offer
        leads can then fit it (bundle_offers.py). It grants nothing."""
        if self.signed_payment is None or not await self._signed_by(signed, claimed):
            return plain
        return {**plain, "inferrail.wallet": claimed}

    # -- ASGI ----------------------------------------------------------------------------------
    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        path = scope.get("path", "") if scope.get("type") == "http" else ""
        if not path.endswith(self.page_path) or "/credits/" in path:
            await self.app(scope, receive, send)
            return
        headers = [(k.lower(), v) for k, v in scope.get("headers", [])]
        get = lambda name: next((v.decode("latin-1") for k, v in headers if k == name), "")  # noqa: E731
        siwx = get(b"sign-in-with-x")
        rest = [(k, v) for k, v in headers if k != b"sign-in-with-x"]
        paying = bool(
            get(b"payment-signature")
            or get(b"x-payment")
            or get(b"authorization").lower().startswith("payment ")  # MPP credential
        )
        respond = self._advertising(send)

        if paying:  # never let a sign-in reach the x402 gate or the facilitator
            rest = [(k, self._strip(k, v)) for k, v in rest]
            paid_scope = {**scope, "headers": rest}
            if self.signed_payment is not None and get(b"payment-signature"):
                await self.signed_payment(self, paid_scope, receive, send, respond)
                return
            await self.app(paid_scope, receive, respond)
            return
        if not siwx:
            await self.app(scope, receive, respond)
            return

        self.event("prepaid", "siwx_seen")
        body = await _read_all(receive)
        plain = {**scope, "headers": rest}
        signed, claimed = await self._claimed(siwx)
        if signed is None or claimed is None:
            self.event("prepaid", "siwx_invalid")
            await self.app(plain, _replay(body), respond)
            return
        # Refusals first (they grant nothing, so they need no signature check): the claimed
        # wallet's keyless workspace and its balance.
        workspace = self.credits.wallet_workspace(claimed)
        if workspace is None:
            self.event("prepaid", "siwx_no_wallet_credits")
            plain = await self._naming(plain, signed, claimed)
            await self.app(plain, _replay(body), respond)
            return
        units = self._units(scope, body)
        if (
            not units
            or int(self.credits.workspace_balance(workspace) or 0) < units * self.per_result
        ):
            self.event("prepaid", "siwx_too_few_credits")
            plain = await self._naming(plain, signed, claimed)
            await self.app(plain, _replay(body), respond)
            return
        # A grant: the claimed wallet must have signed it, and the nonce is used once.
        if not await self._signed_by(signed, claimed):
            self.event("prepaid", "siwx_invalid")
            await self.app(plain, _replay(body), respond)
            return
        if not self.credits.use_siwx_nonce(signed.nonce):
            self.event("prepaid", "siwx_replayed")
            await self.app(plain, _replay(body), respond)
            return

        await self.serve_from_credits(plain, body, workspace, send, respond, "siwx_credit")

    async def serve_from_credits(
        self, plain: Any, body: bytes, workspace: str, send: Any, respond: Any, kind: str,
        mark: dict[str, Any] | None = None, otherwise: Callable[[], Any] | None = None,
    ) -> None:  # fmt: skip
        """Answer from the credits route for a wallet already shown to own `workspace`. If its
        credits ran out meanwhile, `otherwise` answers; by default `plain` (the request as it
        came) gets the paid route."""
        path, rest = plain["path"], plain["headers"]
        token = self.tokens.mint(workspace)
        credit_path = path[: -len(self.task_path)] + "/credits" + self.task_path
        credit_scope = {
            **plain,
            SCOPE_MARK: True,
            **(mark or {}),
            "path": credit_path,
            "raw_path": credit_path.encode(),
            "headers": [(k, v) for k, v in rest
                        if k not in (b"authorization", b"x-api-key", b"payment-signature")]
            + [(b"authorization", f"Bearer {token}".encode())],
        }
        held: list[Any] = []

        async def hold(message: Any) -> None:
            held.append(message)

        try:
            await self.app(credit_scope, _replay(body), hold)
        except Exception:  # noqa: BLE001
            # Never fall back to a payment here: credits may already have been billed. The
            # credits route releases an undelivered hold, and a retry with the same request_id
            # is recovered free if the page was delivered.
            log.exception("siwx credits read failed")
            self.event("prepaid", f"{kind}_error")
            held = []
            detail = (
                "Retry with the same request_id: a delivered page is returned free, an "
                "undelivered one costs nothing."
            )
            await _json(
                send, 502,
                {"error": "credits_read_failed", "charged_payment": False, "detail": detail},
            )  # fmt: skip
            return
        finally:
            self.tokens.revoke(token)
        status = next((m.get("status") for m in held if m["type"] == "http.response.start"), 0)
        if status == 402:  # credits ran out between the check and the hold: nothing was spent
            self.event("prepaid", f"{kind}_fallback_paid")
            if otherwise is not None:
                await otherwise()
            else:
                await self.app(plain, _replay(body), respond)
            return
        if status == 200:
            self.event("prepaid", f"{kind}_read")
        for message in held:
            await send(message)

    def _units(self, scope: Any, body: bytes) -> int:
        try:
            if scope.get("method") == "GET":
                q = parse_qs(scope.get("query_string", b"").decode())
                return 1 if q.get("url") else 0
            data = json.loads(body or b"{}")
            urls = data.get("urls") if self.batch else None
            if isinstance(urls, list):
                return len(urls) if 0 < len(urls) <= self.max_units else 0
            return 1 if data.get("url") else 0
        except Exception:  # noqa: BLE001 -- the paid route explains a bad body
            return 0

    def _strip(self, name: bytes, value: bytes) -> bytes:
        if name not in (b"payment-signature", b"x-payment"):
            return value
        try:
            payload = _b64json(value.decode())
        except Exception:  # noqa: BLE001 -- not ours to judge: the gate refuses it
            return value
        ext = payload.get("extensions") if isinstance(payload, dict) else None
        if not (isinstance(ext, dict) and EXT in ext):
            return value
        ext = {k: v for k, v in ext.items() if k != EXT}
        if ext:
            payload["extensions"] = ext
        else:
            payload.pop("extensions")
        self.event("prepaid", "siwx_echo_stripped")
        return _enc(payload).encode()

    def _advertising(self, send: Any) -> Any:
        if not self.advertise:
            return send

        async def wrapped(message: Any) -> None:
            if message.get("type") == "http.response.start" and message.get("status") == 402:
                hdrs = list(message.get("headers", []))
                for i, (k, v) in enumerate(hdrs):
                    if k.lower() == b"payment-required":
                        try:
                            required = _b64json(v.decode())
                            required.setdefault("extensions", {})[EXT] = self._challenge()
                            hdrs[i] = (k, _enc(required).encode())
                        except Exception:  # noqa: BLE001 -- leave the 402 as it was
                            log.warning("siwx challenge not added", exc_info=True)
                        break
                message = {**message, "headers": hdrs}
            await send(message)

        return wrapped


async def _json(send: Any, status: int, body: dict[str, Any]) -> None:
    data = json.dumps(body).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(data)).encode())]})  # fmt: skip
    await send({"type": "http.response.body", "body": data})


async def _read_all(receive: Any) -> bytes:
    chunks, more = [], True
    while more:
        message = await receive()
        chunks.append(message.get("body", b""))
        more = message.get("more_body", False)
    return b"".join(chunks)


def _replay(body: bytes) -> Any:
    sent = False

    async def receive() -> Any:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return receive
