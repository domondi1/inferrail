"""Send changed public pages to IndexNow: `indexnow.py BEFORE AFTER [--dry-run]` (two commits).

Only addresses in the sitemap count, and only after GitHub Pages has published AFTER or a later
commit. A page that left the sitemap is announced once it no longer answers, so engines can drop
it. IndexNow tells an engine that a page changed; crawling and indexing are its own decision.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
SITE = "https://tryinferrail.com/"
ENDPOINT = "https://api.indexnow.org/indexnow"


def git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], capture_output=True, text=True, check=True, cwd=ROOT
    ).stdout


def listed(ref: str) -> set[str]:
    """The pages the site itself offers to search engines."""
    return set(re.findall(r"<loc>([^<]+)</loc>", git("show", f"{ref}:docs/sitemap.xml")))


def sources(page: str) -> set[str]:
    """The files a listed address can come from: itself, or Markdown that Pages renders."""
    path = "docs/" + page.removeprefix(SITE)
    if path.endswith("/"):
        return {path + "index.html", path + "index.md", path + "README.md"}
    return {path, path.removesuffix(".html") + ".md"} if path.endswith(".html") else {path}


def changed(before: str, after: str) -> tuple[list[str], list[str]]:
    """Pages to announce as changed, and those that left the sitemap."""
    out = git("diff", "--name-only", "--no-renames", "-z", before, after, "--", "docs")
    files = {f for f in out.split("\0") if f}
    old, new = listed(before), listed(after)
    theme = any(f.startswith("docs/_") for f in files)  # settings and layouts of rendered pages
    kept = set(git("ls-tree", "-r", "-z", "--name-only", after, "--", "docs").split("\0"))
    rendered = {u for u in new if any(s.endswith(".md") for s in sources(u) & kept)}
    now = {u for u in new if sources(u) & files} | (new - old) | (rendered if theme else set())
    return sorted(now), sorted(old - new)


def deployed(after: str) -> bool:
    """Whether GitHub Pages has published this commit or a later one."""
    repo = os.environ["GITHUB_REPOSITORY"]
    url = f"https://api.github.com/repos/{repo}/actions/runs?status=success&branch=main&per_page=50"
    try:
        head = {"Authorization": f"Bearer {os.environ['GH_TOKEN']}"}
        req = urllib.request.Request(url, headers=head)
        with urllib.request.urlopen(req, timeout=30) as r:
            runs = json.load(r)["workflow_runs"]
    except OSError:
        return False
    done = [r["head_sha"] for r in runs if r["path"].startswith("dynamic/pages/")]
    if after in done:
        return True
    git("fetch", "-q", "origin", "main")
    return after in "".join(git("rev-list", "--ignore-missing", sha) for sha in done[:1]).split()


def answers(url: str) -> bool:
    """Whether the address itself serves a page; a redirect elsewhere doesn't count."""
    req = urllib.request.Request(url, headers={"User-Agent": "inferrail-indexnow"})
    for wait in (5, 20, 0):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.geturl() == url
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                return False
        except OSError:
            pass
        time.sleep(wait)
    raise SystemExit(f"::error::{url} can't be read, so nothing is sent; the next run tries again")


def send(urls: list[str]) -> int:
    """At most three tries; a refusal (4xx other than 429) isn't repeated."""
    key = next(p.stem for p in DOCS.glob("*.txt") if re.fullmatch(r"[0-9a-f]{32}", p.stem))
    body = {
        "host": SITE.split("/")[2],
        "key": key,
        "keyLocation": f"{SITE}{key}.txt",
        "urlList": urls,
    }
    head = {"Content-Type": "application/json; charset=utf-8"}
    for wait in (10, 60, None):
        try:
            req = urllib.request.Request(ENDPOINT, json.dumps(body).encode(), head)
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status
        except urllib.error.HTTPError as e:
            if e.code < 500 and e.code != 429 or wait is None:
                raise
        except OSError:
            if wait is None:
                raise
        time.sleep(wait or 0)
    raise AssertionError


def main(before: str, after: str, dry: bool) -> int:
    new, left = changed(before, after)
    print("\n".join([*new, *(f"left the sitemap: {u}" for u in left)]) or "no listed page changed")
    if dry or not (new or left):
        return 0
    deadline = time.time() + 600
    while not deployed(after):
        if time.time() > deadline:  # nothing is sent, so the next run repeats the whole set
            print("::error::GitHub Pages hasn't published this commit yet")
            return 1
        time.sleep(20)
    dead = [u for u in new if not answers(u)]
    for u in dead:
        print(f"::warning::{u} is in the sitemap but serves no page, so it isn't sent")
    urls = [u for u in new if u not in dead] + [u for u in left if not answers(u)]
    if urls:
        print(f"IndexNow took {len(urls)} address(es): HTTP {send(urls)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1], sys.argv[2], "--dry-run" in sys.argv))
