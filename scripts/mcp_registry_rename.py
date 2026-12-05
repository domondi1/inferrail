"""Move Address Intelligence's MCP Registry entry to a name the registry's search finds.

The registry searches server names only, and refuses a remote URL that another entry uses
unless that entry is deleted. So the one rename this script can do is: mark the old entry's
versions deleted, then publish mcp/address-intelligence/server.json under the new name.

Only OLD and NEW are ever changed; every other entry in the namespace is compared before and
after, and the run fails if one changed. Every run reads the registry's state first, so a run
that was interrupted can be started again:

  rename   old active, new missing  -> delete old, publish new (old restored if publish fails)
           old deleted, new missing -> publish new (the earlier run stopped after the delete)
           old deleted, new active  -> nothing to do, only checks
  restore  new active -> delete new, then make old active again

Needs `mcp-publisher login` done first (the workflow uses GitHub OIDC).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

REGISTRY = "https://registry.modelcontextprotocol.io"
OLD = "io.github.domondi1/inferrail-address-intelligence"
NEW = "io.github.domondi1/inferrail-x402-wallet-address-intelligence"
URL = "https://inferrail-cost-gateway.onrender.com/intel/mcp/"
KEEP = (
    "io.github.domondi1/inferrail",
    "io.github.domondi1/inferrail-web-read",
    "io.github.domondi1/inferrail-robust-read",
)
SEARCH_WORDS = ("inferrail", "x402", "wallet", "address")
ENTRY_DIR = Path(__file__).resolve().parent.parent / "mcp" / "address-intelligence"


class Stop(Exception):
    """A condition that makes it unsafe to go on; nothing more is changed."""


def _get(path: str) -> Any:
    try:
        with urllib.request.urlopen(REGISTRY + path, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def versions(name: str) -> list[dict[str, Any]]:
    """Every version of `name`, deleted ones included: [{version, status, server}]."""
    data = _get(f"/v0/servers/{urllib.parse.quote(name, safe='')}/versions?include_deleted=true")
    out = []
    for item in (data or {}).get("servers", []):
        meta = item.get("_meta", {}).get("io.modelcontextprotocol.registry/official", {})
        out.append({"version": item["server"]["version"], "status": meta.get("status"),
                    "server": item["server"]})  # fmt: skip
    return out


def search(word: str) -> list[str]:
    """Every name the registry's search returns for `word`, all pages."""
    names: list[str] = []
    cursor = ""
    for _ in range(50):
        query = "&cursor=" + urllib.parse.quote(cursor) if cursor else ""
        data = _get(
            f"/v0/servers?version=latest&limit=100&search={urllib.parse.quote(word)}{query}"
        )
        names += [item["server"]["name"] for item in (data or {}).get("servers", [])]
        cursor = ((data or {}).get("metadata") or {}).get("nextCursor") or ""
        if not cursor:
            break
    return names


def publisher(*args: str, cwd: Path | None = None) -> None:
    print("+ mcp-publisher", " ".join(args), flush=True)
    subprocess.run(["mcp-publisher", *args], cwd=cwd, check=True)


def _active(vs: list[dict[str, Any]]) -> list[str]:
    return [v["version"] for v in vs if v["status"] != "deleted"]


def _deleted(vs: list[dict[str, Any]]) -> list[str]:
    return [v["version"] for v in vs if v["status"] == "deleted"]


def _ours(vs: list[dict[str, Any]], name: str) -> None:
    for v in vs:
        remotes = [r.get("url") for r in v["server"].get("remotes", [])]
        if remotes != [URL]:
            raise Stop(f"{name} {v['version']} has remotes {remotes}, not only {URL}")


def _set(name: str, version: str, status: str, message: str, run: Callable[..., None]) -> None:
    run("status", "--status", status, "--message", message, name, version)


def check_entry_file() -> dict[str, Any]:
    entry = json.loads((ENTRY_DIR / "server.json").read_text())
    if entry["name"] != NEW or [r["url"] for r in entry["remotes"]] != [URL]:
        raise Stop(f"{ENTRY_DIR / 'server.json'} must name {NEW} with the one remote {URL}")
    return entry


def rename(get: Callable[[str], list[dict[str, Any]]], run: Callable[..., None]) -> str:
    entry = check_entry_file()
    old, new = get(OLD), get(NEW)
    _ours(old, OLD)
    _ours(new, NEW)
    if _active(new):
        if _active(old):
            raise Stop("both names are active, which the registry should not allow; stopping")
        return "already done"
    if not old:
        raise Stop(f"{OLD} is not in the registry; nothing to rename")
    if new and entry["version"] in _deleted(new):
        raise Stop(
            f"{NEW} {entry['version']} exists but is deleted; run restore, or raise the version"
        )
    removed = []
    for version in _active(old):
        _set(OLD, version, "deleted", f"Renamed to {NEW}", run)
        removed.append(version)
    try:
        run("publish", cwd=ENTRY_DIR)
    except subprocess.CalledProcessError:
        print(f"publish failed; making {OLD} active again", flush=True)
        try:
            for version in removed or _deleted(old):
                _set(OLD, version, "active", "Rename failed; restored", run)
        except subprocess.CalledProcessError:
            print(f"RESTORE FAILED: {OLD} is deleted and {NEW} is not published. Run this "
                  "workflow again with action=restore, or by hand after `mcp-publisher login`: "
                  f"mcp-publisher status --status active {OLD} <version>", flush=True)  # fmt: skip
            raise
        raise
    return "renamed"


def restore(get: Callable[[str], list[dict[str, Any]]], run: Callable[..., None]) -> str:
    old, new = get(OLD), get(NEW)
    _ours(old, OLD)
    _ours(new, NEW)
    if not old:
        raise Stop(f"{OLD} is not in the registry; nothing to restore")
    for version in _active(new):
        _set(NEW, version, "deleted", f"Restored {OLD}", run)
    for version in _deleted(old):
        _set(OLD, version, "active", "Restored", run)
    return "restored"


def snapshot(get: Callable[[str], list[dict[str, Any]]]) -> dict[str, Any]:
    return {name: get(name) for name in (OLD, NEW, *KEEP)}


def verify(action: str, before: dict[str, Any], after: dict[str, Any],
           find: Callable[[str], list[str]]) -> list[str]:  # fmt: skip
    problems = [f"{name} changed" for name in KEEP if before[name] != after[name]]
    gone, live = (OLD, NEW) if action == "rename" else (NEW, OLD)
    if _active(after[gone]) or not _active(after[live]):
        problems.append(f"expected {live} active and {gone} deleted")
    if action == "rename":
        problems += [
            f"search {w!r} does not find {NEW}" for w in SEARCH_WORDS if NEW not in find(w)
        ]
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("rename", "restore", "check"))
    parser.add_argument(
        "--record", type=Path, help="write the registry state before and after here"
    )
    args = parser.parse_args(argv)
    before = snapshot(versions)
    record = {"before": before}
    if args.record:
        args.record.write_text(json.dumps(record, indent=1))
    try:
        if args.action == "check":
            print(
                json.dumps(
                    {n: [(v["version"], v["status"]) for v in vs] for n, vs in before.items()}
                )
            )
            return 0
        result = (rename if args.action == "rename" else restore)(versions, publisher)
    except Stop as exc:
        print("stopped, nothing changed by this step:", exc, flush=True)
        return 2
    finally:
        if args.record:
            record["after"] = snapshot(versions)
            args.record.write_text(json.dumps(record, indent=1))
    print(result, flush=True)
    problems = verify(args.action, before, snapshot(versions), search)
    for p in problems:
        print("CHECK FAILED:", p, flush=True)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
