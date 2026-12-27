"""Offline tests for scripts/indexnow.py: which addresses a merge announces, when, and how often."""

from __future__ import annotations

import email.message
import importlib.util
import io
import json
import urllib.error
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "indexnow", Path(__file__).resolve().parents[2] / "scripts" / "indexnow.py"
)
indexnow = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(indexnow)

PAGE = "https://tryinferrail.com/web-read/"
LOCAL = (indexnow.DOCS / "web-read" / "index.html").read_bytes()


def error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("u", code, "x", email.message.Message(), None)


def test_only_pages_in_the_sitemap_are_announced_and_removed_ones_as_gone(monkeypatch):
    maps = {"a": ["", "web-read/", "old/"], "b": ["", "web-read/", "any-new-product/"]}

    def git(*args):
        if args[0] == "show":
            ref = args[1].split(":")[0]
            return "".join(f"<loc>https://tryinferrail.com/{p}</loc>" for p in maps[ref])
        if "--diff-filter=D" in args:
            return "docs/old/index.html\0docs/notes.md\0"
        return "docs/any-new-product/index.html\0docs/index.html\0docs/internal note.md\0"

    monkeypatch.setattr(indexnow, "git", git)
    site = "https://tryinferrail.com/"
    assert indexnow.changed("a", "b") == ([site, site + "any-new-product/"], [site + "old/"])


def run(monkeypatch, served, answers=(200,), new=(PAGE,), gone=()):
    sent, left = [], list(answers)

    def urlopen(req, timeout):
        if req.data:
            sent.append(json.loads(req.data))
            code = left.pop(0)
            if code != 200:
                raise error(code)
            r = io.BytesIO(b"")
            r.status = 200
            return r
        if isinstance(served, Exception):
            raise served
        return io.BytesIO(served)

    clock = iter(range(0, 100_000, 300))
    monkeypatch.setattr(indexnow, "changed", lambda *a: (list(new), list(gone)))
    monkeypatch.setattr(indexnow.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(indexnow.time, "time", lambda: next(clock))
    monkeypatch.setattr(indexnow.time, "sleep", lambda s: None)
    return indexnow.main("a", "b", False), sent


def test_a_page_is_sent_once_its_merged_copy_is_public(monkeypatch):
    code, [body] = run(monkeypatch, LOCAL)
    assert code == 0 and body["urlList"] == [PAGE]
    assert (indexnow.DOCS / f"{body['key']}.txt").read_text().strip() == body["key"]


@pytest.mark.parametrize("served", [b"the old copy", error(404), error(503), OSError("down")])
def test_nothing_is_sent_and_the_run_fails_while_the_merged_copy_is_not_public(monkeypatch, served):
    assert run(monkeypatch, served) == (1, [])


def test_a_removed_page_is_sent_only_when_it_is_gone(monkeypatch):
    assert run(monkeypatch, error(404), new=(), gone=(PAGE,))[1][0]["urlList"] == [PAGE]
    assert run(monkeypatch, LOCAL, new=(), gone=(PAGE,)) == (1, [])


def test_nothing_new_sends_nothing(monkeypatch):
    assert run(monkeypatch, LOCAL, new=()) == (0, [])


def test_a_passing_error_is_retried_and_a_refusal_is_not(monkeypatch):
    code, sent = run(monkeypatch, LOCAL, (503, 429, 200))
    assert (code, len(sent)) == (0, 3)
    with pytest.raises(urllib.error.HTTPError):
        run(monkeypatch, LOCAL, (503, 503, 503))
    with pytest.raises(urllib.error.HTTPError):
        run(monkeypatch, LOCAL, (403, 200))
