"""Which remote MCP entries (mcp/*/server.json) still have to go to the official MCP Registry.

    python scripts/mcp_registry_sync.py plan             JSON list of entries to publish now
    python scripts/mcp_registry_sync.py check            fail when an entry couldn't be checked
    python scripts/mcp_registry_sync.py verify ENTRY     wait until the registry serves this version

Any folder under mcp/ with a server.json that names a remote counts, so a new product needs no
change here. An entry is published only when its version isn't in the registry yet and the live
server already runs that version and states every price the entry states. One that isn't deployed
yet waits for a later run, and fails `check` after 3 days. A version that was published, or
deleted from the registry on purpose, is never sent again. Taking a listing out of the registry
is not done here.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = "https://registry.modelcontextprotocol.io/v0/servers"
OFFICIAL = "io.modelcontextprotocol.registry/official"
SAME = ("title", "description", "websiteUrl", "remotes")
PRICE = re.compile(r"\$(?:\d[\d,]*(?:\.\d+)?|\.\d+)")
Read = Callable[..., dict]


def read(url: str, message: dict | None = None) -> dict:
    """GET a page, or POST one MCP message. Three tries, for errors that pass by themselves."""
    head = {"User-Agent": "inferrail-registry-sync", "Accept": "application/json"}
    if message:
        head |= {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
    body = json.dumps(message).encode() if message else None
    for wait in (5, 20, None):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, body, head), timeout=60) as r:
                text = r.read().decode()
            if text.startswith(("event:", "data:", "id:", ":")):  # the same answer as a stream
                text = [x[5:] for x in text.splitlines() if x.startswith("data:")][-1]
            return json.loads(text)
        except urllib.error.HTTPError as e:
            if e.code < 500 and e.code != 429 or wait is None:
                raise
        except (OSError, ValueError):
            if wait is None:
                raise
        time.sleep(wait or 0)
    raise AssertionError


def entries(root: Path = ROOT) -> dict[str, dict]:
    found = {p.parent.name: json.loads(p.read_text()) for p in root.glob("mcp/*/server.json")}
    return {k: e for k, e in sorted(found.items()) if e.get("remotes")}


def published(entry: dict, get: Read = read) -> dict | None:
    """The registry's record of this very version: the entry, and its status there."""
    name, version = (urllib.parse.quote(entry[k], safe="") for k in ("name", "version"))
    try:
        d = get(f"{REGISTRY}/{name}/versions/{version}?include_deleted=true")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    return d["server"] | {"registry": d.get("_meta", {}).get(OFFICIAL, {})}


def prices(text: str) -> set[float]:
    return {float(x[1:].replace(",", "")) for x in PRICE.findall(text)}


def not_live(entry: dict, get: Read = read) -> str:
    """Why the running server doesn't match the entry yet, or an empty string."""
    params = {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "registry-sync", "version": "1"},
    }
    for remote in entry["remotes"]:
        hello, tools = (
            get(remote["url"], {"jsonrpc": "2.0", "id": 1, "method": m, "params": p})["result"]
            for m, p in (("initialize", params), ("tools/list", {}))
        )
        if hello["serverInfo"].get("version") != entry["version"]:
            return f"the live server runs {hello['serverInfo'].get('version')}"
        if not tools["tools"]:
            return "the live server lists no tool"
        missing = prices(entry["description"]) - prices(json.dumps([hello, tools]))
        if missing:
            return f"the live server doesn't state {sorted(missing)} USD"
    return ""


def age(name: str) -> float:
    """Days since the entry last changed on this branch."""
    cmd = ["git", "log", "-1", "--format=%ct", "--", f"mcp/{name}/server.json"]
    at = subprocess.run(cmd, capture_output=True, text=True, check=True, cwd=ROOT).stdout.strip()
    return (time.time() - int(at)) / 86400 if at else 0


def plan(
    all_entries: dict[str, dict], get: Read = read, days: Callable[[str], float] = age
) -> tuple[list[str], list[str], list[str]]:
    """Entries to publish now, notes, and errors. One entry's error never stops the others."""
    ready, notes, errors = [], [], []
    for k, e in all_entries.items():
        try:
            label = f"{k} {e['version']}"
            there = published(e, get)
            state = there["registry"] if there else {}
            if there is None:
                why = not_live(e, get)
                if not why:
                    ready.append(k)
                    notes.append(f"{label}: to publish")
                elif days(k) > 3:
                    errors.append(f"{label} has waited over 3 days: {why}")
                else:
                    notes.append(f"::warning::{label} waits: {why}")
            elif state.get("status") == "deleted":
                notes.append(f"{label}: deleted in the registry, so not published")
            elif any(there.get(f) != e.get(f) for f in SAME):
                errors.append(f"{label} is published with other content: raise its version")
            elif state.get("isLatest") is False:
                errors.append(f"{label} is older than the registry's latest: raise its version")
            elif why := not_live(e, get):
                errors.append(f"{label} is published, but {why}")
            else:
                notes.append(f"{label}: already published")
        except Exception as err:  # noqa: BLE001 - reported below, tried again by the next run
            errors.append(f"{k} couldn't be checked: {type(err).__name__}: {err}")
    return ready, notes, errors


def main(args: list[str]) -> int:
    if args == ["plan"]:
        ready, notes, errors = plan(entries())
        print("\n".join(notes + [f"::error::{e}" for e in errors]), file=sys.stderr)
        print(json.dumps(ready))
        return 0  # what is ready still goes out; `check` fails the run afterwards
    if args == ["check"]:
        errors = plan(entries())[2]
        print("\n".join(errors) or "ok")
        return int(bool(errors))
    if len(args) == 2 and args[0] == "verify":
        for _ in range(6):
            there = published(entries()[args[1]])
            if there and there["registry"].get("status") != "deleted":
                print("the registry serves it")
                return 0
            time.sleep(10)
        print("::error::the registry doesn't serve it yet")
        return 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
