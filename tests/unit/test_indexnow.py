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


def error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("u", code, "x", email.message.Message(), None)


SITES = "https://tryinferrail.com/"


def history(monkeypatch, files, old, new, tree=()):
    def git(*args):
        if args[0] == "show":
            pages = {"a": old, "b": new}[args[1].split(":")[0]]
            return "".join(f"<loc>{SITES}{p}</loc>" for p in pages)
        return "\0".join(files if args[0] == "diff" else tree)

    monkeypatch.setattr(indexnow, "git", git)
    return tuple([u.removeprefix(SITES) for u in x] for x in indexnow.changed("a", "b"))


def test_every_kind_of_listed_page_is_announced_and_nothing_else(monkeypatch):
    pages = ["", "guide.html", "llms.txt", "new-product/", "same.html"]
    files = ["docs/index.html", "docs/guide.md", "docs/llms.txt", "docs/notes.md"]
    got = history(monkeypatch, files, [*pages[:3], "same.html", "old/"], pages)
    assert got == (["", "guide.html", "llms.txt", "new-product/"], ["old/"])


def test_a_change_of_layout_announces_every_rendered_page(monkeypatch):
    pages = ["", "guide.html"]
    tree = ["docs/index.html", "docs/guide.md"]
    assert history(monkeypatch, ["docs/_config.yml"], pages, pages, tree) == (["guide.html"], [])


def test_every_address_in_our_sitemap_has_a_source():
    files = {str(p.relative_to(indexnow.ROOT)) for p in indexnow.DOCS.rglob("*")}
    locs = indexnow.re.findall(r"<loc>([^<]+)</loc>", (indexnow.DOCS / "sitemap.xml").read_text())
    assert [u for u in locs if not indexnow.sources(u) & files] == []


def run(monkeypatch, serves=True, answers=(200,), new=(PAGE,), left=(), deployed=True):
    sent, todo = [], list(answers)

    def urlopen(req, timeout):
        sent.append(json.loads(req.data))
        code = todo.pop(0)
        if code != 200:
            raise error(code)
        r = io.BytesIO(b"")
        r.status = 200
        return r

    clock = iter(range(0, 100_000, 300))
    monkeypatch.setattr(indexnow, "changed", lambda *a: (list(new), list(left)))
    monkeypatch.setattr(indexnow, "deployed", lambda sha: deployed)
    monkeypatch.setattr(indexnow, "answers", lambda u: serves)
    monkeypatch.setattr(indexnow.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(indexnow.time, "time", lambda: next(clock))
    monkeypatch.setattr(indexnow.time, "sleep", lambda s: None)
    return indexnow.main("a", "b", False), sent


def test_a_page_is_sent_once_its_commit_is_published(monkeypatch):
    code, [body] = run(monkeypatch)
    assert code == 0 and body["urlList"] == [PAGE]
    assert (indexnow.DOCS / f"{body['key']}.txt").read_text().strip() == body["key"]


def test_nothing_is_sent_and_the_run_fails_until_the_commit_is_published(monkeypatch):
    assert run(monkeypatch, deployed=False) == (1, [])


def test_a_page_that_left_is_sent_only_when_it_is_gone(monkeypatch):
    assert run(monkeypatch, serves=False, new=(), left=(PAGE,))[1][0]["urlList"] == [PAGE]
    assert run(monkeypatch, serves=True, new=(), left=(PAGE,)) == (0, [])


def test_a_listed_page_that_serves_nothing_is_reported_and_not_sent(monkeypatch, capsys):
    assert run(monkeypatch, serves=False) == (0, [])
    assert "::warning::" in capsys.readouterr().out


def test_an_unreadable_page_stops_the_run_before_anything_is_sent(monkeypatch):
    def down(req, timeout):
        raise OSError("down")

    monkeypatch.setattr(indexnow.urllib.request, "urlopen", down)
    monkeypatch.setattr(indexnow.time, "sleep", lambda s: None)
    with pytest.raises(SystemExit):
        indexnow.answers(PAGE)


@pytest.mark.parametrize(
    "built,later,want", [("c1", "", True), ("c2", "c2\nc1\nc0\n", True), ("c0", "c0\n", False)]
)
def test_only_a_pages_build_of_this_or_a_later_commit_counts(monkeypatch, built, later, want):
    runs = [
        {"path": ".github/workflows/ci.yml", "head_sha": "c1"},
        {"path": "dynamic/pages/pages-build-deployment", "head_sha": built},
    ]
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GH_TOKEN", "t")
    body = json.dumps({"workflow_runs": runs}).encode()
    monkeypatch.setattr(indexnow.urllib.request, "urlopen", lambda req, timeout: io.BytesIO(body))
    monkeypatch.setattr(indexnow, "git", lambda *a: later if a[0] == "rev-list" else "")
    assert indexnow.deployed("c1") is want


def test_nothing_new_sends_nothing(monkeypatch):
    assert run(monkeypatch, new=()) == (0, [])


def test_a_passing_error_is_retried_and_a_refusal_is_not(monkeypatch):
    code, sent = run(monkeypatch, True, (503, 429, 200))
    assert (code, len(sent)) == (0, 3)
    with pytest.raises(urllib.error.HTTPError):
        run(monkeypatch, True, (503, 503, 503))
    with pytest.raises(urllib.error.HTTPError):
        run(monkeypatch, True, (403, 200))
