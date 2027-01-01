"""scripts/ask_for_review.sh, run against a stand-in `gh` that keeps its issues in a file."""

import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts" / "ask_for_review.sh"
TITLE = "Pricing update waiting for review"
GH = f"""#!{sys.executable}
import datetime, json, os, sys
store = os.environ["STORE"]
issues = json.load(open(store))
args = sys.argv[1:]
option = lambda name: args[args.index(name) + 1]
verb = args[1]
if verb == "list":
    assert option("--app") == "github-actions" and option("--state") == "open"
    open_ones = [i for i in issues if i["bot"] and i["open"]]
    print(json.dumps([{{"number": i["number"], "title": i["title"]}} for i in open_ones]))
elif verb == "create":
    assert option("--assignee") == "owner"
    now = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    number = len(issues) + 1
    issues.append({{"number": number, "title": option("--title"), "bot": True, "open": True,
                   "created": now, "body": option("--body")}})
    print(f"https://github.com/owner/repo/issues/{{number}}")
else:
    issue = issues[int(args[2]) - 1]
    if verb == "edit":
        issue["body"] = open(option("--body-file")).read()
    elif verb == "close":
        issue["open"] = False
    elif verb == "view":
        print(issue["created"])
json.dump(issues, open(store, "w"))
"""


@pytest.fixture
def run(tmp_path):
    (tmp_path / "gh").write_text(GH)
    (tmp_path / "gh").chmod(0o755)
    store = tmp_path / "issues.json"
    store.write_text("[]")

    def call(*args, issues=None):
        if issues is not None:
            store.write_text(json.dumps(issues))
        env = os.environ | {
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "STORE": str(store),
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_REPOSITORY_OWNER": "owner",
        }
        done = subprocess.run([SCRIPT, *args], capture_output=True, text=True, env=env)
        return done, json.loads(store.read_text())

    return call


def issue(days=0, **fields):
    created = dt.datetime.now(dt.UTC) - dt.timedelta(days=days, minutes=5)
    return {"number": 1, "title": TITLE, "bot": True, "open": True, "body": "old",
            "created": created.strftime("%Y-%m-%dT%H:%M:%SZ")} | fields  # fmt: skip


def test_two_updates_share_one_issue_that_links_the_newest_branch(run, tmp_path):
    details = tmp_path / "sync.txt"
    details.write_text("+ some-model $4/$20\n")
    run("ask", TITLE, "pricing-sync/a", str(details))
    done, issues = run("ask", TITLE, "pricing-sync/b", str(details))
    assert done.returncode == 0, done.stderr
    assert len(issues) == 1
    link = "https://github.com/owner/repo/compare/main...pricing-sync/b?expand=1&body=Closes%20%231"
    assert link in issues[0]["body"] and "pricing-sync/a" not in issues[0]["body"]
    assert "+ some-model $4/$20" in issues[0]["body"]


@pytest.mark.parametrize("days,code", [(12, 0), (13, 1)])
def test_an_update_nobody_reviews_turns_the_run_red(run, days, code):
    done, issues = run("ask", TITLE, "pricing-sync/b", issues=[issue(days)])
    assert done.returncode == code
    assert ("has waited 13 days: issue #1" in done.stdout) is bool(code)
    assert "pricing-sync/b" in issues[0]["body"]


def test_someone_elses_issue_with_the_same_title_is_left_alone(run):
    done, issues = run("ask", TITLE, "pricing-sync/b", issues=[issue(99, bot=False)])
    assert done.returncode == 0
    assert issues[0]["body"] == "old" and len(issues) == 2


def test_closing_works_with_and_without_an_open_issue(run):
    done, issues = run("close", TITLE, issues=[issue(3)])
    assert done.returncode == 0 and not issues[0]["open"]
    done, _ = run("close", TITLE)
    assert done.returncode == 0
