#!/usr/bin/env bash
# Checks that the committed viewer bundle (src/inspect_ai/_view/dist), which
# the wheel ships, is a build of the pinned ts-mono submodule. Run inside the
# checkout being checked. Shared by .github/actions/build-dist and the
# dist-validation job in .github/workflows/log_viewer.yml.
#
#   viewer-dist.sh export <dir>   write the pinned ts-mono commit's files to <dir>
#   viewer-dist.sh check <build>  compare a viewer build with the committed bundle
set -euo pipefail

DIST=src/inspect_ai/_view/dist
SUBMODULE=src/inspect_ai/_view/ts-mono

fail() {
  echo "::error::$1"
  exit 1
}

TEMP_ROOT="${RUNNER_TEMP:-${TMPDIR:-/tmp}}"

# Writes the files of the ts-mono commit recorded in HEAD, read from git
# objects, so the build does not depend on the submodule's working tree. A
# build outside the checkout also leaves the committed bundle in place: built
# in the submodule, the viewer replaces src/inspect_ai/_view/dist with its
# output.
export_source() {
  local dest="$1" entry pinned head index
  entry="$(git ls-tree HEAD "$SUBMODULE")"
  if [ "${entry%% *}" != 160000 ]
  then
    fail "$SUBMODULE is missing or not a submodule in the commit."
  fi
  pinned="$(git rev-parse "HEAD:$SUBMODULE")"
  # In a directory that is not a repository of its own, git answers for the
  # enclosing checkout.
  if [ ! -d "$SUBMODULE" ] || [ -n "$(git -C "$SUBMODULE" rev-parse --show-prefix)" ]
  then
    fail "$SUBMODULE is not checked out. Check out the repository with submodules."
  fi
  head="$(git -C "$SUBMODULE" rev-parse HEAD)"
  if [ "$head" != "$pinned" ]
  then
    fail "$SUBMODULE is checked out at $head, but the commit pins $pinned."
  fi
  mkdir -p "$dest"
  if [ -n "$(ls -A "$dest")" ]
  then
    fail "Export directory $dest is not empty."
  fi
  dest="$(cd "$dest" && pwd)"
  index="$(mktemp -d "$TEMP_ROOT/viewer-source-index.XXXXXX")/index"
  GIT_INDEX_FILE="$index" git -C "$SUBMODULE" read-tree "$pinned"
  GIT_INDEX_FILE="$index" git -C "$SUBMODULE" checkout-index --all --prefix="$dest/"
  echo "Exported ts-mono $pinned to $dest"
}

# Compares the build output with the committed bundle as git trees, not
# through the working tree: the build's copy into the bundle can be skipped,
# and the working tree follows .gitignore and .gitattributes, which a pull
# request controls. A tree hash covers paths, contents, modes, symlinks and
# submodules. Source maps are built but not committed.
check_dist() {
  local build="$1" git_dir built entry committed
  if [ ! -d "$build" ]
  then
    fail "Viewer build output $build not found."
  fi
  build="$(cd "$build" && pwd)"
  find "$build" -type f -name '*.map' -delete
  git_dir="$(git rev-parse --absolute-git-dir)"
  GIT_INDEX_FILE="$(mktemp -d "$TEMP_ROOT/viewer-dist-index.XXXXXX")/index"
  export GIT_INDEX_FILE
  git --git-dir="$git_dir" --work-tree="$build" -C "$build" add --all --force .
  built="$(git --git-dir="$git_dir" write-tree)"
  unset GIT_INDEX_FILE
  entry="$(git ls-tree HEAD "$DIST")"
  if [ "${entry%% *}" != 040000 ]
  then
    fail "$DIST is missing or not a directory in the commit."
  fi
  committed="$(git rev-parse "HEAD:$DIST")"
  if [ "$built" != "$committed" ]
  then
    git --no-pager diff --stat "$committed" "$built"
    git --no-pager diff "$committed" "$built"
    echo "::error::$DIST is out of sync with the build of the pinned ts-mono source."
    echo ""
    echo "The build output differs from the committed bundle. Run:"
    echo "  cd $SUBMODULE"
    echo "  pnpm --filter @meridianlabs/log-viewer build"
    echo ""
    echo "Then commit the updated dist/ directory."
    exit 1
  fi
  echo "$DIST matches the build of the pinned ts-mono source ($committed)."
}

if [ "$#" -ne 2 ]
then
  fail "Usage: viewer-dist.sh export <dir> | check <build>"
fi

# Paths given on the command line are relative to the caller's directory.
case "$2" in
  /*) path="$2" ;;
  *) path="$PWD/$2" ;;
esac
cd "$(git rev-parse --show-toplevel)"

case "$1" in
  export) export_source "$path" ;;
  check) check_dist "$path" ;;
  *) fail "Unknown command '$1'. Usage: viewer-dist.sh export <dir> | check <build>" ;;
esac
