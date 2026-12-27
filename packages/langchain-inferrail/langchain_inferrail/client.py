"""A small client for Inferrail's credit-paid tools: one API key, one prepaid balance.

Each delivered result costs credits (2 credits = $0.002 for a page, package check or domain
lookup); a request that can't be served costs nothing, and the same `request_id` within the
recovery window returns the paid result again without a second charge.
"""

from __future__ import annotations

import os
from typing import Any

import httpx

DEFAULT_BASE_URL = "https://inferrail-cost-gateway.onrender.com"
START_URL = DEFAULT_BASE_URL + "/hosted/v1/start"
SOURCE = "langchain"


class InferrailError(Exception):
    """A request that wasn't served. `charged` is False when the service said nothing was charged,
    and None when that isn't known, for example after a timeout; the same request sent again
    within 10 minutes is never charged twice."""

    def __init__(self, status: int, code: str, detail: str = "", charged: bool | None = None
                 ) -> None:  # fmt: skip
        super().__init__(f"{code}: {detail}" if detail else code)
        self.status, self.code, self.detail, self.charged = status, code, detail, charged

    @property
    def cost_note(self) -> str:
        return ("nothing was charged" if self.charged is False else
                "charge unknown; the same request within 10 minutes is not charged twice")


def _error(r: httpx.Response) -> InferrailError:
    try:
        body = r.json()
    except ValueError:
        body = {}
    body = body if isinstance(body, dict) else {}
    charged = False if body.get("charged") is False else None
    detail = body.get("detail") or ""
    if isinstance(detail, list):  # FastAPI validation errors: refused before any charge
        detail = "; ".join(str(e.get("msg", e) if isinstance(e, dict) else e) for e in detail)
        return InferrailError(r.status_code, "invalid_request", detail, charged=False)
    code, detail = str(body.get("error") or f"http_{r.status_code}"), str(detail)
    if code == "insufficient_credits":
        detail = (f"{body.get('credits_remaining', 0)} credits left, "
                  f"{body.get('credits_needed', '?')} needed; add credits at {START_URL}")
    if code == "workspace_key_required":
        detail = f"{detail or 'API key missing or invalid'}; create a key at {START_URL}"
    return InferrailError(r.status_code, code, detail, charged)


def _clean_key(key: str) -> str:
    """The key without stray spaces. A key that can't go in a header is refused without showing it:
    the HTTP library's own error would print it."""
    key = key.strip()
    if not key.isascii() or not key.isprintable() or " " in key:
        raise InferrailError(401, "workspace_key_required", "the API key holds characters a key "
                             "never has; copy it again", charged=False)  # fmt: skip
    return key


def _row(r: httpx.Response) -> dict[str, Any]:
    if r.status_code != 200:
        raise _error(r)
    try:
        row = r.json()
    except ValueError:
        row = None
    if not isinstance(row, dict) or not row:
        raise InferrailError(r.status_code, "bad_answer", "the answer was not a JSON result")
    return row


def _unreached(exc: httpx.HTTPError) -> InferrailError:
    return InferrailError(0, "no_answer", f"{type(exc).__name__}: {exc}")


class InferrailClient:
    """Sync and async calls to the credit-paid routes. `api_key` defaults to INFERRAIL_API_KEY."""

    def __init__(self, api_key: str | None = None, base_url: str | None = None,
                 timeout: float = 90.0, transport: Any = None) -> None:  # fmt: skip
        self.api_key = _clean_key(api_key or os.environ.get("INFERRAIL_API_KEY", ""))
        self.base_url = (base_url or os.environ.get("INFERRAIL_BASE_URL") or DEFAULT_BASE_URL
                         ).rstrip("/")  # fmt: skip
        self.timeout = timeout
        self._transport = transport

    def _headers(self) -> dict[str, str]:
        if not self.api_key:
            raise InferrailError(401, "workspace_key_required",
                                 f"set INFERRAIL_API_KEY (create a key at {START_URL})",
                                 charged=False)
        return {"authorization": f"Bearer {self.api_key}", "x-inferrail-source": SOURCE,
                "user-agent": "langchain-inferrail/0.1.0"}  # fmt: skip

    def _client(self) -> httpx.Client:
        return httpx.Client(timeout=self.timeout, transport=self._transport)

    def _aclient(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=self.timeout, transport=self._transport)

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            with self._client() as c:
                r = c.post(self.base_url + path, json=body, headers=self._headers())
        except httpx.HTTPError as exc:
            raise _unreached(exc) from exc
        return _row(r)

    async def _apost(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            async with self._aclient() as c:
                r = await c.post(self.base_url + path, json=body, headers=self._headers())
        except httpx.HTTPError as exc:
            raise _unreached(exc) from exc
        return _row(r)

    # -- the tools ------------------------------------------------------------------------------
    @staticmethod
    def _page(url: str, request_id: str | None) -> dict[str, Any]:
        return {"url": url, **({"request_id": request_id} if request_id else {})}

    def read_page(self, url: str, request_id: str | None = None) -> dict[str, Any]:
        return self._post("/read/credits/v1/page", self._page(url, request_id))

    async def aread_page(self, url: str, request_id: str | None = None) -> dict[str, Any]:
        return await self._apost("/read/credits/v1/page", self._page(url, request_id))

    def check_packages(self, packages: list[dict[str, str]]) -> dict[str, Any]:
        return self._post("/pkg/credits/v1/check", {"packages": packages})

    async def acheck_packages(self, packages: list[dict[str, str]]) -> dict[str, Any]:
        return await self._apost("/pkg/credits/v1/check", {"packages": packages})

    def lookup_domain(self, domain: str, registration: bool = True) -> dict[str, Any]:
        return self._post("/domain/credits/v1/lookup",
                          {"domain": domain, "registration": registration})

    async def alookup_domain(self, domain: str, registration: bool = True) -> dict[str, Any]:
        return await self._apost("/domain/credits/v1/lookup",
                                 {"domain": domain, "registration": registration})

    def balance(self) -> int:
        try:
            with self._client() as c:
                r = c.get(self.base_url + "/hosted/v1/workspace", headers=self._headers())
        except httpx.HTTPError as exc:
            raise _unreached(exc) from exc
        return int(_row(r).get("credits_remaining", 0))
