"""Offline tests for scripts/indexnow.py: which addresses a merge announces, and when."""

from __future__ import annotations

import importlib.util
import io
import json
import urllib.error
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "indexnow", Path(__file__).resolve().parents[2] / "scripts" / "indexnow.py"
)
indexnow = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(indexnow)


def test_only_pages_in_the_sitemap_are_announced(monkeypatch):
    class Out:
        stdout = "docs/web-read/index.html\ndocs/index.html\ndocs/internal-note.md\n"

    monkeypatch.setattr(indexnow.subprocess, "run", lambda *a, **k: Out)
    assert indexnow.changed("a", "b") == [
        "https://tryinferrail.com/",
        "https://tryinferrail.com/web-read/",
    ]


def run(monkeypatch, published: bool) -> tuple[int, list[dict]]:
    page, sent = "https://tryinferrail.com/web-read/", []

    def urlopen(req, timeout):
        if req.data:
            sent.append(json.loads(req.data))
            r = io.BytesIO(b"")
            r.status = 200
            return r
        if not published:
            raise urllib.error.URLError("not yet")
        return io.BytesIO((indexnow.DOCS / "web-read" / "index.html").read_bytes())

    clock = iter(range(0, 10_000, 300))
    monkeypatch.setattr(indexnow, "changed", lambda *a: [page])
    monkeypatch.setattr(indexnow.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(indexnow.time, "time", lambda: next(clock))
    monkeypatch.setattr(indexnow.time, "sleep", lambda s: None)
    return indexnow.main("a", "b", False), sent


def test_a_page_is_sent_once_its_merged_copy_is_public(monkeypatch):
    code, [body] = run(monkeypatch, True)
    assert code == 0 and body["urlList"] == ["https://tryinferrail.com/web-read/"]
    assert (indexnow.DOCS / f"{body['key']}.txt").read_text().strip() == body["key"]


def test_a_page_that_is_not_public_yet_is_not_sent_and_fails_visibly(monkeypatch):
    assert run(monkeypatch, False) == (1, [])
