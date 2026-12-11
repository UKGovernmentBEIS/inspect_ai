#!/usr/bin/env bash
# Checks that the committed viewer bundle (src/inspect_ai/_view/dist), which
# the wheel ships, is a build of the pinned ts-mono submodule. Run inside the
# checkout being checked. Shared by .github/actions/check-viewer-dist,
# .github/actions/build-dist and the dist-validation job in
# .github/workflows/log_viewer.yml.
#
#   viewer-dist.sh export <dir>       write the pinned ts-mono commit's files to <dir>
#   viewer-dist.sh check <build> [<commit>]
#                                     compare a viewer build with the bundle committed
#                                     in <commit> (default: HEAD)
#   viewer-dist.sh packaged <commit>  fail unless the checkout is at <commit> and its
#                                     bundle files are the committed bundle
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

# Prints the id of the git tree holding a directory's files, ignored files
# included. The index is a temporary one, and git reads the directory as its
# own work tree, so the checkout's index, .gitignore and .gitattributes do not
# apply. Further arguments are options for the git command that reads the
# files.
tree_of() {
  local dir="$1" git_dir index
  shift
  git_dir="$(git rev-parse --absolute-git-dir)"
  index="$(mktemp -d "$TEMP_ROOT/viewer-dist-index.XXXXXX")/index"
  GIT_INDEX_FILE="$index" git "$@" --git-dir="$git_dir" --work-tree="$dir" -C "$dir" add --all --force .
  GIT_INDEX_FILE="$index" git --git-dir="$git_dir" write-tree
}

# Prints the id of the bundle's tree in a commit (default: HEAD); fails if
# the commit has no such directory.
committed_tree() {
  local commit="${1:-HEAD}" entry
  entry="$(git ls-tree "$commit" "$DIST")"
  [ "${entry%% *}" = 040000 ] && git rev-parse "$commit:$DIST"
}

NOT_COMMITTED="$DIST is missing or not a directory in the commit."

# Compares the build output with the committed bundle as git trees, not
# through the working tree: the build's copy into the bundle can be skipped,
# and the working tree follows .gitignore and .gitattributes, which a pull
# request controls. A tree hash covers paths, contents, modes, symlinks and
# submodules. Source maps are built but not committed.
#
# check-viewer-dist names the commit, which it recorded before the build ran,
# so a build that leaves the checkout at another commit is still compared
# with the commit the job reports.
check_dist() {
  local build="$1" commit="$2" built committed
  if ! git rev-parse --verify --quiet "$commit^{commit}" > /dev/null
  then
    fail "'$commit' is not a commit in this checkout."
  fi
  if [ ! -d "$build" ]
  then
    fail "Viewer build output $build not found."
  fi
  build="$(cd "$build" && pwd)"
  find "$build" -type f -name '*.map' -delete
  built="$(tree_of "$build")"
  committed="$(committed_tree "$commit")" || fail "$NOT_COMMITTED"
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

# The distributions package the bundle's files from the checkout, not from
# the commit, so the directory must hold exactly the committed files. An
# added file would ship even if it is ignored (a source map, for example),
# and so would content changed since, or by, the checkout. The files are
# packaged byte for byte, so they are hashed without git's line-ending
# conversion: the configured one is turned off, and attributes, which select
# conversions per path, must not apply to the bundle.
#
# The comparison with the viewer build runs in another job, on a checkout of
# its own, so this checkout must be at the commit that job reports.
check_packaged() {
  local checked="$1" head committed present attributes info
  head="$(git rev-parse HEAD)"
  if [ "$checked" != "$head" ]
  then
    fail "The viewer bundle check covered ${checked:-no commit}, but this checkout is at $head."
  fi
  committed="$(committed_tree)" || fail "$NOT_COMMITTED"
  if [ ! -d "$DIST" ] || [ -L "$DIST" ]
  then
    fail "$DIST is missing or not a directory in the checkout."
  fi
  attributes="$(find "$DIST" -name .gitattributes)"
  info="$(git rev-parse --git-path info/attributes)"
  if [ -e "$info" ]
  then
    attributes="$info $attributes"
  fi
  if [ -n "$attributes" ]
  then
    fail "Git attributes apply to $DIST, so its files cannot be compared byte for byte: $attributes"
  fi
  present="$(tree_of "$PWD/$DIST" -c core.autocrlf=false -c core.attributesFile=/dev/null)"
  if [ "$present" != "$committed" ]
  then
    git --no-pager diff --stat "$committed" "$present"
    fail "$DIST in the checkout is not the committed bundle; the distributions would package the files above."
  fi
  echo "$DIST in the checkout is the committed bundle ($committed)."
}

usage() {
  fail "Usage: viewer-dist.sh export <dir> | check <build> [<commit>] | packaged <commit>"
}

case "${1:-}" in
  export | packaged) [ "$#" -eq 2 ] || usage ;;
  check) [ "$#" -eq 2 ] || [ "$#" -eq 3 ] || usage ;;
  *) usage ;;
esac

# A path given to export or check is relative to the caller's directory.
case "$2" in
  /*) path="$2" ;;
  *) path="$PWD/$2" ;;
esac
cd "$(git rev-parse --show-toplevel)"

case "$1" in
  export) export_source "$path" ;;
  check) if [ "$#" -eq 3 ]; then check_dist "$path" "$3"; else check_dist "$path" HEAD; fi ;;
  packaged) check_packaged "$2" ;;
esac
