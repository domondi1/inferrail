"""Offline tests for scripts/mcp_registry_sync.py, with an invented product."""

from __future__ import annotations

import email.message
import importlib.util
import io
import json
import urllib.error
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "mcp_registry_sync", Path(__file__).resolve().parents[2] / "scripts" / "mcp_registry_sync.py"
)
sync = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sync)

ENTRY = {
    "name": "io.github.acme/phone-calls",
    "version": "2.0.0",
    "description": "Phone calls by API. $0.30 a call, or $29 a month.",
    "remotes": [{"type": "streamable-http", "url": "https://acme.test/mcp/"}],
}


def error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("u", code, "x", email.message.Message(), None)


def world(
    registry=None, meta=None, version="2.0.0", says="$0.30 a call or $29.00 monthly", tools=1
):
    """A registry that holds `registry` (an entry, an error or nothing) and a live server."""

    def get(url, message=None):
        if message is None:
            if isinstance(registry, Exception):
                raise registry
            if registry is None:
                raise error(404)
            return {"server": registry, "_meta": {sync.OFFICIAL: meta or {"isLatest": True}}}
        if message["method"] == "initialize":
            return {"result": {"serverInfo": {"version": version}}}
        return {"result": {"tools": [{"name": "call", "description": says}] * tools}}

    return get


def test_any_entry_with_a_remote_counts_and_local_ones_do_not(tmp_path):
    for name, entry in {"phone": ENTRY, "local": {"name": "x", "packages": []}}.items():
        (tmp_path / "mcp" / name).mkdir(parents=True)
        (tmp_path / "mcp" / name / "server.json").write_text(json.dumps(entry))
    assert list(sync.entries(tmp_path)) == ["phone"]
    assert set(sync.entries()) >= {"web-read", "robust-read", "address-intelligence"}


def test_a_new_version_goes_out_once_the_live_server_runs_it():
    assert sync.plan({"phone": ENTRY}, world())[0] == ["phone"]


@pytest.mark.parametrize(
    "live", [{"version": "1.9.0"}, {"says": "$0.25 a call or $29 monthly"}, {"tools": 0}]
)
def test_an_entry_that_is_not_deployed_waits_without_failing(live):
    ready, [note], errors = sync.plan({"phone": ENTRY}, world(**live), lambda k: 1)
    assert (ready, errors) == ([], [])
    assert "::warning::" in note
    ready, _, [problem] = sync.plan({"phone": ENTRY}, world(**live), lambda k: 4)
    assert ready == [] and "waited over 3 days" in problem


def test_a_published_version_is_never_sent_again():
    ready, _, errors = sync.plan({"phone": ENTRY}, world(ENTRY))
    assert (ready, errors) == ([], [])


def test_changed_content_without_a_new_version_is_an_error():
    other = ENTRY | {"description": "Phone calls. $0.20 a call."}
    ready, _, [problem] = sync.plan({"phone": ENTRY}, world(other))
    assert ready == [] and "raise its version" in problem


def test_a_deleted_listing_stays_deleted():
    assert sync.plan({"phone": ENTRY}, world(ENTRY, {"status": "deleted"}))[0::2] == ([], [])


def test_a_published_entry_that_no_longer_matches_is_reported():
    for get in (world(ENTRY, says="$0.50"), world(ENTRY, {"isLatest": False})):
        ready, _, [problem] = sync.plan({"phone": ENTRY}, get)
        assert ready == [] and problem


def test_an_incomplete_entry_stops_no_other():
    ready, _, [problem] = sync.plan({"bad": {"remotes": [{}]}, "phone": ENTRY}, world())
    assert ready == ["phone"] and "bad couldn't be checked" in problem


def test_an_unreadable_registry_publishes_nothing_and_stops_no_other_entry():
    broken = ENTRY | {"name": "io.github.acme/broken"}
    good = world()

    def get(url, message=None):
        if "broken" in url:
            raise error(503)
        return good(url, message)

    ready, _, [problem] = sync.plan({"broken": broken, "phone": ENTRY}, get)
    assert ready == ["phone"] and "couldn't be checked" in problem


def test_reading_retries_passing_errors_only(monkeypatch):
    answers = [error(503), OSError("reset"), io.BytesIO(b'{"ok": 1}')]

    def urlopen(req, timeout):
        x = answers.pop(0)
        if isinstance(x, Exception):
            raise x
        return x

    monkeypatch.setattr(sync.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(sync.time, "sleep", lambda s: None)
    assert sync.read("https://acme.test") == {"ok": 1}
    answers[:] = [io.BytesIO(b'event: message\ndata: {"ok": 2}\n\n')]
    assert sync.read("https://acme.test") == {"ok": 2}
    answers[:] = [error(404), io.BytesIO(b"{}")]
    with pytest.raises(urllib.error.HTTPError):
        sync.read("https://acme.test")
    assert len(answers) == 1
