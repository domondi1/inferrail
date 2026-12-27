"""One Document per public web page or PDF, read through Inferrail's credit-paid Web Read route.

Each delivered page costs 2 credits ($0.002); a page that can't be read costs nothing.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable
from typing import Any

import httpx
from llama_index.core.readers.base import BasePydanticReader
from llama_index.core.schema import Document
from pydantic import Field, PrivateAttr

log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://inferrail-cost-gateway.onrender.com"
START_URL = DEFAULT_BASE_URL + "/hosted/v1/start"
KEPT = ("description", "canonical_url", "published_at", "modified_at", "language",
        "site_name")  # fmt: skip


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


class InferrailWebReader(BasePydanticReader):
    """Read public web pages and PDFs as markdown Documents, with what a citation needs in the
    metadata: source, title, authors, dates, language, content hash and retrieval time. A field
    the page doesn't state is left out. A page that can't be read raises InferrailError; with
    continue_on_failure=True it is logged and skipped instead."""

    is_remote: bool = True
    api_key: str | None = Field(default=None, exclude=True, repr=False)
    base_url: str = DEFAULT_BASE_URL
    timeout: float = 90.0
    continue_on_failure: bool = False
    _transport: Any = PrivateAttr(default=None)

    @classmethod
    def class_name(cls) -> str:
        return "InferrailWebReader"

    def lazy_load_data(self, urls: str | Iterable[str]) -> Iterable[Document]:
        key = _clean_key(self.api_key or os.environ.get("INFERRAIL_API_KEY", ""))
        if not key:
            raise InferrailError(401, "workspace_key_required", "set INFERRAIL_API_KEY (POST "
                                 f"{DEFAULT_BASE_URL}/hosted/v1/workspaces creates one)",
                                 charged=False)
        headers = {"authorization": f"Bearer {key}", "x-inferrail-source": "llama-index",
                   "user-agent": "llama-index-readers-inferrail/0.1.0"}  # fmt: skip
        with httpx.Client(timeout=self.timeout, transport=self._transport,
                          headers=headers) as client:  # fmt: skip
            for url in [urls] if isinstance(urls, str) else urls:
                try:
                    row = self._read(client, url)
                except InferrailError as exc:
                    # Without a key or credits every other page would fail too: always raise.
                    if not self.continue_on_failure or exc.status in (401, 402):
                        raise
                    log.warning("not loaded (%s): %s (%s)", exc.cost_note, url, exc)
                    continue
                yield self._document(row)

    def _read(self, client: httpx.Client, url: str) -> dict[str, Any]:
        try:
            r = client.post(self.base_url.rstrip("/") + "/read/credits/v1/page", json={"url": url})
        except httpx.HTTPError as exc:
            raise _unreached(exc) from exc
        return _row(r)

    def load_data(self, urls: str | Iterable[str]) -> list[Document]:
        return list(self.lazy_load_data(urls))

    @staticmethod
    def _document(row: dict[str, Any]) -> Document:
        meta = row.get("metadata") or {}
        kept = {
            "source": row.get("final_url") or row.get("url"),
            "title": row.get("title"),
            **{k: meta.get(k) for k in KEPT},
            "authors": ", ".join(meta.get("authors") or []),  # vector stores refuse lists
            "content_sha256": row.get("content_sha256"),
            "fetched_at": row.get("fetched_at"),
        }
        # The hash and the time are for citations; a model or an embedding gains nothing from them.
        hidden = ["content_sha256", "fetched_at"]
        return Document(text=str(row.get("content_markdown") or ""),
                        metadata={k: v for k, v in kept.items() if v},
                        excluded_embed_metadata_keys=hidden,
                        excluded_llm_metadata_keys=hidden)  # fmt: skip


def _error(r: httpx.Response) -> InferrailError:
    try:
        body = r.json()
    except ValueError:
        body = {}
    body = body if isinstance(body, dict) else {}
    charged = False if body.get("charged") is False else None
    detail = body.get("detail") or ""
    if isinstance(detail, list):  # a request the service couldn't validate, so nothing was charged
        detail = "; ".join(str(e.get("msg", e) if isinstance(e, dict) else e) for e in detail)
        charged = False
    code = str(body.get("error") or f"http_{r.status_code}")
    if code == "insufficient_credits":
        detail = (f"{body.get('credits_remaining', 0)} credits left, "
                  f"{body.get('credits_needed', '?')} needed; add credits at {START_URL}")
    return InferrailError(r.status_code, code, str(detail), charged)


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
