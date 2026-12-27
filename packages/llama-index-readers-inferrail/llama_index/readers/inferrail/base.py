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
KEPT = ("description", "canonical_url", "authors", "published_at", "modified_at", "language",
        "site_name")  # fmt: skip


class InferrailError(Exception):
    """A page that wasn't served. Nothing was charged for it."""

    def __init__(self, status: int, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.status, self.code, self.detail = status, code, detail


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
        key = self.api_key or os.environ.get("INFERRAIL_API_KEY", "")
        if not key:
            raise InferrailError(401, "workspace_key_required", "set INFERRAIL_API_KEY (POST "
                                 f"{DEFAULT_BASE_URL}/hosted/v1/workspaces creates one)")
        headers = {"authorization": f"Bearer {key}", "x-inferrail-source": "llama-index",
                   "user-agent": "llama-index-readers-inferrail/0.1.0"}  # fmt: skip
        with httpx.Client(timeout=self.timeout, transport=self._transport,
                          headers=headers) as client:  # fmt: skip
            for url in [urls] if isinstance(urls, str) else urls:
                r = client.post(self.base_url.rstrip("/") + "/read/credits/v1/page",
                                json={"url": url})  # fmt: skip
                if r.status_code == 200:
                    yield self._document(r.json())
                    continue
                exc = _error(r)
                # Without a key or credits every other page would fail too: always raise.
                if not self.continue_on_failure or exc.status in (401, 402):
                    raise exc
                log.warning("not loaded, nothing charged: %s (%s)", url, exc)

    def load_data(self, urls: str | Iterable[str]) -> list[Document]:
        return list(self.lazy_load_data(urls))

    @staticmethod
    def _document(row: dict[str, Any]) -> Document:
        meta = row.get("metadata") or {}
        kept = {
            "source": row.get("final_url") or row.get("url"),
            "title": row.get("title"),
            **{k: meta.get(k) for k in KEPT},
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
    detail = body.get("detail") or ""
    if isinstance(detail, list):  # a request the service couldn't validate
        detail = "; ".join(str(e.get("msg", e)) for e in detail)
    return InferrailError(r.status_code, str(body.get("error") or f"http_{r.status_code}"),
                          str(detail))  # fmt: skip
