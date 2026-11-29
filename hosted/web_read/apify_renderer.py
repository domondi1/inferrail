"""A browser renderer for Robust Read, backed by a private Apify Actor (per-call runs, no idle
cost).

`ApifyRenderer(...)` is the `renderer` hook of `robust.robust_read`: `await renderer(url)` returns
`(200, row)` in Web Read's row shape, or a refusal `(status, {"error": ..., "charged": False})` that
leaves the read uncharged. The hook calls it only after Robust Read's own policy checks pass.

The Actor only renders: real Chromium, an honest user agent, public addresses only (the URL and the
final URL after redirects), HTML capped at `max_html_bytes`. Every decision is made here with Web
Read's own code, so a rendered page is judged exactly like a fetched one:

- an HTTP error status is refused (`upstream_status`), and a bot-check page is refused
  (`bot_check`), with no retry and no attempt to get around it;
- HTML becomes markdown with Web Read's extractor; fewer than `min_words` is `no_readable_content`;
- markdown beyond `max_chars` is cut, with `complete: false` and `truncated_at`.

Configured by READ_RENDERER_APIFY_TOKEN and READ_RENDERER_ACTOR (both required; off otherwise).
"""

from __future__ import annotations

import hashlib
import time
from typing import Any

import httpx

API = "https://api.apify.com/v2/acts/{actor}/run-sync-get-dataset-items"
MIN_WORDS = 50
MAX_CHARS = 200_000
BOT_CHECK_MAX_WORDS = 150  # as Web Read: a challenge page with little else on it


class ApifyRenderer:
    def __init__(self, service: Any, token: str, actor: str, *, max_chars: int = MAX_CHARS,
                 min_words: int = MIN_WORDS, page_timeout_s: int = 20, memory_mb: int = 1024,
                 max_html_bytes: int = 3_000_000, client: Any = None) -> None:  # fmt: skip
        if not token or not actor:
            raise ValueError("ApifyRenderer needs a token and an Actor id")
        self.service, self.token, self.actor = service, token, actor
        self.max_chars, self.min_words = max_chars, min_words
        self.page_timeout_s, self.memory_mb, self.max_html_bytes = (page_timeout_s, memory_mb,
                                                                    max_html_bytes)  # fmt: skip
        self._client = client

    def _http(self) -> Any:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.page_timeout_s + 75.0)
        return self._client

    @staticmethod
    def _refuse(status: int, code: str, detail: str = "") -> tuple[int, dict[str, Any]]:
        return status, {"error": code, "detail": detail, "charged": False}

    async def __call__(self, url: str) -> tuple[int, dict[str, Any]]:
        try:
            r = await self._http().post(
                API.format(actor=self.actor),
                params={"timeout": self.page_timeout_s + 60, "memory": self.memory_mb},
                headers={"authorization": f"Bearer {self.token}"},
                json={"url": url, "timeoutSecs": self.page_timeout_s,
                      "maxHtmlBytes": self.max_html_bytes},
            )  # fmt: skip
        except httpx.HTTPError as exc:
            return self._refuse(502, "renderer_unavailable", type(exc).__name__)
        if r.status_code not in (200, 201):
            return self._refuse(502, "renderer_unavailable", f"HTTP {r.status_code}")
        try:
            items = r.json()
            got = items[0] if isinstance(items, list) and items else {}
        except ValueError:
            got = {}
        return self.judge(url, got)

    def judge(self, url: str, got: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Web Read's rules applied to one rendered page."""
        if not got:
            return self._refuse(502, "renderer_unavailable", "no result")
        if got.get("error"):
            code = str(got["error"])
            if code in ("non_public_address", "unsupported_url", "invalid_url", "dns_failed"):
                return self._refuse(422, code)
            return self._refuse(502, "render_failed", str(got.get("detail") or code)[:200])
        status, html = got.get("status"), str(got.get("html") or "")
        final = str(got.get("final_url") or url)
        vendor = self.service.meta.bot_challenge(html)
        if not isinstance(status, int) or status >= 400:
            if vendor:  # e.g. a 403 Cloudflare challenge: stop, never retry around it
                return self._refuse(422, "bot_check",
                                    f"the site served a {vendor} bot check to the browser")
            return self._refuse(422, "upstream_status", f"HTTP {status}")
        title, content = self.service.extract.html_to_markdown(html, final)
        if vendor and len(content.split()) <= BOT_CHECK_MAX_WORDS:
            return self._refuse(422, "bot_check",
                                f"the site served a {vendor} bot check to the browser")
        if len(content.split()) < self.min_words:
            return self._refuse(422, "no_readable_content",
                                "the rendered page has too little text")
        complete = not got.get("html_truncated")
        row: dict[str, Any] = {}
        if len(content) > self.max_chars:
            content, complete = content[: self.max_chars], False
            row["truncated_at"] = self.max_chars
        row.update({
            "url": url, "final_url": final, "title": title or str(got.get("title") or ""),
            "content_markdown": content, "word_count": len(content.split()),
            "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
            "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "metadata": self.service.meta.page_metadata(html, final),
            "complete": complete, "bytes": int(got.get("html_bytes") or len(html)),
        })  # fmt: skip
        return 200, row


def from_env(service: Any, env: dict[str, str]) -> ApifyRenderer | None:
    """The renderer when READ_RENDERER_APIFY_TOKEN and READ_RENDERER_ACTOR are both set."""
    token = env.get("READ_RENDERER_APIFY_TOKEN", "").strip()
    actor = env.get("READ_RENDERER_ACTOR", "").strip()
    if not token or not actor:
        return None
    return ApifyRenderer(service, token, actor,
                         max_chars=int(env.get("READ_RENDERER_MAX_CHARS", MAX_CHARS)))
