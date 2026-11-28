"""Inferrail Tech Stack: the technologies a website runs (CMS and site builders, frameworks,
hosting and CDN, analytics, advertising pixels, marketing and support tools, payments, consent,
security, auth, monitoring), each with the evidence that matched, so every detection can be
checked. Fingerprints are our own (tech_rules.py), matched against the page's HTML, response
headers and cookies.

A task for `service.create_app` (see `service.Task`): x402, MPP, prepaid credits and the API
marketplace rail. The page is read with Web Read's own reader (public addresses only, robots.txt,
size limits). Charged only when at least one technology is detected; a site that can't be read,
or one where nothing is recognised, is refused uncharged.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import sys
import time
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, WithJsonSchema, field_validator


def _rules() -> Any:
    key = "web_read_tech_rules"
    if key not in sys.modules:
        path = Path(__file__).with_name("tech_rules.py")
        spec = importlib.util.spec_from_file_location(key, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[key] = module
        spec.loader.exec_module(module)
    return sys.modules[key]


DESCRIPTION = (
    "Detect a website's tech stack: CMS and site builders, JavaScript frameworks, hosting and "
    "CDN, analytics, ad pixels, marketing, chat, payments, consent, security and auth (130+ "
    "technologies), each with the HTML, header or cookie evidence that matched. For lead lists "
    "by technology, competitor research and security reviews. Pay only when technologies are "
    "detected; a retry never pays twice."
)
MPP_DESCRIPTION = ("The technologies a website runs, with the evidence for each. Charged only "
                   "when something is detected.")  # fmt: skip
NOTE = ("Detections come from the page's HTML, response headers and cookies at checked_at, without "
        "running JavaScript; technologies loaded only by scripts at runtime may be missing. Each "
        "one lists the evidence that matched.")  # fmt: skip


class TechRequest(BaseModel):
    url: str = Field(..., min_length=3, max_length=2048,
                     description="A website or domain: https://example.com or example.com")
    request_id: Annotated[str | None, WithJsonSchema({"type": "string", "maxLength": 128})] = Field(
        None, max_length=128,
        description="Your id, echoed back. Retrying with the same url and request_id within the "
        "recovery window returns the paid result without a second charge.")  # fmt: skip

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        v = v.strip()
        if any(c in v for c in " \r\n\t"):
            raise ValueError("give a website URL or domain")
        return v if v.lower().startswith(("http://", "https://")) else f"https://{v}/"


OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "url": {"type": "string"},
        "final_url": {"type": "string"},
        "domain": {"type": "string"},
        "technologies": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "category": {"type": "string"},
            "evidence": {"type": "string"}}}},
        "categories": {"type": "object", "additionalProperties": {
            "type": "array", "items": {"type": "string"}}},
        "server": {"type": ["string", "null"]},
        "checked_at": {"type": "string"},
        "results_sha256": {"type": "string"},
    },
}  # fmt: skip


def _sha256(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def header_fetcher(fetch: Any, user_agent: str) -> Any:
    """Web Read's reader (unchanged), also keeping each response's headers and cookies."""

    class HeaderFetcher(fetch.Fetcher):  # type: ignore[name-defined,misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.headers: dict[str, dict[str, str]] = {}

        async def _get(self, url: str, limit: int) -> Any:
            response, body = await super()._get(url, limit)
            merged = dict(response.headers)
            merged["set-cookie"] = "; ".join(response.headers.get_list("set-cookie"))
            if len(self.headers) > 256:  # only the request in flight needs them
                self.headers.clear()
            self.headers[url] = merged
            return response, body

    return HeaderFetcher(user_agent, pdf=False)


def tech_task(service: Any, secret: bytes, reader: Any = None) -> Any:
    """The Tech Stack task for `service.create_app` (`service` is the loaded Web Read module)."""
    if len(secret) < 16:
        raise ValueError("tech_stack_retry_secret_too_short")
    rules = _rules()
    holder: dict[str, Any] = {"reader": reader}

    def get_reader() -> Any:
        if holder["reader"] is None:
            holder["reader"] = header_fetcher(service.fetch, service.Settings.user_agent)
        return holder["reader"]

    def idem(body: TechRequest) -> str:
        message = json.dumps([body.url, body.request_id or ""]).encode()
        return hmac.new(secret, message, hashlib.sha256).hexdigest()

    async def deliver(body: TechRequest, event: Callable[[str, str], None]
                      ) -> tuple[int, dict[str, Any]]:  # fmt: skip
        r = get_reader()
        try:
            got = await r.fetch(body.url)
        except service.fetch.Refused as exc:
            event("refused", exc.code)
            return service.refusal_status(exc), {"error": exc.code, "detail": exc.detail,
                                                 "charged": False}  # fmt: skip
        headers = getattr(r, "headers", {}).get(got.final_url, {})
        html = got.body.decode(got.encoding, "replace")
        tech = rules.detect(html, headers)
        if not tech:
            event("refused", "nothing_detected")
            return 404, {"error": "nothing_detected", "charged": False,
                         "detail": "no known technology was found in the page's HTML, headers "
                                   "or cookies"}  # fmt: skip
        by_cat: dict[str, list[str]] = defaultdict(list)
        for t in tech:
            by_cat[t["category"]].append(t["name"])
        result = {
            "url": body.url,
            "final_url": got.final_url,
            "domain": (urlsplit(got.final_url).hostname or "").removeprefix("www."),
            "technologies": tech,
            "categories": dict(by_cat),
            "server": headers.get("server"),
        }
        return 200, {**result, "note": NOTE,
                     "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                     "results_sha256": _sha256(result)}  # fmt: skip

    def example(price_usd: str) -> dict[str, Any]:
        tech = [{"name": "Next.js", "category": "JavaScript framework",
                 "evidence": "html: __NEXT_DATA__"},
                {"name": "Vercel", "category": "Hosting", "evidence": "header server: Vercel"},
                {"name": "Stripe", "category": "Payments", "evidence": "html: js.stripe.com"}]
        result = {"url": "https://example.com/", "final_url": "https://example.com/",
                  "domain": "example.com", "technologies": tech,
                  "categories": {"JavaScript framework": ["Next.js"], "Hosting": ["Vercel"],
                                 "Payments": ["Stripe"]}, "server": "Vercel"}
        return {**result, "note": NOTE, "checked_at": "2026-11-28T00:00:00Z",
                "results_sha256": _sha256(result),
                "receipt": {"payment_ref": "0xpayer:0xnonce", "price_usd": price_usd}}  # fmt: skip

    def guide(settings: Any) -> str:
        return (
            "# Inferrail Tech Stack\n\n"
            f"> {DESCRIPTION}\n\n"
            f'POST {settings.resource_url} with JSON {{"url": "example.com", '
            '"request_id": "..."}.\n'
            f"Price: ${settings.price_usd} per site where technologies are detected. The first "
            "response is HTTP 402.\n"
            + (
                f"Pay with x402 v2 exact, ${settings.price_usd} USDC on {settings.network} to "
                f"{settings.x402_recipient}: sign the 402 and repeat with PAYMENT-SIGNATURE.\n"
                if settings.x402
                else ""
            )
            + (
                f"Pay with MPP on Tempo (chain {settings.mpp.chain_id}): repeat the request with "
                "Authorization: Payment <credential>.\n"
                if settings.mpp
                else ""
            )
            + "HTTP 200 = technologies detected, each with category and evidence. 404 "
            "{error: nothing_detected}, a site that can't be read (422/502/504) and an invalid "
            f"request are not charged.\n{NOTE}\n"
            f"Lost the response? Send the same request and request_id again within "
            f"{settings.recovery_s // 60} minutes from the same wallet: no second charge.\n"
        )

    return service.Task(
        result_noun="site analysis",
        credits_ref="tech-stack",
        path="/v1/detect",
        request_model=TechRequest,
        service_name="Inferrail Tech Stack",
        listing_name="Website tech stack lookup",
        description=DESCRIPTION,
        mpp_description=MPP_DESCRIPTION,
        tags=["tech stack", "technology lookup", "builtwith alternative", "wappalyzer",
              "website analysis"],  # fmt: skip
        input_example={"url": "example.com"},
        output_example=example,
        output_schema=OUTPUT_SCHEMA,
        idem=idem,
        deliver=deliver,
        ledger_fields=lambda row: (None, None, None, len(row["technologies"]),
                                   row["results_sha256"]),  # fmt: skip
        guide=guide,
    )
