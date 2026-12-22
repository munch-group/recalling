#!/usr/bin/env bash
# The checks to pass before a release: a clean working tree, a current
# pixi.lock, and the given pixi tasks (default: test and smoke, the unit
# tests and the whole example workflow), from scratch in a fresh clone of
# the current commit, so only what is committed counts (plus downloads/,
# which is git-ignored and copied in for software that cannot be downloaded
# without accepting a licence). Shared by the munch-group templates (tool,
# library, project): keep the copies the same.
#
# usage: tools/release-check.sh [TASK ...]    (or: pixi run release-check)
set -euo pipefail
cd "$(dirname "$0")/.."

if [ -n "$(git status --porcelain)" ]; then
  git status --short >&2
  echo "release check: commit or remove the changes above first" >&2
  exit 1
fi
commit=$(git rev-parse --short HEAD)

# Inside the project (.gwf/ is git-ignored), on the file system real runs
# use: some programs fail in /tmp when it is a network file system.
mkdir -p .gwf
tmp=$(mktemp -d "$PWD/.gwf/release-check.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
git clone -q . "$tmp/repo"
# Git submodules (a project's modules/) from this checkout's copies, at the
# commits recorded, so no network is needed. Without .gitmodules, git config
# exits 1: `|| true` keeps pipefail from ending the script there.
src=$PWD
{ git config -f .gitmodules --get-regexp '^submodule\..*\.path$' 2>/dev/null || true; } |
  while read -r _ path; do
    git -C "$tmp/repo" config "submodule.$path.url" "$src/$path"
    git -C "$tmp/repo" -c protocol.file.allow=always submodule -q update --init -- "$path"
  done
if [ -d downloads ]; then cp -r downloads "$tmp/repo/"; fi

cd "$tmp/repo"
# Unset what the calling pixi task set (PIXI_PROJECT_*, PIXI_WORKSPACE_*,
# CONDA_*), so the clone uses its own workspace and environments.
for var in $(compgen -e | grep -E '^(PIXI|CONDA)_' | grep -vE '^PIXI_(HOME|CACHE_DIR)$' || true); do
  unset "$var"
done
pixi install --locked --all   # fails if pixi.lock is out of date with pixi.toml
for task in "${@:-test smoke}"; do
  for t in $task; do pixi run "$t"; done
done

echo
echo "release check passed for $commit"
[ -n "${RELEASE_CHECK_QUIET:-}" ] || echo "Release it with: pixi run release <major|minor|patch> (runs these checks again)"
