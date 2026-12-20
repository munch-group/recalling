#!/usr/bin/env bash
# Release a new version of this module. Parent projects pin the submodule to
# these versions, which live only in the git tags (vX.Y.Z).
#
# usage: tools/release.sh <major|minor|patch|X.Y.Z> [--pre] [--dry-run]
#        (or: pixi run release <...>)
#
#   major, minor, patch  bump the latest release (v1.2.3 -> v2.0.0, v1.3.0, v1.2.4)
#   X.Y.Z or X.Y.ZrcN    release exactly this version
#   --pre                make it a release candidate (v1.3.0rc1, then rc2, ...)
#   --dry-run            run the checks and show the command, without tagging
#
# Runs where the repository is checked out and needs no network or login:
# it checks that main is clean, runs tools/release-check.sh (unit tests and
# the example workflow in a fresh clone), tags the commit locally, and prints
# one gh command. Run that anywhere you are logged in to GitHub (it does not
# touch this folder): it checks that the Tests workflow passed on the commit,
# which must be pushed, and creates the GitHub release and with it the tag.
#
# Versions: major when a configuration that worked before no longer does or
# gives different results, minor for new features and settings, patch for
# fixes. The latest release is read from the local tags, which this script
# keeps in step.
set -euo pipefail

usage() {  # print the comment block at the top of this file, and stop
  sed -n '2,/^set -e/p' "$0" | sed '$d; s/^# \{0,1\}//'
  exit 0
}

die() {
  echo "error: $*" >&2
  exit 1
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

# owner/name of the GitHub repository, from the origin URL
url=$(git remote get-url origin)
repo=$(echo "$url" | sed -E 's#^(https://github\.com/|git@github\.com:|ssh://git@github\.com/)##; s#\.git$##')
[[ "$repo" =~ ^[^/]+/[^/]+$ ]] || die "origin ($url) is not a GitHub repository"
name=${repo#*/}

# The latest final release, from local tags of the form vX.Y.Z.
latest=$(git tag --list 'v*' | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' |
         sed 's/^v//' | sort -t. -k1,1n -k2,2n -k3,3n | tail -1 || true)
latest=${latest:-0.0.0}
IFS=. read -r major minor patch <<< "$latest"

case $kind in
  major) version="$((major + 1)).0.0" ;;
  minor) version="$major.$((minor + 1)).0" ;;
  patch) version="$major.$minor.$((patch + 1))" ;;
  *)
    version=${kind#v}
    echo "$version" | grep -qE '^[0-9]+\.[0-9]+\.[0-9]+(rc[0-9]+)?$' ||
      die "$kind is not a version like 1.2.3 or 1.2.3rc1"
    ;;
esac
if $pre && [[ "$version" != *rc* ]]; then
  last_rc=$(git tag --list "v${version}rc*" | sed "s/^v${version}rc//" |
            grep -E '^[0-9]+$' | sort -n | tail -1 || true)
  version="${version}rc$(( ${last_rc:-0} + 1 ))"
fi
tag="v$version"
git rev-parse -q --verify "refs/tags/$tag" >/dev/null && die "$tag exists already"

sha=$(git rev-parse HEAD)
short=$(git rev-parse --short HEAD)
echo "Latest release: v$latest"
echo "New release:    $tag of $repo at $(git log -1 --format='%h %s')"
echo

RELEASE_CHECK_QUIET=1 bash tools/release-check.sh

if [[ "$version" == *rc* ]]; then flag=--prerelease; else flag=--latest; fi
ci="gh run list --repo $repo --workflow test.yml --commit $sha --json conclusion -q '.[0].conclusion'"
create="gh release create $tag --repo $repo --target $sha --title $tag --generate-notes $flag"
command="[ \"\$($ci)\" = success ] && $create || echo \"not released: the Tests workflow has not passed on $short (or it is not pushed)\""

echo
if $dry_run; then
  echo "(dry run) would tag $short as $tag here and print this command:"
  echo
  echo "  $command"
  exit 0
fi
git tag "$tag" "$sha"
cat <<EOF
Tagged $short as $tag here. Push main if you have not, then release it on
GitHub with this command, run anywhere you are logged in with gh:

  $command

To use it in a parent project:
  cd modules/$name && git fetch --tags && git checkout $tag && cd ../..
  git commit -am "Use $name $tag"
or, if the parent cannot fetch from GitHub, from this checkout:
  cd modules/$name && git fetch $(pwd) tag $tag && git checkout $tag && cd ../..

If you do not release it after all, remove the local tag: git tag -d $tag
EOF
