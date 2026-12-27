"""Send changed public pages to IndexNow: `indexnow.py BEFORE AFTER [--dry-run]` (two commits).

Only addresses in the sitemap count, and only once the site serves the merged copy. A page that
left the sitemap and the site is announced too, so engines can drop it.
"""

from __future__ import annotations

import json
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


def address(path: str) -> str:
    return SITE + path.removeprefix("docs/").removesuffix("index.html")


def changed(before: str, after: str) -> tuple[list[str], list[str]]:
    """Pages to announce as changed, and as gone."""

    def touched(kind: str) -> set[str]:
        diff = f"--diff-filter={kind}"
        out = git("diff", "--name-only", "--no-renames", "-z", diff, before, after, "--", "docs")
        return {address(f) for f in out.split("\0") if f}

    new = listed(after)
    return sorted(touched("AMT") & new), sorted(touched("D") & (listed(before) - new))


def live(url: str) -> bytes | None:
    """What the site serves now; None when the page is gone. Other errors count as not yet."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "inferrail-indexnow"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        return None if e.code in (404, 410) else b""
    except OSError:
        return b""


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
    new, gone = changed(before, after)
    print("\n".join([*new, *(f"gone: {u}" for u in gone)]) or "no listed page changed")
    if dry or not (new or gone):
        return 0
    want: dict[str, bytes | None] = dict.fromkeys(gone)
    for u in new:
        file = u.removeprefix(SITE) + ("index.html" if u.endswith("/") else "")
        want[u] = (DOCS / file).read_bytes()
    deadline, waiting = time.time() + 600, set(want)
    while waiting and time.time() < deadline:
        waiting = {u for u in waiting if live(u) != want[u]}
        if waiting:
            time.sleep(20)
    if waiting:  # nothing is sent, so the next run repeats the whole set once
        print("::error::the site doesn't serve the merged copy yet:", *sorted(waiting))
        return 1
    print(f"IndexNow took {len(want)} address(es): HTTP {send(sorted(want))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1], sys.argv[2], "--dry-run" in sys.argv))
