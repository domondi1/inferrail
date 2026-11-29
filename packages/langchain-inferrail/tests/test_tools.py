"""Offline tests: each tool calls the credit route the Inferrail origin serves, with the API key,
and maps a refusal (nothing charged) to readable text instead of an exception."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from langchain_inferrail import (
    InferrailClient,
    InferrailDomainLookup,
    InferrailError,
    InferrailPackageCheck,
    InferrailWebRead,
    inferrail_tools,
)

KEY = "irw_test_key"
PAGE = {"url": "https://ex.com/a", "final_url": "https://ex.com/a", "title": "Hello",
        "content_markdown": "word " * 50, "metadata": {"published": "2026-11-01"},
        "receipt": {"rail": "credits", "credits_charged": 2}}  # fmt: skip


def transport(calls, status=200, body=None):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if status != 200:
            return httpx.Response(status, json=body or {})
        path = request.url.path
        if path == "/read/credits/v1/page":
            return httpx.Response(200, json=PAGE)
        if path == "/pkg/credits/v1/check":
            return httpx.Response(200, json={"results": [{"vulnerable": True}], "receipt": {}})
        if path == "/domain/credits/v1/lookup":
            return httpx.Response(200, json={"domain": "ex.com", "resolves": True})
        if path == "/hosted/v1/workspace":
            return httpx.Response(200, json={"credits_remaining": 38})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def tool(cls, calls, **kw):
    t = cls(api_key=KEY)
    t._client = InferrailClient(api_key=KEY, transport=transport(calls, **kw))
    return t


def test_read_page_route_headers_and_artifact():
    calls: list[httpx.Request] = []
    msg = tool(InferrailWebRead, calls).invoke(
        {"type": "tool_call", "id": "1", "name": "inferrail_read_page",
         "args": {"url": "https://ex.com/a"}})  # fmt: skip
    req = calls[0]
    assert req.url.path == "/read/credits/v1/page" and req.method == "POST"
    assert req.headers["authorization"] == f"Bearer {KEY}"
    assert req.headers["x-inferrail-source"] == "langchain"
    assert json.loads(req.content) == {"url": "https://ex.com/a"}
    assert msg.content.startswith("# Hello\nURL: https://ex.com/a\nPublished: 2026-11-01")
    assert msg.artifact["receipt"]["credits_charged"] == 2


def test_long_pages_are_truncated_for_the_model():
    calls: list[httpx.Request] = []
    t = tool(InferrailWebRead, calls)
    t.max_chars = 30
    assert "[truncated at 30 characters]" in t.invoke({"url": "https://ex.com/a"})


def test_package_check_and_domain_lookup_routes():
    calls: list[httpx.Request] = []
    out = tool(InferrailPackageCheck, calls).invoke(
        {"packages": [{"ecosystem": "npm", "name": "lodash", "version": "4.17.15"}]})
    assert json.loads(calls[0].content) == {
        "packages": [{"ecosystem": "npm", "name": "lodash", "version": "4.17.15"}]}
    assert calls[0].url.path == "/pkg/credits/v1/check" and '"vulnerable": true' in out
    tool(InferrailDomainLookup, calls).invoke({"domain": "ex.com", "registration": False})
    assert calls[1].url.path == "/domain/credits/v1/lookup"
    assert json.loads(calls[1].content) == {"domain": "ex.com", "registration": False}


def test_refusals_are_text_not_exceptions_and_say_nothing_was_charged():
    calls: list[httpx.Request] = []
    body = {"error": "insufficient_credits", "credits_needed": 2, "credits_remaining": 0}
    out = tool(InferrailWebRead, calls, status=402, body=body).invoke({"url": "https://ex.com"})
    assert out.startswith("Not served (nothing was charged): insufficient_credits")
    assert "/hosted/v1/start" in out
    out = tool(InferrailWebRead, calls, status=422,
               body={"error": "bot_check", "detail": "Cloudflare"}).invoke({"url": "https://x"})
    assert "bot_check: Cloudflare" in out


def test_async_and_balance():
    calls: list[httpx.Request] = []
    t = tool(InferrailDomainLookup, calls)
    assert '"resolves": true' in asyncio.run(t.ainvoke({"domain": "ex.com"}))
    c = InferrailClient(api_key=KEY, transport=transport(calls))
    assert c.balance() == 38


def test_missing_key_is_explained(monkeypatch):
    monkeypatch.delenv("INFERRAIL_API_KEY", raising=False)
    with pytest.raises(InferrailError) as e:
        InferrailClient().read_page("https://ex.com")
    assert e.value.code == "workspace_key_required" and "/hosted/v1/start" in str(e.value)


def test_factory_shares_one_key_and_routes_match_the_origin():
    tools = inferrail_tools(api_key=KEY)
    assert [t.name for t in tools] == ["inferrail_read_page", "inferrail_check_packages",
                                       "inferrail_lookup_domain"]  # fmt: skip
    cohost = Path(__file__).resolve().parents[3] / "hosted" / "budget_gateway" / "cohost.py"
    if cohost.exists():  # in the monorepo: the routes the client calls are the ones served
        src = cohost.read_text()
        assert "/credits/v1/page" in src and '"/v1/check"' in src and '"/v1/lookup"' in src
