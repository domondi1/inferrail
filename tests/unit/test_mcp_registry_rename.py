"""The Address Intelligence registry rename changes only its two names; resumable, undoable."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("rename", ROOT / "scripts" / "mcp_registry_rename.py")
assert spec and spec.loader
rn = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rn)


class Registry:
    """A fake registry with the real one's rule: no two non-deleted entries share a remote URL."""

    def __init__(
        self, old: str | None = "active", new: str | None = None, fail: set[str] = frozenset()
    ):
        self.state: dict[str, str] = {}
        if old:
            self.state[rn.OLD] = old
        if new:
            self.state[rn.NEW] = new
        self.fail, self.calls = set(fail), []

    def get(self, name: str) -> list[dict]:
        if name not in self.state:
            return []
        return [{"version": "1.2.2", "status": self.state[name],
                 "server": {"version": "1.2.2", "remotes": [{"url": rn.URL}]}}]  # fmt: skip

    def run(self, *args: str, cwd: Path | None = None) -> None:
        self.calls.append(args)
        if args[0] in self.fail or (args[0] == "status" and f"status:{args[2]}" in self.fail):
            raise subprocess.CalledProcessError(1, args)
        if args[0] == "publish":
            assert all(s == "deleted" for n, s in self.state.items() if n != rn.NEW), "URL in use"
            self.state[rn.NEW] = "active"
        else:
            name, status = args[-2], args[2]
            assert name in (rn.OLD, rn.NEW), f"touched {name}"
            if status == "active":
                assert all(s == "deleted" for n, s in self.state.items() if n != name), "URL in use"
            self.state[name] = status


def test_entry_file_names_the_new_name_and_the_same_remote():
    assert rn.check_entry_file()["name"] == rn.NEW


def test_rename_deletes_old_then_publishes_new():
    reg = Registry()
    assert rn.rename(reg.get, reg.run) == "renamed"
    assert reg.state == {rn.OLD: "deleted", rn.NEW: "active"}
    assert [c[0] for c in reg.calls] == ["status", "publish"]
    assert reg.calls[0][-2:] == (rn.OLD, "1.2.2")  # one exact version, no bulk prompt


def test_rename_resumes_after_an_interruption_between_delete_and_publish():
    reg = Registry(old="deleted")
    assert rn.rename(reg.get, reg.run) == "renamed"
    assert [c[0] for c in reg.calls] == ["publish"]


def test_rename_run_again_changes_nothing():
    reg = Registry(old="deleted", new="active")
    assert rn.rename(reg.get, reg.run) == "already done" and reg.calls == []


def test_failed_publish_restores_the_old_entry():
    reg = Registry(fail={"publish"})
    with pytest.raises(subprocess.CalledProcessError):
        rn.rename(reg.get, reg.run)
    assert reg.state == {rn.OLD: "active"}


def test_failed_restore_says_how_to_recover(capsys):
    reg = Registry(fail={"publish", "status:active"})
    with pytest.raises(subprocess.CalledProcessError):
        rn.rename(reg.get, reg.run)
    assert "RESTORE FAILED" in capsys.readouterr().out and reg.state[rn.OLD] == "deleted"
    reg.fail.clear()
    assert rn.restore(reg.get, reg.run) == "restored" and reg.state == {rn.OLD: "active"}


def test_restore_undoes_a_completed_rename():
    reg = Registry(old="deleted", new="active")
    assert rn.restore(reg.get, reg.run) == "restored"
    assert reg.state == {rn.OLD: "active", rn.NEW: "deleted"}


def test_stops_before_any_change_when_an_entry_points_elsewhere():
    reg = Registry()
    real = reg.get
    reg.get = lambda n: [
        {**v, "server": {"remotes": [{"url": "https://other.example/mcp"}]}} for v in real(n)
    ]
    with pytest.raises(rn.Stop):
        rn.rename(reg.get, reg.run)
    assert reg.calls == []


def test_stops_when_old_is_missing_or_both_are_active():
    for reg in (Registry(old=None), Registry(old="active", new="active")):
        with pytest.raises(rn.Stop):
            rn.rename(reg.get, reg.run)
        assert reg.calls == []


def test_only_the_two_names_can_change():
    assert rn.OLD != rn.NEW and not set(rn.KEEP) & {rn.OLD, rn.NEW}
    reg = Registry()
    rn.rename(reg.get, reg.run)
    assert {c[-2] for c in reg.calls if c[0] == "status"} == {rn.OLD}


def test_verify_flags_a_changed_entry_and_missing_search_words():
    keep = {n: [{"version": "1", "status": "active", "server": {}}] for n in rn.KEEP}
    before = {**keep, rn.OLD: [{"version": "1.2.2", "status": "active"}], rn.NEW: []}
    after = {**keep, rn.OLD: [{"version": "1.2.2", "status": "deleted"}],
             rn.NEW: [{"version": "1.2.2", "status": "active"}]}  # fmt: skip
    assert rn.verify("rename", before, after, lambda w: [rn.NEW]) == []
    changed = {**after, rn.KEEP[1]: [{"version": "1", "status": "deleted", "server": {}}]}
    assert rn.verify("rename", before, changed, lambda w: [rn.NEW]) == [f"{rn.KEEP[1]} changed"]
    missing = rn.verify("rename", before, after, lambda w: [rn.NEW] if w != "wallet" else [])
    assert missing == [f"search 'wallet' does not find {rn.NEW}"]


def test_name_contains_every_search_word():
    assert all(w in rn.NEW for w in rn.SEARCH_WORDS)
