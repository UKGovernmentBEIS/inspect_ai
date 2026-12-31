"""Retry-safe steps of the Release workflow (.github/workflows/release.yml).

  resolve-release  Prints the release tag this run should finish, or nothing.
                   An explicitly requested tag (workflow_dispatch input `tag`,
                   the recovery path) wins; otherwise the release Release
                   Please created in this run; otherwise a tag on this run's
                   own commit. A requested or found tag must be a published,
                   non-pre-release GitHub Release whose manifest names it and
                   whose commit is on main. A re-run therefore finishes a
                   release tagged on its own commit and never picks another.
                   A failed GitHub lookup fails the command rather than
                   counting as "no release", so the job can be retried.
  check-latest-published
                   Run when resolve-release found nothing. Fails if the latest
                   Release Please release on main is not fully published (no
                   PyPI wheel and sdist, or no npm version) and no other
                   Release run is still active. A re-run cannot find a
                   release created on an earlier commit, so this tells the
                   maintainer to dispatch Release with that tag instead of
                   finishing green. It never resumes or picks a release
                   itself.
  dispatch-checks  Dispatches each workflow that has no run yet for the
                   branch's current head commit. Safe to repeat: workflows
                   that already ran (or are running) on that commit are
                   skipped, and every workflow is attempted even if an
                   earlier dispatch fails. Does nothing if the branch does
                   not exist (the release PR merged).
  breaking-changes-heading
                   Renames Release Please's "### ⚠ BREAKING CHANGES"
                   heading to "### Breaking Changes" in the open release PR's
                   body and in the newest section of CHANGELOG.md on its
                   branch. The merged PR body becomes the GitHub Release
                   notes. Changes nothing when the heading is already
                   renamed or absent, so it is safe to repeat.

Runs `gh` and `git` and reads PyPI and npm; stdlib only.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from typing import Any, Callable, Sequence

VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")

PYPI_URL = "https://pypi.org/pypi/inspect-ai/{version}/json"
NPM_URL = "https://registry.npmjs.org/@meridianlabs%2flog-viewer/{version}"
ACTIVE_RUN_STATUSES = {"queued", "in_progress", "waiting", "requested", "pending"}

# Release Please's changelog template hard-codes the warning sign and the
# upper case; no config option changes them.
BREAKING_HEADING_RE = re.compile(r"^### \u26a0 BREAKING CHANGES(?=\r?$)", re.MULTILINE)
BREAKING_HEADING = "### Breaking Changes"
VERSION_SECTION_RE = re.compile(r"^## ", re.MULTILINE)
CHANGELOG = "CHANGELOG.md"
CREATE_COMMIT = """
mutation($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input: $input) { commit { oid } }
}
"""

Run = Callable[[Sequence[str]], str]
Fetch = Callable[[str], "dict[str, Any] | None"]


class ReleaseError(Exception):
    """The tag is not a release this workflow may publish."""


class LookupFailed(Exception):
    """GitHub could not be asked (network, rate limit, auth, server error)."""


class IncompleteRelease(Exception):
    """The latest release is not fully published and needs a tag dispatch."""


def run(args: Sequence[str]) -> str:
    return subprocess.run(list(args), check=True, capture_output=True, text=True).stdout


def fetch_json(url: str) -> dict[str, Any] | None:
    """Return the JSON at `url`, or None when it answers 404."""
    try:
        with urllib.request.urlopen(url, timeout=60) as response:
            data = json.load(response)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise LookupFailed(f"{url} answered HTTP {e.code}") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise LookupFailed(f"Could not read {url}: {e}") from e
    if not isinstance(data, dict):
        raise LookupFailed(f"Unexpected response from {url}")
    return data


def _notice(message: str) -> None:
    print(f"::notice::{message}", file=sys.stderr)


def _api(run_: Run, *args: str) -> str | None:
    """Return `gh api` output, or None when GitHub answers 404."""
    try:
        return run_(["gh", "api", *args])
    except subprocess.CalledProcessError as e:
        stderr = (e.stderr or "").strip()
        if "(HTTP 404)" in stderr:
            return None
        raise LookupFailed(f"gh api {args[0]} failed: {stderr or e}") from e


def _tags_at(run_: Run, repo: str, sha: str) -> list[str]:
    try:
        output = run_(["git", "ls-remote", "--tags", f"https://github.com/{repo}.git"])
    except subprocess.CalledProcessError as e:
        raise LookupFailed(f"Could not list tags: {(e.stderr or e)}") from e
    commits: dict[str, str] = {}
    for line in output.splitlines():
        commit, _, ref = line.partition("\t")
        name = ref.removeprefix("refs/tags/")
        if name.endswith("^{}"):
            commits[name[:-3]] = commit  # annotated tag, peeled to its commit
        else:
            commits.setdefault(name, commit)
    return sorted(tag for tag, commit in commits.items() if commit == sha)


def check_release(run_: Run, repo: str, tag: str) -> None:
    """Raise unless `tag` is a published Release Please release on main.

    Raises:
        ReleaseError: If GitHub shows `tag` is not such a release.
        LookupFailed: If GitHub could not be queried.
    """
    if not VERSION_RE.match(tag):
        raise ReleaseError(f"'{tag}' is not a release version (X.Y.Z)")
    release = _api(run_, f"repos/{repo}/releases/tags/{tag}")
    if release is None:
        raise ReleaseError(f"No GitHub Release for tag {tag}")
    try:
        flags = json.loads(release)
        draft, prerelease = flags["draft"], flags["prerelease"]
    except (ValueError, KeyError) as e:
        raise LookupFailed(f"Unexpected release response for {tag}: {e}") from e
    if draft or prerelease:
        raise ReleaseError(f"Release {tag} is a draft or pre-release")

    manifest_text = _api(
        run_,
        f"repos/{repo}/contents/.release-please-manifest.json?ref={tag}",
        "-H",
        "Accept: application/vnd.github.raw",
    )
    if manifest_text is None:
        raise ReleaseError(f"{tag} has no .release-please-manifest.json")
    try:
        version = json.loads(manifest_text).get(".")
    except (ValueError, AttributeError) as e:
        raise ReleaseError(f"{tag} has an unreadable manifest: {e}") from e
    if version != tag:
        raise ReleaseError(
            f"The manifest at {tag} says {version!r}, so Release Please did not "
            f"release {tag}"
        )

    status = _api(run_, f"repos/{repo}/compare/main...{tag}", "--jq", ".status")
    if status is None or status.strip() not in ("identical", "behind"):
        raise ReleaseError(
            f"Tag {tag} is not on main (compare status {status and status.strip()!r})"
        )


def resolve_release(
    run_: Run,
    repo: str,
    sha: str,
    created_tag: str = "",
    requested_tag: str = "",
) -> str:
    """Return the tag whose release this run should finish, or ""."""
    if requested_tag:
        if created_tag and created_tag != requested_tag:
            print(
                f"::warning::This run created {created_tag} but finishes the "
                f"requested {requested_tag}; run the Release workflow again "
                f"for {created_tag}",
                file=sys.stderr,
            )
        check_release(run_, repo, requested_tag)
        _notice(f"Resuming requested release {requested_tag}")
        return requested_tag
    if created_tag:
        if not VERSION_RE.match(created_tag):
            raise ReleaseError(f"Release Please created '{created_tag}', not X.Y.Z")
        return created_tag
    for tag in _tags_at(run_, repo, sha):
        try:
            check_release(run_, repo, tag)
        except ReleaseError as e:
            _notice(f"Not resuming tag {tag} on {sha}: {e}")
            continue
        _notice(f"Resuming release {tag}, which is on this run's commit {sha}")
        return tag
    return ""


def _active_release_runs(run_: Run, repo: str, run_id: str) -> list[str]:
    """Return IDs of Release runs other than `run_id` that are still active.

    Filters by status on the server, one query per active status, so older
    active runs are not hidden behind newer completed ones. The current run
    is the only one excluded, so a full page (the limit is at least 2) always
    holds another active run, and a partial page is complete.
    """
    active: list[str] = []
    for status in sorted(ACTIVE_RUN_STATUSES):
        try:
            runs = json.loads(
                run_(
                    ["gh", "run", "list", "--repo", repo, "--workflow", "release.yml"]
                    + ["--status", status, "--limit", "20", "--json", "databaseId"]
                )
            )
        except (subprocess.CalledProcessError, ValueError) as e:
            raise LookupFailed(
                f"Could not list {status} Release runs: "
                f"{getattr(e, 'stderr', None) or e}"
            ) from e
        active += [str(r["databaseId"]) for r in runs if str(r["databaseId"]) != run_id]
    return active


def check_latest_published(run_: Run, fetch: Fetch, repo: str, run_id: str) -> str:
    """Raise IncompleteRelease if the latest release was never finished.

    Returns:
        The latest release's tag when it is complete, or "" when there is no
        Release Please release to check.

    Raises:
        IncompleteRelease: If PyPI or npm lacks the version and no other
            Release run is active (one may still be waiting for publish
            approval).
        LookupFailed: If GitHub, PyPI or npm could not be queried.
    """
    latest = _api(run_, f"repos/{repo}/releases/latest")
    if latest is None:
        return ""
    try:
        release = json.loads(latest)
        tag = release["tag_name"]
    except (ValueError, KeyError) as e:
        raise LookupFailed(f"Unexpected latest-release response: {e}") from e
    try:
        check_release(run_, repo, tag)
    except ReleaseError as e:
        _notice(f"Not checking latest release {tag}: {e}")
        return ""

    missing: list[str] = []
    pypi = fetch(PYPI_URL.format(version=tag))
    types = {f.get("packagetype") for f in (pypi or {}).get("urls", [])}
    if not {"bdist_wheel", "sdist"} <= types:
        missing.append("its PyPI wheel and sdist")
    if fetch(NPM_URL.format(version=tag)) is None:
        missing.append("its npm package")
    if not missing:
        return tag

    active = _active_release_runs(run_, repo, run_id)
    if active:
        _notice(
            f"Release {tag} is not fully published yet; Release runs {active} "
            f"may still be publishing it"
        )
        return tag
    raise IncompleteRelease(
        f"Release {tag} exists but is not fully published (missing "
        f"{', '.join(missing)}); re-run the Release workflow with tag={tag}"
    )


def dispatch_checks(
    run_: Run, repo: str, branch: str, workflows: Sequence[str]
) -> list[str]:
    """Dispatch workflows with no run on the branch head; return those dispatched.

    Dispatches nothing if the branch does not exist.

    Raises:
        CalledProcessError: If the branch could not be read.
        ReleaseError: If any run lookup or dispatch failed (after trying all).
    """
    try:
        output = run_(
            ["gh", "api", f"repos/{repo}/branches/{branch}"]
            + ["--jq", ".name, .commit.sha"]
        )
        # Not split(): a branch name can contain Unicode spaces.
        name, sha = output.rstrip("\n").split("\n")
    except subprocess.CalledProcessError as e:
        # A missing repository is "Not Found (HTTP 404)" and still fails.
        if "Branch not found (HTTP 404)" not in (e.stderr or ""):
            raise
        name = sha = ""
    # GitHub answers a lookup of a renamed branch with the branch's new name.
    if name != branch:
        print(f"No branch {branch}; no checks to dispatch")
        return []
    dispatched: list[str] = []
    failed: list[str] = []
    for workflow in workflows:
        try:
            runs = json.loads(
                run_(
                    [
                        "gh",
                        "run",
                        "list",
                        "--repo",
                        repo,
                        "--workflow",
                        workflow,
                        "--commit",
                        sha,
                        "--limit",
                        "1",
                        "--json",
                        "databaseId",
                    ]
                )
            )
            if runs:
                print(f"{workflow} already has run {runs[0]['databaseId']} on {sha}")
                continue
            run_(["gh", "workflow", "run", workflow, "--repo", repo, "--ref", branch])
            dispatched.append(workflow)
            print(f"Dispatched {workflow} on {branch} ({sha})")
        except subprocess.CalledProcessError as e:
            print(f"::error::Could not dispatch {workflow}: {e.stderr or e}")
            failed.append(workflow)
    if failed:
        raise ReleaseError(
            f"Dispatch failed for {failed}; re-run this job to retry them"
        )
    return dispatched


def rename_breaking_heading(text: str) -> str:
    """Return `text` with each breaking-changes heading line renamed."""
    return BREAKING_HEADING_RE.sub(BREAKING_HEADING, text)


def rename_in_newest_section(changelog: str) -> str:
    """Rename the breaking-changes heading in the first `## ` section only."""
    starts = [m.start() for m in VERSION_SECTION_RE.finditer(changelog)]
    if not starts:
        return changelog
    end = starts[1] if len(starts) > 1 else len(changelog)
    section = rename_breaking_heading(changelog[starts[0] : end])
    return changelog[: starts[0]] + section + changelog[end:]


def _run_with_input(run_: Run, args: Sequence[str], payload: dict[str, Any]) -> str:
    """Run `gh api ... --input FILE` with `payload` as the JSON request body."""
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(payload, f)
    try:
        return run_([*args, "--input", f.name])
    finally:
        os.unlink(f.name)


def breaking_changes_heading(run_: Run, repo: str, branch: str) -> list[str]:
    """Rename the heading in the open release PR's body and CHANGELOG.md.

    Edits only the newest CHANGELOG.md section, commits only when it changes
    (with the branch head it read as the expected head, so a concurrent push
    fails the commit rather than being overwritten), and updates the body
    only when it changes.

    Returns:
        What was changed: "CHANGELOG.md" and/or "body".
    """
    prs = json.loads(
        run_(
            ["gh", "pr", "list", "--repo", repo, "--head", branch, "--base", "main"]
            + ["--state", "open", "--json", "number,body,isCrossRepository"]
        )
    )
    # A fork's branch can have the same name; only this repository's is ours.
    prs = [pr for pr in prs if not pr["isCrossRepository"]]
    if not prs:
        print(f"No open release PR from {branch}")
        return []
    number, body = prs[0]["number"], prs[0]["body"]

    changed: list[str] = []
    head = run_(
        ["gh", "api", f"repos/{repo}/branches/{branch}", "--jq", ".commit.sha"]
    ).strip()
    blob = _api(
        run_,
        f"repos/{repo}/contents/{CHANGELOG}?ref={head}",
        "-H",
        "Accept: application/vnd.github.object",
        "--jq",
        ".sha",
    )
    if blob is None:
        print(f"{branch} has no {CHANGELOG}")
    else:
        encoded = run_(
            ["gh", "api", f"repos/{repo}/git/blobs/{blob.strip()}", "--jq", ".content"]
        )
        changelog = base64.b64decode(encoded).decode("utf-8")
        renamed = rename_in_newest_section(changelog)
        if renamed != changelog:
            branch_input = {"repositoryNameWithOwner": repo, "branchName": branch}
            commit = {
                "branch": branch_input,
                "expectedHeadOid": head,
                "message": {
                    "headline": "chore: use the Breaking Changes heading in "
                    + CHANGELOG
                },
                "fileChanges": {
                    "additions": [
                        {
                            "path": CHANGELOG,
                            "contents": base64.b64encode(
                                renamed.encode("utf-8")
                            ).decode("ascii"),
                        }
                    ]
                },
            }
            _run_with_input(
                run_,
                ["gh", "api", "graphql"],
                {"query": CREATE_COMMIT, "variables": {"input": commit}},
            )
            changed.append(CHANGELOG)
            print(f"Renamed the breaking-changes heading in {CHANGELOG} on {branch}")

    renamed_body = rename_breaking_heading(body)
    if renamed_body != body:
        _run_with_input(
            run_,
            ["gh", "api", "-X", "PATCH", f"repos/{repo}/pulls/{number}"],
            {"body": renamed_body},
        )
        changed.append("body")
        print(f"Renamed the breaking-changes heading in the body of #{number}")
    if not changed:
        print("The release PR has no breaking-changes heading to rename")
    return changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Release workflow steps")
    parser.add_argument("--repo", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    resolve = commands.add_parser("resolve-release")
    resolve.add_argument("--sha", required=True)
    resolve.add_argument("--created-tag", default="")
    resolve.add_argument("--requested-tag", default="")
    latest = commands.add_parser("check-latest-published")
    latest.add_argument("--run-id", required=True)
    dispatch = commands.add_parser("dispatch-checks")
    dispatch.add_argument("--branch", required=True)
    dispatch.add_argument("workflows", nargs="+")
    heading = commands.add_parser("breaking-changes-heading")
    heading.add_argument("--branch", required=True)
    args = parser.parse_args(argv)

    try:
        if args.command == "resolve-release":
            print(
                resolve_release(
                    run, args.repo, args.sha, args.created_tag, args.requested_tag
                )
            )
        elif args.command == "check-latest-published":
            tag = check_latest_published(run, fetch_json, args.repo, args.run_id)
            print(f"Nothing to finish (latest release: {tag or 'none'})")
        elif args.command == "breaking-changes-heading":
            breaking_changes_heading(run, args.repo, args.branch)
        else:
            dispatch_checks(run, args.repo, args.branch, args.workflows)
    except subprocess.CalledProcessError as e:
        print(f"::error::{' '.join(e.cmd)} failed: {e.stderr or e}", file=sys.stderr)
        return 1
    except (ReleaseError, LookupFailed, IncompleteRelease) as e:
        print(f"::error::{e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
