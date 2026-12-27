"""Offline tests: the reader calls the credit-paid page route and keeps what a citation needs."""

from __future__ import annotations

import json

import httpx
import pytest
from llama_index.core.readers.base import BasePydanticReader
from llama_index.readers.inferrail import InferrailError, InferrailWebReader

PAGE = {"url": "https://ex.com/a", "final_url": "https://ex.com/b", "title": "Hello",
        "content_markdown": "# Hello", "content_sha256": "ab", "fetched_at": "2026-12-27T00:00:00Z",
        "metadata": {"authors": ["A", "B"],
                     "published_at": "2026-11-01", "language": None}}  # fmt: skip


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
    assert doc.metadata == {"source": "https://ex.com/b", "title": "Hello", "authors": "A, B",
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


@pytest.mark.parametrize("kind", ["timeout", "html", "list", "empty", "error list", "detail text"])
def test_a_broken_answer_is_our_error_and_keeps_the_other_pages(kind):
    def handler(request):
        if json.loads(request.content)["url"] == "good":
            return httpx.Response(200, json=PAGE)
        if kind == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        return {"html": httpx.Response(200, text="<html>"), "list": httpx.Response(200, json=[1]),
                "empty": httpx.Response(200, json={}), "error list": httpx.Response(502, json=[1]),
                "detail text": httpx.Response(422, json={"detail": ["x"]})}[kind]

    r = InferrailWebReader(api_key="irw_k")
    r._transport = httpx.MockTransport(handler)
    with pytest.raises(InferrailError) as e:
        r.load_data("bad")
    # A timeout can come after the charge, so only the service may say nothing was charged.
    assert e.value.charged is (False if kind == "detail text" else None)
    r.continue_on_failure = True
    assert len(r.load_data(["good", "bad", "good"])) == 2


@pytest.mark.parametrize("key", ["irw_SECRET\nx", "\u201cirw_SECRET\u201d", "irw_SECRET x"])
def test_a_mangled_key_is_refused_without_showing_it(key):
    with pytest.raises(InferrailError) as e:
        InferrailWebReader(api_key=key).load_data("u")
    assert "SECRET" not in repr(e.value) and "SECRET" not in str(e.value)
