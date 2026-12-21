#!/usr/bin/env bash
# Release a new version of this module. Parent projects pin the submodule to
# these versions (the git tags vX.Y.Z).
#
# usage: tools/release.sh <major|minor|patch|X.Y.Z> [--pre] [--dry-run]
#        (or: pixi run release <...>)
#
#   major, minor, patch  bump the current version (1.2.3 -> 2.0.0, 1.3.0, 1.2.4)
#   X.Y.Z or X.Y.ZrcN    release exactly this version
#   --pre                make it a release candidate (1.3.0rc1, then rc2, ...)
#   --dry-run            run the checks and show the new version, changing nothing
#
# Needs no network or login. It checks that main is clean, runs
# tools/release-check.sh (unit tests and the example workflow in a fresh
# clone) and commits the new version in pixi.toml as "Release vX.Y.Z".
# Then push main (`walls push main` in a walls box). That is all: the Tests
# workflow releases it on GitHub. Its release job runs when the tests pass
# on main and pixi.toml has a version newer than every release, and creates
# the tag and the GitHub release on the commit pushed.
#
# Versions: major when a configuration that worked before no longer does or
# gives different results, minor for new features and settings, patch for
# fixes. The current version is the one in pixi.toml (or the latest local
# vX.Y.Z tag, if that is newer).
set -euo pipefail

usage() {  # print the comment block at the top of this file, and stop
  sed -n '2,/^set -e/p' "$0" | sed '$d; s/^# \{0,1\}//'
  exit 0
}

die() {
  echo "error: $*" >&2
  exit 1
}

# Versions are X.Y.Z or X.Y.ZrcN, and X.Y.ZrcN comes before X.Y.Z.
valid() { echo "$1" | grep -qE '^[0-9]+\.[0-9]+\.[0-9]+(rc[0-9]+)?$'; }
key() { case $1 in *rc*) echo "${1%%rc*}.${1##*rc}" ;; *) echo "$1.999999" ;; esac; }
newest() {  # the newest of the versions given
  for v in "$@"; do echo "$(key "$v") $v"; done | sort -V | tail -1 | cut -d' ' -f2
}

kind="" pre=false dry_run=false
for arg in "$@"; do
  case $arg in
    --pre) pre=true ;;
    --dry-run) dry_run=true ;;
    -h|--help) usage ;;
    -*) die "unknown option $arg" ;;
    *) [ -z "$kind" ] || die "give one version or bump kind"; kind=$arg ;;
  esac
done
[ -n "$kind" ] || die "give major, minor, patch or a version (see --help)"

cd "$(git rev-parse --show-toplevel)"
[ -f .copier-answers.yml ] || die "run this in a module repository"
[ "$(git branch --show-current)" = main ] || die "not on main"
[ -z "$(git status --porcelain)" ] || die "the working tree is not clean"
$dry_run || [ -n "$(git config user.email || true)" ] ||
  die "git does not know who you are: git config user.name \"Your Name\"; git config user.email you@example.org"

current=$(sed -n 's/^version *= *"\([^"]*\)".*/\1/p' pixi.toml | head -1)
valid "$current" || die "pixi.toml has no version like 1.2.3 (found '$current')"
tags=$(git tag --list 'v*' | sed 's/^v//' | while read -r v; do valid "$v" && echo "$v"; done || true)
# shellcheck disable=SC2086
base=$(newest "$current" $tags)
IFS=. read -r major minor patch <<< "${base%%rc*}"
# After a release candidate of V, a bump that V already makes gives V itself:
# after 1.3.0rc1, minor and patch give 1.3.0 (minor --pre gives 1.3.0rc2)
# and major gives 2.0.0.
rc=false
[[ "$base" == *rc* ]] && rc=true
case $kind in
  major) if $rc && [ "$minor.$patch" = 0.0 ]; then version=${base%%rc*}; else version="$((major + 1)).0.0"; fi ;;
  minor) if $rc && [ "$patch" = 0 ]; then version=${base%%rc*}; else version="$major.$((minor + 1)).0"; fi ;;
  patch) if $rc; then version=${base%%rc*}; else version="$major.$minor.$((patch + 1))"; fi ;;
  *)
    version=${kind#v}
    valid "$version" || die "$kind is not a version like 1.2.3 or 1.2.3rc1"
    ;;
esac
if $pre && [[ "$version" != *rc* ]]; then
  last_rc=$(printf '%s\n' "$base" $tags | sed -n "s/^${version//./\\.}rc\([0-9]*\)$/\1/p" | sort -n | tail -1)
  version="${version}rc$(( ${last_rc:-0} + 1 ))"
fi
[ "$version" != "$base" ] && [ "$(newest "$version" "$base")" = "$version" ] ||
  die "$version is not newer than the current version, $base"

echo "Current version: $base"
echo "New release:     v$version of $(git log -1 --format='%h %s')"
echo

RELEASE_CHECK_QUIET=1 bash tools/release-check.sh
echo

if $dry_run; then
  echo "(dry run) would set version = \"$version\" in pixi.toml and commit it as \"Release v$version\""
  exit 0
fi

# Only the first version line: the [workspace] one.
awk -v v="$version" '!done && /^version *= *"/ { sub(/"[^"]*"/, "\"" v "\""); done = 1 } 1' \
  pixi.toml > pixi.toml.new && mv pixi.toml.new pixi.toml
git commit -q -m "Release v$version" pixi.toml
sha=$(git rev-parse HEAD)
name=$(basename "$(git remote get-url origin 2>/dev/null || pwd)" .git)
cat <<EOF
Committed $(git rev-parse --short HEAD) "Release v$version". Push main (walls push main) and
GitHub releases it as v$version once the Tests workflow passes.

To use it in a parent project:
  cd modules/$name && git fetch --tags && git checkout v$version && cd ../..
  git commit -am "Use $name v$version"
or, if the parent cannot fetch from GitHub, from this checkout:
  cd modules/$name && git fetch $PWD main && git checkout $sha && cd ../..

If you do not release it after all, undo the commit before pushing: git reset --hard HEAD~1
EOF
