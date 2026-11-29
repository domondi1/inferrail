"""The MCP Registry entry for the hosted, paid Robust Read tool (mcp/robust-read/server.json)."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENTRY = json.loads((ROOT / "mcp" / "robust-read" / "server.json").read_text())


def test_identity_is_in_this_repositorys_github_namespace() -> None:
    assert ENTRY["name"] == "io.github.domondi1/inferrail-robust-read"
    assert ENTRY["repository"]["url"] == "https://github.com/domondi1/inferrail"


def test_description_fits_registry_limit() -> None:
    assert 0 < len(ENTRY["description"]) <= 100


def test_the_remote_is_a_streamable_http_server_at_robust_reads_mcp_mount() -> None:
    (remote,) = ENTRY["remotes"]
    assert remote["type"] == "streamable-http"
    assert remote["url"].startswith("https://") and remote["url"].endswith("/robust/mcp/")


def test_version_matches_what_the_server_reports() -> None:
    src = (ROOT / "hosted" / "web_read" / "mcp_tool.py").read_text()
    m = re.search(r'SERVER_VERSION = "([^"]+)"', src)
    assert m and m.group(1) == ENTRY["version"]


def test_the_price_in_the_description_is_robust_reads_default() -> None:
    src = (ROOT / "hosted" / "budget_gateway" / "cohost.py").read_text()
    assert 'e.setdefault("ROBUST_PRICE_USD", "0.009")' in src and "$0.009" in ENTRY["description"]
