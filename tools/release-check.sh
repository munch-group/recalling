#!/usr/bin/env bash
# The checks to pass before tagging a release: a clean working tree, a
# current pixi.lock, the unit tests and the whole example workflow from
# scratch. Runs in a fresh clone of the current commit, so only what is
# committed counts (plus downloads/, which is git-ignored and copied in for
# software that cannot be downloaded without accepting a licence).
#
# usage: tools/release-check.sh    (or: pixi run release-check)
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
if [ -d downloads ]; then cp -r downloads "$tmp/repo/"; fi

cd "$tmp/repo"
# Unset what the calling pixi task set (PIXI_PROJECT_*, PIXI_WORKSPACE_*,
# CONDA_*), so the clone uses its own workspace and environments.
for var in $(compgen -e | grep -E '^(PIXI|CONDA)_' | grep -vE '^PIXI_(HOME|CACHE_DIR)$' || true); do
  unset "$var"
done
pixi install --locked --all   # fails if pixi.lock is out of date with pixi.toml
pixi run test
pixi run smoke

echo
echo "release check passed for $commit"
[ -n "${RELEASE_CHECK_QUIET:-}" ] || echo "Release it with: pixi run release <major|minor|patch> (runs these checks again)"
