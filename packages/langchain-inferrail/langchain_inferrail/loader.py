"""A LangChain document loader over Web Read: one Document per page or PDF."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterable, Iterator
from typing import Any

from langchain_core.document_loaders import BaseLoader
from langchain_core.documents import Document

from .client import InferrailClient, InferrailError

log = logging.getLogger(__name__)


class InferrailLoader(BaseLoader):
    """Load public web pages and PDFs as markdown Documents, with what a citation needs in the
    metadata: source, title, authors, dates, language, content hash and retrieval time. A field
    the page doesn't state is left out. A page that can't be read costs nothing and raises
    InferrailError; with continue_on_failure=True it is logged and skipped instead."""

    def __init__(self, urls: str | Iterable[str], *, api_key: str | None = None,
                 base_url: str | None = None, continue_on_failure: bool = False,
                 client: InferrailClient | None = None) -> None:  # fmt: skip
        self.urls = [urls] if isinstance(urls, str) else list(urls)
        self.continue_on_failure = continue_on_failure
        self._client = client or InferrailClient(api_key=api_key, base_url=base_url)

    @staticmethod
    def _document(row: dict[str, Any]) -> Document:
        meta = row.get("metadata") or {}
        kept = {
            "source": row.get("final_url") or row.get("url"),
            "title": row.get("title"),
            **{k: meta.get(k) for k in ("description", "canonical_url", "published_at",
                                        "modified_at", "language", "site_name")},
            "authors": ", ".join(meta.get("authors") or []),  # vector stores refuse lists
            "content_sha256": row.get("content_sha256"),
            "fetched_at": row.get("fetched_at"),
        }  # fmt: skip
        return Document(page_content=str(row.get("content_markdown") or ""),
                        metadata={k: v for k, v in kept.items() if v})  # fmt: skip

    def _failed(self, url: str, exc: InferrailError) -> None:
        # Without a key or credits every other page would fail too, so that always raises.
        if not self.continue_on_failure or exc.status in (401, 402):
            raise exc
        log.warning("not loaded (%s): %s (%s)", exc.cost_note, url, exc)

    def lazy_load(self) -> Iterator[Document]:
        for url in self.urls:
            try:
                row = self._client.read_page(url)
            except InferrailError as exc:
                self._failed(url, exc)
                continue
            yield self._document(row)

    async def alazy_load(self) -> AsyncIterator[Document]:
        for url in self.urls:
            try:
                row = await self._client.aread_page(url)
            except InferrailError as exc:
                self._failed(url, exc)
                continue
            yield self._document(row)
