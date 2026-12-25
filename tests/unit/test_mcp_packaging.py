"""`mcp` stays optional for installers and present for source checkouts.

Two audiences pull in opposite directions: `pip install inferrail` must resolve
beside frameworks that pin `mcp<2`, while a plain `uv sync` of this repo must
give a working `inferrail-mcp`. ci.yml's `mcp-source-startup` job proves the
second end to end; these tests keep the declarations in step.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import pytest


@pytest.fixture(scope="module")
def pyproject() -> dict[str, Any]:
    path = Path(__file__).resolve().parents[2] / "pyproject.toml"
    return tomllib.loads(path.read_text(encoding="utf-8"))


def test_mcp_is_not_a_core_dependency(pyproject: dict[str, Any]) -> None:
    assert not [d for d in pyproject["project"]["dependencies"] if d.startswith("mcp")]


def test_plain_uv_sync_installs_the_same_mcp_as_the_extra(pyproject: dict[str, Any]) -> None:
    extra = pyproject["project"]["optional-dependencies"]["mcp"]
    assert extra
    assert set(extra) <= set(pyproject["dependency-groups"]["dev"])
    # `dev` is uv's default group; overriding the defaults must keep it.
    default_groups = pyproject.get("tool", {}).get("uv", {}).get("default-groups", ["dev"])
    assert default_groups == "all" or "dev" in default_groups
