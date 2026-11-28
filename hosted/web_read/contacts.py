"""Inferrail Contact Finder: the emails, phone numbers and social profiles a website publishes,
from its contact, about, team and imprint pages first, each with the page it was found on, and
each email checked (syntax, mail server, disposable, role, free provider). Nothing is guessed:
only what the site itself publishes is returned.

A task for `service.create_app` (see `service.Task`): x402, MPP, prepaid credits and the API
marketplace rail. Pages are read with Web Read's own reader (public addresses only, robots.txt,
size and time limits), at most 2 at a time per site. No mailbox is ever probed (no SMTP); a
mail server is checked by its MX records over DNS-over-HTTPS. Charged only when contacts are
found; a site with none, or one that can't be read, is refused uncharged.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib.util
import json
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, cast
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, WithJsonSchema, field_validator

HERE = Path(__file__).parent
DOH_URL = "https://cloudflare-dns.com/dns-query"
PER_SITE = 2
TEXT_TYPES = ("text/html", "application/xhtml+xml")

_LOCAL = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
EMAIL_RE = re.compile(
    rf"^(?P<local>{_LOCAL})@(?P<domain>(?:{_LABEL}\.)+[A-Za-z]{{2,63}})$"
)

ROLE_LOCALS = frozenset(
    [
        "abuse",
        "admin",
        "administrator",
        "billing",
        "careers",
        "contact",
        "enquiries",
        "help",
        "hello",
        "hostmaster",
        "hr",
        "info",
        "inquiries",
        "jobs",
        "legal",
        "mail",
        "marketing",
        "media",
        "no-reply",
        "noc",
        "noreply",
        "office",
        "orders",
        "postmaster",
        "press",
        "privacy",
        "recruitment",
        "root",
        "sales",
        "security",
        "service",
        "support",
        "team",
        "webmaster",
    ]
)
FREE_PROVIDERS = frozenset(
    [
        "aol.com",
        "gmail.com",
        "googlemail.com",
        "gmx.com",
        "gmx.de",
        "hotmail.com",
        "icloud.com",
        "live.com",
        "mail.com",
        "mail.ru",
        "me.com",
        "msn.com",
        "outlook.com",
        "proton.me",
        "protonmail.com",
        "qq.com",
        "yahoo.com",
        "yandex.ru",
        "yandex.com",
        "zoho.com",
        "163.com",
        "126.com",
        "web.de",
    ]
)




def _parse_module() -> Any:
    key = "web_read_contact_parse"
    if key not in sys.modules:
        spec = importlib.util.spec_from_file_location(key, HERE / "contact_parse.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[key] = module
        spec.loader.exec_module(module)
    return sys.modules[key]


def load_disposable(path: Path = HERE / "data" / "disposable_domains.txt") -> frozenset[str]:
    """A public CC0 list of disposable-email domains."""
    if not path.exists():
        return frozenset()
    return frozenset(x.strip().lower() for x in path.read_text().splitlines() if x.strip())


DESCRIPTION = (
    "Find the contact details a company website publishes: emails, phone numbers and social "
    "profiles, from its contact, about, team and imprint pages, each with the page it was found "
    "on. Every email is checked for syntax, a mail server (MX), disposable and role addresses. "
    "For lead lists and CRM enrichment. Pay only when contacts are found; a retry never pays twice."
)
MPP_DESCRIPTION = ("Emails, phones and social profiles a website publishes, each email checked. "
                   "Charged only when contacts are found.")  # fmt: skip
NOTE = ("Only what the site publishes is returned, with the page it was found on. Emails are "
        "checked by syntax and the domain's MX records; no mailbox is probed. Use contact data "
        "lawfully: respect each site's terms and anti-spam and data-protection law.")  # fmt: skip


class ContactsRequest(BaseModel):
    url: str = Field(..., min_length=3, max_length=2048,
                     description="A website or domain: https://example.com or example.com")
    max_pages: int = Field(8, ge=1, le=20, description="Most pages to read on the site (1-20)")
    request_id: Annotated[str | None, WithJsonSchema({"type": "string", "maxLength": 128})] = Field(
        None, max_length=128,
        description="Your id, echoed back. Retrying with the same request and request_id within "
        "the recovery window returns the paid result without a second charge.")  # fmt: skip

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        v = v.strip()
        if any(c in v for c in " \r\n\t"):
            raise ValueError("give a website URL or domain")
        return v if v.lower().startswith(("http://", "https://")) else f"https://{v}/"


EMAIL_ROW = {"type": "object", "properties": {
    "email": {"type": "string"}, "source_url": {"type": "string"},
    "same_domain": {"type": "boolean"}, "valid_syntax": {"type": "boolean"},
    "has_mail_server": {"type": ["boolean", "null"]}, "is_role": {"type": "boolean"},
    "is_disposable": {"type": "boolean"}, "is_free_provider": {"type": "boolean"}}}  # fmt: skip
OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "url": {"type": "string"},
        "domain": {"type": "string"},
        "emails": {"type": "array", "items": EMAIL_ROW},
        "phones": {"type": "array", "items": {"type": "object", "properties": {
            "phone": {"type": "string"}, "source_url": {"type": "string"}}}},
        "socials": {"type": "object", "additionalProperties": {
            "type": "array", "items": {"type": "string"}}},
        "pages_read": {"type": "integer"},
        "checked_at": {"type": "string"},
        "results_sha256": {"type": "string"},
    },
}  # fmt: skip


def _sha256(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


async def has_mail_server(domain: str, client: Any, cache: dict[str, bool | None]) -> bool | None:
    """True when the domain publishes a usable MX (or, with none, an address: RFC 5321 implicit
    MX); False for a null MX or no such domain; None when the resolver couldn't say."""
    if domain in cache:
        return cache[domain]
    answer: bool | None = None
    try:
        r = await client.get(DOH_URL, params={"name": domain, "type": "MX"},
                             headers={"accept": "application/dns-json"}, timeout=6.0)  # fmt: skip
        data = r.json() if r.status_code == 200 else None
    except Exception:  # noqa: BLE001 - "couldn't say", never "no"
        data = None
    if data is not None:
        if data.get("Status") == 3:
            answer = False
        else:
            mx = [a.get("data", "") for a in data.get("Answer") or [] if a.get("type") == 15]
            if mx:
                answer = not all(re.fullmatch(r"0\s+\.?", m.strip()) for m in mx)
            else:
                try:
                    a = await client.get(DOH_URL, params={"name": domain, "type": "A"},
                                         headers={"accept": "application/dns-json"},
                                         timeout=6.0)  # fmt: skip
                    answer = bool(a.json().get("Answer")) if a.status_code == 200 else None
                except Exception:  # noqa: BLE001
                    answer = None
    if len(cache) > 1024:
        cache.clear()
    cache[domain] = answer
    return answer


async def find(
    site: str, reader: Any, fetch: Any, max_pages: int, client: Any,
    disposable: frozenset[str], mx_cache: dict[str, bool | None],
) -> dict[str, Any]:
    """Read up to `max_pages` pages of one site, contact-like pages first, and collect what it
    publishes."""
    c = _parse_module()
    sem = asyncio.Semaphore(PER_SITE)
    emails: dict[str, str] = {}
    phones: dict[str, str] = {}
    socials: dict[str, list[str]] = {}
    read, attempted, errors = 0, 0, []
    queue, seen = [site], {site}
    host = (urlsplit(site).hostname or "").lower().removeprefix("www.")

    async def one(url: str) -> list[str]:
        nonlocal read
        async with sem:
            try:
                got = await reader.fetch(url)
            except fetch.Refused as exc:
                errors.append(exc)
                return []
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
                return []
        if got.content_type not in TEXT_TYPES:
            return []
        read += 1
        html = got.body.decode(got.encoding, "replace")
        hrefs, text = c.parse(html)
        for e in c.emails_in(hrefs, text):
            emails.setdefault(e, got.final_url)
        for p in c.phones_in(hrefs):
            phones.setdefault(p, got.final_url)
        for k, urls in c.socials_in(hrefs, got.final_url).items():
            socials.setdefault(k, [])
            socials[k] += [u for u in urls if u not in socials[k]]
        return cast(list[str], c.internal_links(hrefs, got.final_url))

    while queue and attempted < max_pages:
        room = max_pages - attempted
        batch, queue = queue[:room], queue[room:]
        attempted += len(batch)
        for links in await asyncio.gather(*(one(u) for u in batch)):
            for link in links:
                if link not in seen:
                    seen.add(link)
                    queue.append(link)
        queue.sort(key=lambda u: 0 if c.CONTACT_HINTS.search(urlsplit(u).path) else 1)

    checked = []
    for e, source in emails.items():
        m = EMAIL_RE.match(e)
        local, domain = (m["local"], m["domain"].lower()) if m else ("", e.rsplit("@", 1)[-1])
        checked.append({
            "email": e, "source_url": source,
            "same_domain": domain == host or domain.endswith("." + host)
            or host.endswith("." + domain),
            "valid_syntax": bool(m),
            "has_mail_server": await has_mail_server(domain, client, mx_cache) if m else False,
            "is_role": local.lower() in ROLE_LOCALS, "is_disposable": domain in disposable,
            "is_free_provider": domain in FREE_PROVIDERS,
        })  # fmt: skip
    checked.sort(key=lambda x: (not x["same_domain"], x["is_role"], x["email"]))
    return {
        "url": site, "domain": host, "emails": checked,
        "phones": [{"phone": p, "source_url": s} for p, s in phones.items()],
        "socials": socials, "pages_read": read, "errors": errors,
    }  # fmt: skip


def contacts_task(service: Any, secret: bytes, reader: Any = None, client: Any = None) -> Any:
    """The Contact Finder task for `service.create_app` (`service` is the loaded Web Read
    module). `reader` and `client` (httpx, for DNS) are injected in tests."""
    if len(secret) < 16:
        raise ValueError("contact_finder_retry_secret_too_short")
    disposable = load_disposable()
    mx_cache: dict[str, bool | None] = {}
    holder: dict[str, Any] = {"reader": reader, "client": client}
    gate = asyncio.Semaphore(6)  # sites in flight at once, across all buyers

    def get_reader() -> Any:
        if holder["reader"] is None:
            holder["reader"] = service.fetch.Fetcher(service.Settings.user_agent, pdf=False)
        return holder["reader"]

    def http() -> Any:
        if holder["client"] is None:
            import httpx

            holder["client"] = httpx.AsyncClient(headers={"user-agent": "InferrailContacts/1.0"})
        return holder["client"]

    def idem(body: ContactsRequest) -> str:
        message = json.dumps([body.url, body.max_pages, body.request_id or ""]).encode()
        return hmac.new(secret, message, hashlib.sha256).hexdigest()

    async def deliver(body: ContactsRequest, event: Callable[[str, str], None]
                      ) -> tuple[int, dict[str, Any]]:  # fmt: skip
        async with gate:
            row = await find(body.url, get_reader(), service.fetch, body.max_pages, http(),
                             disposable, mx_cache)  # fmt: skip
        errors = row.pop("errors")
        if not row["pages_read"]:
            first = errors[0] if errors else None
            if isinstance(first, service.fetch.Refused):
                event("refused", first.code)
                return service.refusal_status(first), {"error": first.code,
                                                       "detail": first.detail, "charged": False}
            event("refused", "unreadable")
            return 502, {"error": "unreadable", "charged": False,
                         "detail": "the site could not be read"}  # fmt: skip
        if not (row["emails"] or row["phones"]):
            event("refused", "nothing_found")
            return 404, {"error": "nothing_found", "charged": False,
                         "pages_read": row["pages_read"],
                         "detail": "no email or phone number was published on the pages read"}
        result = dict(row)
        return 200, {**result, "note": NOTE,
                     "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                     "results_sha256": _sha256(result)}  # fmt: skip

    def example(price_usd: str) -> dict[str, Any]:
        result = {"url": "https://example.com/", "domain": "example.com",
                  "emails": [{"email": "sales@example.com",
                              "source_url": "https://example.com/contact", "same_domain": True,
                              "valid_syntax": True, "has_mail_server": True, "is_role": True,
                              "is_disposable": False, "is_free_provider": False}],
                  "phones": [{"phone": "+1 415 555 0100",
                              "source_url": "https://example.com/contact"}],
                  "socials": {"linkedin": ["https://www.linkedin.com/company/example"]},
                  "pages_read": 6}  # fmt: skip
        return {**result, "note": NOTE, "checked_at": "2026-11-28T00:00:00Z",
                "results_sha256": _sha256(result),
                "receipt": {"payment_ref": "0xpayer:0xnonce", "price_usd": price_usd}}  # fmt: skip

    def guide(settings: Any) -> str:
        return (
            "# Inferrail Contact Finder\n\n"
            f"> {DESCRIPTION}\n\n"
            f'POST {settings.resource_url} with JSON {{"url": "example.com", '
            '"request_id": "..."}. Optional: "max_pages" (1-20, default 8).\n'
            f"Price: ${settings.price_usd} per site where contacts are found. The first response "
            "is HTTP 402.\n"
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
            + "HTTP 200 = contacts found. 404 {error: nothing_found}, a site that can't be read "
            f"and an invalid request are not charged.\n{NOTE}\n"
            f"Lost the response? Send the same request and request_id again within "
            f"{settings.recovery_s // 60} minutes from the same wallet: no second charge.\n"
        )

    return service.Task(
        result_noun="site with contacts",
        credits_ref="contact-finder",
        path="/v1/find",
        request_model=ContactsRequest,
        service_name="Inferrail Contact Finder",
        listing_name="Website contact finder",
        description=DESCRIPTION,
        mpp_description=MPP_DESCRIPTION,
        tags=["contact finder", "email finder", "lead generation", "phone numbers",
              "company contacts"],  # fmt: skip
        input_example={"url": "example.com"},
        output_example=example,
        output_schema=OUTPUT_SCHEMA,
        idem=idem,
        deliver=deliver,
        ledger_fields=lambda row: (None, None, None, len(row["emails"]) + len(row["phones"]),
                                   row["results_sha256"]),  # fmt: skip
        guide=guide,
    )
