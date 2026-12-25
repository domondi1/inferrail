"""Start the MCP server the way a directory or client does, and use it once.

    python scripts/check_mcp_startup.py -- uv run inferrail-mcp

Speaks newline-delimited JSON-RPC over stdio to the command after `--`:
initialize, tools/list, then one call to each tool. Both tools are read-only;
the health check is pointed at a closed local port. No credentials, no
external network calls and no payments. Standard library only, so the result
depends on what the command's own environment has installed, not on this one.
Exits non-zero, with the server's stderr, if any step fails.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
from typing import IO, Any

TIMEOUT_SECONDS = 60.0
EXPECTED_TOOLS = {"get_spend", "get_health"}


class CheckFailed(Exception):
    pass


def _pump(stream: IO[str], lines: queue.Queue[str | None]) -> None:
    for line in stream:
        lines.put(line)
    lines.put(None)


class Session:
    def __init__(self, process: subprocess.Popen[str]) -> None:
        self._process = process
        self._next_id = 0
        self._lines: queue.Queue[str | None] = queue.Queue()
        threading.Thread(target=_pump, args=(process.stdout, self._lines), daemon=True).start()

    def send(self, message: dict[str, Any]) -> None:
        assert self._process.stdin is not None
        try:
            self._process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
            self._process.stdin.flush()
        except BrokenPipeError as exc:
            raise CheckFailed("server exited before reading the request") from exc

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._next_id += 1
        self.send({"id": self._next_id, "method": method, "params": params})
        while True:
            try:
                line = self._lines.get(timeout=TIMEOUT_SECONDS)
            except queue.Empty as exc:
                raise CheckFailed(f"{method}: no reply in {TIMEOUT_SECONDS:.0f}s") from exc
            if line is None:
                raise CheckFailed(f"{method}: server closed the connection")
            try:
                message = json.loads(line)
            except json.JSONDecodeError as exc:
                raise CheckFailed(f"{method}: non-JSON on stdout: {line!r}") from exc
            if message.get("id") != self._next_id:
                continue  # a notification
            if "error" in message:
                raise CheckFailed(f"{method}: {message['error']}")
            result: dict[str, Any] = message["result"]
            return result

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            raise CheckFailed(f"{name}: {result.get('content')}")
        payload: dict[str, Any] = json.loads(result["content"][0]["text"])
        return payload


def check(session: Session, receipts_path: str) -> None:
    init = session.request(
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "check-mcp-startup", "version": "1"},
        },
    )
    info = init["serverInfo"]
    if info["name"] != "inferrail":
        raise CheckFailed(f"unexpected server: {info}")
    print(f"ok: initialize ({info['name']} {info.get('version')})")
    session.send({"method": "notifications/initialized"})

    tools = {tool["name"] for tool in session.request("tools/list", {})["tools"]}
    if tools != EXPECTED_TOOLS:
        raise CheckFailed(f"tools/list: expected {sorted(EXPECTED_TOOLS)}, got {sorted(tools)}")
    print(f"ok: tools/list {sorted(tools)}")

    spend = session.call_tool("get_spend", {"by": "model", "receipts_path": receipts_path})
    if spend.get("error") != "receipts_file_not_found" or spend.get("groups") != []:
        raise CheckFailed(f"get_spend: {spend}")
    print("ok: get_spend (no receipts file yet)")

    # Port 1 is closed: proves the tool runs without contacting a gateway.
    health = session.call_tool(
        "get_health", {"base_url": "http://127.0.0.1:1", "receipts_path": receipts_path}
    )
    if health.get("gateway_reachable") is not False:
        raise CheckFailed(f"get_health: {health}")
    print("ok: get_health (reports an unreachable gateway)")


def main(argv: list[str]) -> int:
    command = argv[1:] if argv[:1] == ["--"] else argv
    if not command:
        print(__doc__, file=sys.stderr)
        return 2
    with (
        tempfile.TemporaryDirectory() as tmp,
        tempfile.TemporaryFile("w+", encoding="utf-8") as stderr,
    ):
        process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, text=True
        )
        try:
            check(Session(process), os.path.join(tmp, "none.jsonl"))
        except CheckFailed as exc:
            process.kill()
            process.wait()
            stderr.seek(0)
            print(f"FAILED: {exc}\n--- server stderr ---\n{stderr.read()}", file=sys.stderr)
            return 1
        finally:
            process.kill()
            process.wait()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
