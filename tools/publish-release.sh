#!/usr/bin/env bash
# Shared by the munch-group templates (tool, library, project): keep the
# copies the same.
#
# Run by CI on main after the tests pass: if VERSION is newer than every
# release (vX.Y.Z tag), create the tag and the GitHub release on the commit
# checked out. Otherwise do nothing, so every push to main may run it.
# tools/release.sh makes the commits that set a new version.
#
# usage: tools/publish-release.sh VERSION [--dry-run]
#   needs the tags fetched (actions/checkout with fetch-depth: 0) and, unless
#   --dry-run, gh logged in (GH_TOKEN) with permission to write contents.
set -euo pipefail

version=${1:?usage: tools/publish-release.sh VERSION [--dry-run]}
dry_run=false
[ "${2:-}" = --dry-run ] && dry_run=true

# Versions are X.Y.Z or X.Y.ZrcN (also X.Y.Z.rcN), and an rc comes before
# its X.Y.Z.
valid() { echo "$1" | grep -qE '^[0-9]+\.[0-9]+\.[0-9]+(\.?rc[0-9]+)?$'; }
final() { local v=${1%%rc*}; echo "${v%.}"; }
key() { case $1 in *rc*) echo "$(final "$1").${1##*rc}" ;; *) echo "$1.999999" ;; esac; }
newest() {  # the newest of the versions given
  for v in "$@"; do echo "$(key "$v") $v"; done | sort -V | tail -1 | cut -d' ' -f2
}
summary() { echo "$*"; [ -z "${GITHUB_STEP_SUMMARY:-}" ] || echo "$*" >> "$GITHUB_STEP_SUMMARY"; }

valid "$version" || { echo "::error::'$version' is not a version like 1.2.3 or 1.2.3rc1"; exit 1; }
tag="v$version"
if [ "$version" = 0.0.0 ]; then
  summary "Version 0.0.0: not released yet (pixi run release minor makes the first release)."
  exit 0
fi
if git rev-parse -q --verify "refs/tags/$tag" >/dev/null; then
  summary "$tag is released already: nothing to do."
  exit 0
fi
tags=$(git tag --list 'v*' | sed 's/^v//' | while read -r v; do valid "$v" && echo "$v"; done || true)
if [ -n "$tags" ]; then
  # shellcheck disable=SC2086
  latest=$(newest $tags)
  if [ "$(newest "$version" "$latest")" != "$version" ]; then
    summary "Version $version is older than the latest release, v$latest: nothing to do."
    exit 0
  fi
fi

if [[ "$version" == *rc* ]]; then flag=--prerelease; else flag=--latest; fi
sha=$(git rev-parse HEAD)
repo=()
[ -z "${GITHUB_REPOSITORY:-}" ] || repo=(--repo "$GITHUB_REPOSITORY")
if $dry_run; then
  summary "(dry run) would release $tag at $sha"
  exit 0
fi
gh release create "$tag" "${repo[@]}" --target "$sha" --title "$tag" --generate-notes "$flag"
summary "Released $tag at $sha."
