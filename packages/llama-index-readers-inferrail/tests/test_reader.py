"""Offline tests: the reader calls the credit-paid page route and keeps what a citation needs."""

from __future__ import annotations

import json

import httpx
import pytest
from llama_index.core.readers.base import BasePydanticReader
from llama_index.readers.inferrail import InferrailError, InferrailWebReader

PAGE = {"url": "https://ex.com/a", "final_url": "https://ex.com/b", "title": "Hello",
        "content_markdown": "# Hello", "content_sha256": "ab", "fetched_at": "2026-12-27T00:00:00Z",
        "metadata": {"authors": ["A"], "published_at": "2026-11-01", "language": None}}  # fmt: skip


def reader(answers, calls, **kw):
    def handler(request):
        calls.append(request)
        status, body = answers[min(len(calls), len(answers)) - 1]
        return httpx.Response(status, json=body)

    r = InferrailWebReader(api_key="irw_k", **kw)
    r._transport = httpx.MockTransport(handler)
    return r


def test_one_document_a_page_with_its_sources():
    calls = []
    r = reader([(200, PAGE)], calls)
    assert isinstance(r, BasePydanticReader)
    (doc,) = r.load_data("https://ex.com/a")
    assert doc.text == "# Hello"
    assert doc.metadata == {"source": "https://ex.com/b", "title": "Hello", "authors": ["A"],
                            "published_at": "2026-11-01", "content_sha256": "ab",
                            "fetched_at": "2026-12-27T00:00:00Z"}  # fmt: skip
    assert "content_sha256" not in doc.get_content(metadata_mode="embed")
    (call,) = calls
    assert call.url.path == "/read/credits/v1/page"
    assert json.loads(call.content) == {"url": "https://ex.com/a"}
    assert call.headers["authorization"] == "Bearer irw_k"
    assert "irw_k" not in repr(r) and "irw_k" not in r.to_json()


def test_a_failed_page_raises_or_is_skipped_when_asked():
    blocked = (422, {"error": "bot_check", "detail": "blocked"})
    with pytest.raises(InferrailError, match="bot_check: blocked"):
        reader([blocked], []).load_data(["https://ex.com/a"])
    docs = reader([blocked, (200, PAGE)], [], continue_on_failure=True).load_data(["u1", "u2"])
    assert len(docs) == 1


@pytest.mark.parametrize("status", [401, 402])
def test_no_key_or_credits_stops_at_the_first_page(status):
    calls = []
    with pytest.raises(InferrailError):
        reader([(status, {"error": "x"})], calls, continue_on_failure=True).load_data(["a", "b"])
    assert len(calls) == 1


def test_a_missing_key_says_how_to_get_one(monkeypatch):
    monkeypatch.delenv("INFERRAIL_API_KEY", raising=False)
    with pytest.raises(InferrailError, match="hosted/v1/workspaces"):
        InferrailWebReader().load_data("https://ex.com/a")
