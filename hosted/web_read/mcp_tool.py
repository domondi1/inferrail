"""Web Read as a paid MCP tool: `read_page`, over MCP streamable HTTP (stateless, JSON).

Off unless `READ_MCP=1`. Payment uses the x402 MCP transport: a call without payment gets a
tool error carrying the x402 PaymentRequired (the same networks, receiving addresses and price
as the HTTP route); an x402 MCP client signs and repeats the call with the payment in
`_meta["x402/payment"]`. The SDK's payment wrapper verifies it, runs the tool, and settles only
when the tool succeeded; a refused or failed page cancels the payment, so it costs nothing.

Accounting is Web Read's own: the same x402 resource server (its after-settle hook marks the
ledger row settled), the same ledger and commerce events, and the same delivery code. The ledger
key is the payment's (EVM `payer:nonce`, Solana `payer:svm:<message hash>`), and one payment is
delivered at most once: presenting it again returns the stored result without fetching again.

A client that connects with an Inferrail workspace key (`Authorization: Bearer irw_...` or
`x-api-key`) and sends no payment uses that key's prepaid credits instead: the call is handed to
the credits route (`credits_rail.py`), which holds, charges, refunds and recovers as it does over
HTTP. Nothing is sold here: without credits the answer says so and nothing is charged. Such a call
never falls back to a payment: a wrong or empty key gets an error, not an x402 offer.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
from collections.abc import Callable
from typing import Annotated, Any

import httpx
from pydantic import Field

log = logging.getLogger("inferrail.web_read.mcp")
_KEY = re.compile(r"(?<![A-Za-z0-9_-])irw_[A-Za-z0-9_-]*")

TOOL_NAME = "read_page"
# Matches mcp/web-read/server.json (the MCP Registry entry for this remote server).
SERVER_VERSION = "1.2.7"
TOOL_DESCRIPTION = (
    "Read one public web page as clean, LLM-ready markdown (title, main text, headings, lists, "
    "links, tables) with the page's metadata (description, canonical URL, authors, published "
    "date, language), word count and a content hash. Paid per delivered page over x402; a "
    "blocked, missing, failing or refused page (including a bot check or a page with no text "
    "without JavaScript) costs nothing."
)


def build(
    *,
    settings: Any,
    facilitator: Any,
    make_server: Callable[[Any], Any],
    task: Any,
    ledger: Any,
    rec: Callable[..., None],
    payment_ref: Callable[[Any], tuple[str, str] | None],
    paid_network: Callable[[Any, str], str],
    commerce_events: Any,
    credits_app: Callable[[], Any] = lambda: None,
    price_note: str = "",
) -> Any:
    """The MCPServer (call `.streamable_http_app(...)` and run `.session_manager`)."""
    from mcp.server.mcpserver import Context, MCPServer
    from mcp.types import CallToolResult, TextContent, ToolAnnotations
    from x402.extensions.bazaar import (
        DeclareMcpDiscoveryConfig,
        OutputConfig,
        declare_mcp_discovery_extension,
    )
    from x402.http.types import PaymentOption
    from x402.mcp import MCP_PAYMENT_META_KEY, MCPToolResult
    from x402.mcp.server_async import PaymentWrapperConfig, create_payment_wrapper
    from x402.mcp.utils import extract_payment_from_meta
    from x402.schemas import ResourceInfo

    # Its own resource server (same schemes and settle accounting as the HTTP route) over a
    # facilitator adapter: the MCP payment wrapper turns any facilitator exception into an opaque
    # "Internal Server Error", while the CDP facilitator answers an invalid payment with HTTP 400.
    tool_name = getattr(task, "mcp_tool", None) or TOOL_NAME
    tool_description = getattr(task, "mcp_description", None) or TOOL_DESCRIPTION
    schema = task.request_model.model_json_schema()
    example = task.output_example(settings.price_usd)
    resource = ResourceInfo(
        url=f"mcp://tool/{tool_name}",
        description=tool_description,
        mime_type="application/json",
        service_name=task.service_name,
        tags=list(task.tags)[:5],
        icon_url=settings.icon_url,
    )
    server = make_server(McpFacilitator(facilitator, ledger), resource)
    extensions = declare_mcp_discovery_extension(
        DeclareMcpDiscoveryConfig(
            tool_name=tool_name,
            description=tool_description,
            input_schema=schema,
            example=task.input_example,
            output=OutputConfig(example=example),
        )
    )
    state: dict[str, Any] = {}
    lock = asyncio.Lock()

    async def paid() -> Any:
        """The payment-wrapped handler, built once the facilitator's support is known."""
        async with lock:
            if "wrapped" not in state:
                if not getattr(server, "_initialized", False):
                    await asyncio.to_thread(server.initialize)
                accepts = []
                for network, pay_to in settings.accepted():
                    accepts += server.build_payment_requirements(
                        PaymentOption(
                            scheme="exact",
                            pay_to=pay_to,
                            price=f"${settings.price_usd}",
                            network=network,
                        )  # fmt: skip
                    )
                wrap = create_payment_wrapper(
                    server,
                    PaymentWrapperConfig(accepts=accepts, resource=resource, extensions=extensions),
                )
                state["wrapped"] = wrap(deliver)
        return state["wrapped"]

    async def deliver(args: dict[str, Any], context: Any) -> MCPToolResult:
        payload = extract_payment_from_meta(
            {"name": TOOL_NAME, "arguments": args, "_meta": getattr(context, "meta", {}) or {}}
        )
        ref = payment_ref(payload) if payload is not None else None
        if ref is None:  # the wrapper only calls us after a verified payment; be strict anyway
            return _error({"error": "payment_unreadable", "charged": False})
        used, stored = ledger.result_for(ref[0])
        if used:  # the same payment again: never fetched or charged twice
            if stored:
                return _ok(json.loads(stored))
            return _error({"error": "payment_already_used", "charged": False})
        try:
            body = task.request_model(**args)
        except Exception:
            return _error({"error": "invalid_request", "charged": False})
        mine = {
            "network": paid_network(payload, settings.network),
            "purchase_id": commerce_events.purchase_id("ledger", ref[0]),
            "ledger_key": ref[0], "payer": ref[1], "client": "mcp",
            "request_key": commerce_events.request_key(getattr(body, "request_id", None)),
        }  # fmt: skip
        rec("payment_verified", "x402", **mine)
        rec("delivery_started", "x402", **mine)
        status, row = await task.deliver(body, ledger.event)
        if status != 200:
            rec("delivery_failed", "x402", code=f"http_{status}", **mine)
            return _error(row)
        row["receipt"] = {
            "payment_ref": ref[0], "price_usd": settings.price_usd,
            "request_id": getattr(body, "request_id", None),
        }  # fmt: skip
        ledger.delivered(
            ref[0], ref[1], task.ledger_fields(row), settings.price_usd, task.idem(body),
            json.dumps(row),
        )  # fmt: skip
        rec("delivered", "x402", amount_atomic=int(float(settings.price_usd) * 1_000_000),
            asset="USDC", **mine)  # fmt: skip
        return _ok(row)

    def _ok(row: dict[str, Any]) -> MCPToolResult:
        return MCPToolResult(content=[{"type": "text", "text": json.dumps(row)}],
                             structured_content=row)  # fmt: skip

    def _error(row: dict[str, Any]) -> MCPToolResult:
        return MCPToolResult(content=[{"type": "text", "text": json.dumps(row)}], is_error=True,
                             structured_content=row)  # fmt: skip

    mcp = MCPServer(
        name=getattr(task, "mcp_server_name", None) or "inferrail-web-read",
        title=getattr(task, "mcp_title", None) or "Inferrail Web Read",
        description=tool_description,
        website_url="https://tryinferrail.com",
        version=SERVER_VERSION,
    )

    async def call(args: dict[str, Any], ctx: Any) -> CallToolResult:
        meta_obj = ctx.request_context.meta
        if hasattr(meta_obj, "model_dump"):
            meta = meta_obj.model_dump(by_alias=True, exclude_none=True)
        else:  # MCP 2.x hands `_meta` over as a plain mapping
            meta = dict(meta_obj or {})
        key = _workspace_key(getattr(ctx.request_context, "request", None))
        if key and MCP_PAYMENT_META_KEY not in meta:
            row, ok = await _from_credits(credits_app(), task.path, key, args)
            return CallToolResult(
                content=[TextContent(type="text", text=json.dumps(row))],
                isError=not ok, structuredContent=row,
            )  # fmt: skip
        wrapped = await paid()
        result = await wrapped(args, {"_meta": meta, "toolName": tool_name})
        return CallToolResult(
            content=[TextContent(type="text", text=c.get("text", "")) for c in result.content],
            isError=bool(result.is_error),
            structuredContent=result.structured_content,
            _meta=result.meta or None,
        )

    async def read_page(url: str, ctx: Context, request_id: str | None = None) -> CallToolResult:
        """Read one public web page as clean markdown. Paid per delivered page over x402."""
        return await call({"url": url, **({"request_id": request_id} if request_id else {})}, ctx)

    # Real types, not postponed strings: MCPServer reads them to build the tool's input schema
    # and to inject the request context (which carries the x402 payment in `_meta`).
    read_page.__annotations__ = {
        "url": str, "ctx": Context, "request_id": str | None, "return": CallToolResult,
    }  # fmt: skip
    tool: Any = read_page
    fields = task.request_model.model_fields
    if "url" not in fields:  # not a page reader: the inputs are the task's own request fields

        async def tool(**kwargs: Any) -> CallToolResult:
            ctx = kwargs.pop("ctx")
            return await call({k: v for k, v in kwargs.items() if v is not None}, ctx)

        keyword = inspect.Parameter.KEYWORD_ONLY
        params = [inspect.Parameter("ctx", keyword, annotation=Context)] + [
            inspect.Parameter(
                name, keyword,
                default=inspect.Parameter.empty if f.is_required() else f.default,
                annotation=Annotated[f.annotation, Field(description=f.description)],
            )
            for name, f in fields.items()
        ]  # fmt: skip
        tool.__signature__ = inspect.Signature(params, return_annotation=CallToolResult)
        tool.__annotations__ = {p.name: p.annotation for p in params} | {"return": CallToolResult}
    # Not read-only: a delivered result can use a payment or credits, so clients may ask first.
    hints = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)
    title = getattr(task, "mcp_title", None) or "Inferrail Web Read"
    mcp.add_tool(
        tool, name=tool_name, title=title, annotations=hints,
        description=f"{tool_description}{price_note} If you are connected with an Inferrail key, "
                    "it uses that key's prepaid credits instead: no wallet or payment is needed.",
    )  # fmt: skip
    return mcp


def _workspace_key(request: Any) -> str | None:
    """The Inferrail key a client connected with, if any, however the header was written: people
    paste it without `Bearer`, with quotes, or with `Bearer` in x-api-key. Any other credential
    is ignored."""
    headers = getattr(request, "headers", None) or {}
    for name in ("authorization", "x-api-key"):
        found = _KEY.search(headers.get(name, ""))
        if found:
            return found.group()
    return None


async def _from_credits(
    app: Any, path: str, key: str, args: dict[str, Any]
) -> tuple[dict[str, Any], bool]:
    """The credits route's own answer to the same request, asked for in-process."""
    if app is None:
        return {"error": "credits_unavailable", "charged": False,
                "detail": "this server doesn't take credits; connect without the key to pay "
                          "per result"}, False  # fmt: skip
    headers = {"authorization": f"Bearer {key}", "x-inferrail-source": "mcp-hosted"}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://credits") as client:
        try:
            r = await client.post(path, json=args, headers=headers, timeout=None)
            if r.status_code == 422:
                return {"error": "invalid_request", "charged": False}, False
            return r.json(), r.status_code == 200
        except Exception as error:  # the route releases held credits unless it billed them
            log.error("credits call failed: %s", type(error).__name__)  # never the request
            return {"error": "internal_error", "charged": False}, False


_FACILITATOR_ERROR = re.compile(r"Facilitator (verify|settle) failed \((\d{3})\): (.*)", re.S)


def _facilitator_answer(error: Exception) -> tuple[int, dict[str, Any]] | None:
    """(HTTP status, JSON body) from the SDK's facilitator-error message, or None."""
    m = _FACILITATOR_ERROR.match(str(error))
    if not m:
        return None
    try:
        body = json.loads(m.group(3))
    except ValueError:
        body = {}
    return int(m.group(2)), body if isinstance(body, dict) else {}


class McpFacilitator:
    """The configured facilitator, with its error answers returned as results (MCP only).

    A 4xx answer to verify becomes an invalid VerifyResponse carrying the facilitator's own
    reason, and to settle a failed SettleResponse, so the buyer gets the x402 PaymentRequired
    or settlement-failed result instead of an opaque error. 5xx and transport errors become
    `facilitator_unavailable` the same way. Nothing is ever settled by this adapter's choice:
    it only reports. Each verify is also counted in the ledger's events (client `mcp`)."""

    def __init__(self, inner: Any, ledger: Any) -> None:
        self._inner = inner
        self._ledger = ledger

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def get_supported(self) -> Any:
        return self._inner.get_supported()

    def _count(self, kind: str, code: str = "") -> None:
        try:
            self._ledger.event(kind, code)
        except Exception:  # noqa: BLE001 - counting never affects a payment
            pass

    async def verify(self, payload: Any, requirements: Any) -> Any:
        from x402.schemas import VerifyResponse

        self._count("payment_attempt", "mcp")
        try:
            result = await self._inner.verify(payload, requirements)
        except Exception as error:  # noqa: BLE001
            status, body = _facilitator_answer(error) or (0, {})
            reason = body.get("invalidReason") if 400 <= status < 500 else None
            result = VerifyResponse(
                is_valid=False,
                invalid_reason=str(reason or "facilitator_unavailable"),
                invalid_message=str(body.get("invalidMessage") or "")[:200] or None,
                payer=body.get("payer"),
            )
        if not getattr(result, "is_valid", False):
            self._count("payment_rejected", "mcp")
            self._count("attempt_failed", f"mcp:{getattr(result, 'invalid_reason', '')}"[:60])
        return result

    async def settle(self, payload: Any, requirements: Any) -> Any:
        from x402.schemas.responses import SettleResponse

        try:
            return await self._inner.settle(payload, requirements)
        except Exception as error:  # noqa: BLE001
            status, body = _facilitator_answer(error) or (0, {})
            reason = body.get("errorReason") if 400 <= status < 500 else None
            self._count("attempt_failed", f"mcp:settle:{reason or 'facilitator_unavailable'}"[:60])
            return SettleResponse(
                success=False,
                error_reason=str(reason or "facilitator_unavailable"),
                transaction="",
                network=str(getattr(requirements, "network", "")),
                payer=body.get("payer"),
            )
