#!/usr/bin/env bash
# Commit the staged changes with a message written by Claude, then offer to
# push. Shared by the munch-group templates (tool, library, project): keep
# the copies the same.
#
# usage: tools/git-commit.sh [git commit options]    (or: pixi run commit)
#
# Needs ANTHROPIC_API_KEY for the message; without it, runs plain
# `git commit`. Notebook diffs use nbdime when it is installed, so that
# re-executed notebooks (outputs only) do not drown the code changes.
#
# In a folder that walls boxes can write, `git push` would run what a box put
# in .git/config and .git/hooks, with your login. There it pushes with
# `walls push`, which shows what it sends and asks. Inside a box
# (WALLS_BOX=1), where nothing can be pushed, it prints that command.
set -euo pipefail

YELLOW=$'\e[33m'
RESET=$'\e[0m'
MODEL=${COMMIT_MESSAGE_MODEL:-claude-haiku-5-5}

if git diff --cached --quiet; then
  echo "Nothing is staged: git add the changes to commit first." >&2
  exit 1
fi

# GitHub refuses files over 100 MB and warns from 50 MB.
too_large=$(git diff --cached --name-only --diff-filter=AM -z |
            xargs -0 -r find 2>/dev/null -maxdepth 0 -type f -size +50M || true)
if [ -n "$too_large" ]; then
  echo "Too large to commit (over 50 MB): $too_large" >&2
  exit 1
fi

staged_diff() {
  local other nb=""
  other=$(git diff --cached -- ':!*.ipynb')
  if git diff --cached --name-only | grep -q '\.ipynb$'; then
    if command -v nbdiff >/dev/null; then
      nb=$(git diff --cached --name-only -- '*.ipynb' | while read -r f; do
             nbdiff -M -I -D -O HEAD "$f" 2>/dev/null || true; done)
      [ -n "$nb" ] || nb="(notebook changes are output-only re-executions)"
    else
      nb=$(git diff --cached --stat -- '*.ipynb')
    fi
  fi
  printf '%s\n%s\n' "$other" "${nb:+=== Notebook changes ===
$nb}"
}

message=""
if [ -n "${ANTHROPIC_API_KEY:-}" ]; then
  message=$(staged_diff | head -c 50000 | MODEL="$MODEL" python3 -c '
import json, os, sys, urllib.request
diff = sys.stdin.read()
body = json.dumps({
    "model": os.environ["MODEL"],
    "max_tokens": 300,
    "messages": [{"role": "user", "content":
        "Write a git commit message for this diff: a subject line under 72 "
        "characters, then (only if needed) a blank line and a short body "
        "saying why. Only the message, no quotes or explanation.\n\n" + diff}],
}).encode()
req = urllib.request.Request("https://api.anthropic.com/v1/messages", body, {
    "x-api-key": os.environ["ANTHROPIC_API_KEY"],
    "anthropic-version": "2023-06-01",
    "content-type": "application/json"})
try:
    with urllib.request.urlopen(req, timeout=60) as r:
        print(json.load(r)["content"][0]["text"].strip())
except Exception as e:
    print(f"(no message: {e})", file=sys.stderr)
') || true
fi

if [ -n "$message" ]; then
  printf '%s\n\n%s\n\n' "Commit message:" "$message"
  read -r -p "${YELLOW}Use this message? ${RESET}[Y/n/e(dit)] " choice
  case "$choice" in
    n|N) git commit "$@" ;;
    e|E) git commit -m "$message" --edit "$@" ;;
    *) git commit -m "$message" "$@" ;;
  esac
else
  git commit "$@"
fi

# Whether this repository lies in a folder that a walls box can write
# (`walls config walled` lists them, as "KIND  /PATH").
walled() {
  command -v walls >/dev/null || return 1
  local top line place list
  top=$(pwd -P)
  # When walls cannot say, `walls push` is the safe way.
  list=$(walls config walled 2>/dev/null) || return 0
  while IFS= read -r line; do
    case "$line" in */*) ;; *) continue ;; esac
    place="/${line#*/}"
    place="${place%  (missing)}"
    case "$top/" in "${place%/}"/*) return 0 ;; esac
  done <<< "$list"
  return 1
}

branch=$(git branch --show-current)
[ -n "$branch" ] || exit 0  # not on a branch: nothing to push
if [ "${WALLS_BOX:-}" = 1 ]; then
  echo "In a walls box: push with 'walls push $branch' in a terminal outside the box."
  exit 0
fi
cd "$(git rev-parse --show-toplevel)"
if walled; then
  exec walls push "$branch"
fi
read -r -p "${YELLOW}Push $branch? ${RESET}[Y/n] " choice
case "$choice" in
  n|N) ;;
  *) git push ;;
esac
