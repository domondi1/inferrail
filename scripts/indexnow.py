"""Send changed public pages to IndexNow: `indexnow.py BEFORE AFTER [--dry-run]` (two commits)."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DOCS = Path(__file__).resolve().parents[1] / "docs"
SITE = "https://tryinferrail.com/"


def listed() -> set[str]:
    """Only pages the site itself offers to search engines."""
    return set(re.findall(r"<loc>([^<]+)</loc>", (DOCS / "sitemap.xml").read_text()))


def address(path: str) -> str:
    return SITE + path.removeprefix("docs/").removesuffix("index.html")


def changed(before: str, after: str) -> list[str]:
    cmd = ["git", "diff", "--name-only", "--diff-filter=AMR", before, after, "--", "docs"]
    files = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.split()
    return sorted({address(f) for f in files} & listed())


def answers(url: str, wanted: bytes) -> bool:
    """True once the published page is the merged one, so an old copy is never announced."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "inferrail-indexnow"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read() == wanted
    except urllib.error.URLError:
        return False


def main(before: str, after: str, dry: bool) -> int:
    urls = changed(before, after)
    print("\n".join(urls) or "no listed page changed")
    if not urls or dry:
        return 0
    local = {
        u: DOCS / (u.removeprefix(SITE) + ("index.html" if u.endswith("/") else "")) for u in urls
    }
    deadline = time.time() + 600
    waiting = set(urls)
    while waiting and time.time() < deadline:
        waiting = {u for u in waiting if not answers(u, local[u].read_bytes())}
        if waiting:
            time.sleep(20)
    ready = [u for u in urls if u not in waiting]
    if waiting:
        print("not published yet, so not sent:", *sorted(waiting))
    if ready:
        key = next(p.stem for p in DOCS.glob("*.txt") if re.fullmatch(r"[0-9a-f]{32}", p.stem))
        body = {
            "host": SITE.split("/")[2],
            "key": key,
            "keyLocation": f"{SITE}{key}.txt",
            "urlList": ready,
        }
        req = urllib.request.Request(
            "https://api.indexnow.org/indexnow",
            json.dumps(body).encode(),
            {"Content-Type": "application/json; charset=utf-8"},
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            print("sent", len(ready), "address(es):", r.status)
    return int(bool(waiting))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1], sys.argv[2], "--dry-run" in sys.argv))
