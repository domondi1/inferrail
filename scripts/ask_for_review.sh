#!/usr/bin/env bash
# One open issue per kind of generated update, with a link that opens its pull request.
# A pull request opened by a person starts every check; one opened by a workflow's own token doesn't.
#
#   ask_for_review.sh ask TITLE BRANCH [DETAILS_FILE]   open or update the issue; fails once it has waited two weeks
#   ask_for_review.sh close TITLE                       close it: there is nothing left to review
#
# Needs gh with `issues: write`, GITHUB_REPOSITORY and GITHUB_REPOSITORY_OWNER (set by GitHub Actions).
set -euo pipefail
max_days=13  # the jobs run weekly: 13, so the third run fails even if it starts a little earlier
action="$1" title="$2"

# Only issues opened by GitHub Actions: anyone can open one with the same title.
number="$(gh issue list --app github-actions --state open --limit 100 --json number,title |
  TITLE="$title" python3 -c 'import json, os, sys
print(next((i["number"] for i in json.load(sys.stdin) if i["title"] == os.environ["TITLE"]), ""))')"

if [ "$action" = close ]; then
  if [ -n "$number" ]; then gh issue close "$number" --comment "Nothing left to review."; fi
  exit 0
fi

branch="$3" details="${4:-}"
if [ -z "$number" ]; then
  address="$(gh issue create --title "$title" --body "Being prepared." --assignee "$GITHUB_REPOSITORY_OWNER")"
  number="${address##*/}"
fi
body="$(mktemp)"
{
  echo "[Open the pull request](https://github.com/$GITHUB_REPOSITORY/compare/main...$branch?expand=1&body=Closes%20%23$number), check it and merge it."
  echo "It replaces any earlier branch of this kind. Nothing is published until it is merged."
  if [ -n "$details" ]; then
    printf '\n````\n'
    head -c 50000 "$details"
    printf '\n````\n'
  fi
} > "$body"
gh issue edit "$number" --body-file "$body"

created="$(gh issue view "$number" --json createdAt --jq .createdAt)"
days=$((($(date -u +%s) - $(date -u -d "$created" +%s)) / 86400))
if [ "$days" -ge "$max_days" ]; then
  echo "::error::'$title' has waited $days days: issue #$number"
  exit 1
fi
