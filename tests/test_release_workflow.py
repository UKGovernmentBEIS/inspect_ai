"""Tests for the Release workflow and the Release Please changelog.

Covers .github/scripts/release_workflow.py with a fake `gh`/`git`, the parts
of release.yml and the publish steps that make re-runs safe, Changelog Lint
(run against real git diffs), the viewer bundle check of check-viewer-dist and
build-dist (run against real git repositories, with a stand-in for the viewer
build; the comparison it shares with dist-validation is tested in
tests/test_log_viewer_workflow.py)
and the Release Please configuration. The PyPI
skip-already-published step is tested with the other pypi-release.py tests in
tests/tools/sandbox_tools_utils/test_sandbox_tools_digests.py.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from email.message import Message
from pathlib import Path
from typing import Any, Callable, NamedTuple, Sequence

import pytest
import yaml

REPO = Path(__file__).parents[1]

spec = importlib.util.spec_from_file_location(
    "release_workflow", REPO / ".github" / "scripts" / "release_workflow.py"
)
assert spec is not None and spec.loader is not None
release_workflow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release_workflow)
ReleaseError = release_workflow.ReleaseError

GH_REPO = "UKGovernmentBEIS/inspect_ai"
RELEASE_SHA = "a" * 40
LATER_SHA = "b" * 40
BRANCH = "release-please--branches--main"


class FakeGitHub:
    """Answers the gh/git calls release_workflow.py makes."""

    def __init__(self) -> None:
        self.tags: dict[str, str] = {}  # tag -> commit
        self.annotated: set[str] = set()
        self.releases: dict[str, dict[str, bool]] = {}
        self.manifests: dict[str, str] = {}  # tag -> manifest version
        self.on_main: set[str] = set()
        self.branch_head = "c" * 40
        self.runs: dict[str, list[int]] = {}  # workflow -> run ids on branch_head
        self.fail: Callable[[Sequence[str]], bool] = lambda args: False
        self.fail_stderr = "gh: Server Error (HTTP 502)"
        self.calls: list[list[str]] = []
        self.dispatched: list[str] = []
        self.latest: str | None = None  # tag of releases/latest
        self.release_runs: list[dict[str, Any]] = []  # release.yml runs, newest first

    def add_release(self, tag: str, commit: str, **flags: bool) -> None:
        self.tags[tag] = commit
        self.releases[tag] = {"draft": False, "prerelease": False, **flags}
        self.manifests[tag] = tag
        self.on_main.add(tag)

    def __call__(self, args: Sequence[str]) -> str:
        args = list(args)
        self.calls.append(args)
        if self.fail(args):
            raise subprocess.CalledProcessError(1, args, stderr=self.fail_stderr)
        if args[:2] == ["git", "ls-remote"]:
            lines = []
            for tag, commit in self.tags.items():
                if tag in self.annotated:
                    lines.append(f"{'f' * 40}\trefs/tags/{tag}")
                    lines.append(f"{commit}\trefs/tags/{tag}^{{}}")
                else:
                    lines.append(f"{commit}\trefs/tags/{tag}")
            return "\n".join(lines) + "\n"
        if args[:2] == ["gh", "api"]:
            path = args[2]
            not_found = subprocess.CalledProcessError(
                1, args, stderr="gh: Not Found (HTTP 404)"
            )
            if "/releases/tags/" in path:
                tag = path.rsplit("/", 1)[1]
                if tag not in self.releases:
                    raise not_found
                return json.dumps(self.releases[tag])
            if ".release-please-manifest.json?ref=" in path:
                tag = path.rsplit("=", 1)[1]
                if tag not in self.manifests:
                    raise not_found
                return json.dumps({".": self.manifests[tag]})
            if "/compare/main..." in path:
                return (
                    "behind\n"
                    if path.rsplit("...", 1)[1] in self.on_main
                    else ("ahead\n")
                )
            if path.endswith("/releases/latest"):
                if self.latest is None:
                    raise not_found
                return json.dumps({"tag_name": self.latest})
            if path.endswith(f"/branches/{BRANCH}"):
                return self.branch_head + "\n"
        if args[:3] == ["gh", "run", "list"]:
            workflow = args[args.index("--workflow") + 1]
            if workflow == "release.yml":
                # Like GitHub: filter by --status on the server, then apply --limit.
                status = (
                    args[args.index("--status") + 1] if "--status" in args else None
                )
                limit = int(args[args.index("--limit") + 1])
                matching = [
                    r for r in self.release_runs if status in (None, r["status"])
                ]
                return json.dumps(matching[:limit])
            assert args[args.index("--commit") + 1] == self.branch_head
            return json.dumps(
                [{"databaseId": i} for i in self.runs.get(workflow, [])][:1]
            )
        if args[:3] == ["gh", "workflow", "run"]:
            assert args[args.index("--ref") + 1] == BRANCH
            self.runs.setdefault(args[3], []).append(len(self.calls))
            self.dispatched.append(args[3])
            return ""
        raise AssertionError(f"unexpected call {args}")

    def dispatches(self) -> list[str]:
        """Successful dispatches since the last clear()."""
        return self.dispatched


def _resolve(gh: FakeGitHub, sha: str = RELEASE_SHA, **kwargs: str) -> str:
    return release_workflow.resolve_release(gh, GH_REPO, sha, **kwargs)


# ---------------------------------------------------------------------------
# resolve-release: the release a run (or a re-run) must finish
# ---------------------------------------------------------------------------


def test_release_created_in_this_run_is_used_without_lookups() -> None:
    gh = FakeGitHub()
    assert _resolve(gh, created_tag="0.3.278") == "0.3.278"
    assert gh.calls == []


def test_rerun_after_downstream_failure_resumes_the_same_release() -> None:
    # Run 1 created 0.3.278 on RELEASE_SHA, then build/publish failed. On
    # re-run, Release Please no longer reports the (already labelled) release.
    gh = FakeGitHub()
    gh.add_release("0.3.277", "e" * 40)
    gh.add_release("0.3.278", RELEASE_SHA)
    assert _resolve(gh, created_tag="0.3.278") == "0.3.278"
    assert _resolve(gh) == "0.3.278"


def test_rerun_never_picks_a_newer_release() -> None:
    gh = FakeGitHub()
    gh.add_release("0.3.278", RELEASE_SHA)
    gh.add_release("0.3.279", LATER_SHA)
    assert _resolve(gh, sha=RELEASE_SHA) == "0.3.278"
    assert _resolve(gh, sha="d" * 40) == ""


def test_rerun_resolves_annotated_tags_to_their_commit() -> None:
    gh = FakeGitHub()
    gh.add_release("0.3.278", RELEASE_SHA)
    gh.annotated.add("0.3.278")
    assert _resolve(gh) == "0.3.278"


def test_normal_push_without_a_release_resolves_nothing() -> None:
    gh = FakeGitHub()
    gh.add_release("0.3.277", "e" * 40)
    assert _resolve(gh, sha=LATER_SHA) == ""


@pytest.mark.parametrize(
    "setup",
    [
        pytest.param(lambda gh: gh.releases.pop("0.3.278"), id="tag-without-release"),
        pytest.param(
            lambda gh: gh.releases["0.3.278"].update(prerelease=True),
            id="pre-release",
        ),
        pytest.param(
            lambda gh: gh.manifests.update({"0.3.278": "0.3.277"}),
            id="not-a-release-please-commit",
        ),
        pytest.param(lambda gh: gh.manifests.pop("0.3.278"), id="no-manifest"),
        pytest.param(lambda gh: gh.on_main.discard("0.3.278"), id="off-main"),
    ],
)
def test_tag_on_commit_is_not_resumed_unless_it_is_a_release_please_release(
    setup: Callable[[FakeGitHub], Any],
) -> None:
    gh = FakeGitHub()
    gh.add_release("0.3.278", RELEASE_SHA)
    setup(gh)
    assert _resolve(gh) == ""


def test_requested_tag_resumes_from_a_later_commit() -> None:
    gh = FakeGitHub()
    gh.add_release("0.3.278", RELEASE_SHA)
    gh.add_release("0.3.279", LATER_SHA)
    assert _resolve(gh, sha="d" * 40, requested_tag="0.3.278") == "0.3.278"


@pytest.mark.parametrize(
    "tag,setup,error",
    [
        ("v0.3.278", lambda gh: None, "not a release version"),
        ("0.3.278", lambda gh: gh.releases.pop("0.3.278"), "No GitHub Release"),
        (
            "0.3.278",
            lambda gh: gh.releases["0.3.278"].update(draft=True),
            "draft or pre-release",
        ),
        (
            "0.3.278",
            lambda gh: gh.manifests.update({"0.3.278": "0.3.277"}),
            "did not release",
        ),
        ("0.3.278", lambda gh: gh.on_main.discard("0.3.278"), "not on main"),
    ],
)
def test_requested_tag_must_be_a_release_please_release(
    tag: str, setup: Callable[[FakeGitHub], Any], error: str
) -> None:
    gh = FakeGitHub()
    gh.add_release("0.3.278", RELEASE_SHA)
    setup(gh)
    with pytest.raises(ReleaseError, match=error):
        _resolve(gh, sha="d" * 40, requested_tag=tag)


READS = {
    "release": "/releases/tags/",
    "manifest": ".release-please-manifest.json",
    "main-ancestry": "/compare/main...",
}


@pytest.mark.parametrize("read", READS)
@pytest.mark.parametrize(
    "stderr",
    [
        "gh: Server Error (HTTP 502)",
        "gh: API rate limit exceeded for installation ID 1. (HTTP 403)",
        "gh: Bad credentials (HTTP 401)",
        "error connecting to api.github.com",
    ],
    ids=["5xx", "rate-limit", "auth", "network"],
)
def test_failed_lookup_fails_automatic_resolution(read: str, stderr: str) -> None:
    """A lookup error is not evidence that the release is absent."""
    gh = FakeGitHub()
    gh.add_release("0.3.278", RELEASE_SHA)
    gh.fail = lambda args: args[:2] == ["gh", "api"] and READS[read] in args[2]
    gh.fail_stderr = stderr
    with pytest.raises(release_workflow.LookupFailed, match=re.escape(stderr)):
        _resolve(gh)


def test_failed_tag_listing_fails_automatic_resolution() -> None:
    gh = FakeGitHub()
    gh.add_release("0.3.278", RELEASE_SHA)
    gh.fail = lambda args: args[:2] == ["git", "ls-remote"]
    with pytest.raises(release_workflow.LookupFailed):
        _resolve(gh)


def test_cli_fails_on_lookup_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeGitHub()
    gh.add_release("0.3.278", RELEASE_SHA)
    gh.fail = lambda args: args[:2] == ["gh", "api"]
    monkeypatch.setattr(release_workflow, "run", gh)
    assert (
        release_workflow.main(
            ["--repo", GH_REPO, "resolve-release", "--sha", RELEASE_SHA]
        )
        == 1
    )


def test_requested_tag_wins_over_a_release_created_in_the_same_run(
    capsys: pytest.CaptureFixture[str],
) -> None:
    gh = FakeGitHub()
    gh.add_release("0.3.278", RELEASE_SHA)
    gh.add_release("0.3.279", LATER_SHA)
    assert (
        _resolve(gh, sha=LATER_SHA, created_tag="0.3.279", requested_tag="0.3.278")
        == "0.3.278"
    )
    assert ["gh", "api", f"repos/{GH_REPO}/releases/tags/0.3.278"] in gh.calls
    assert "created 0.3.279 but finishes the requested 0.3.278" in (
        capsys.readouterr().err
    )


def test_invalid_requested_tag_never_falls_back_to_a_created_release() -> None:
    gh = FakeGitHub()
    gh.add_release("0.3.279", LATER_SHA)
    with pytest.raises(ReleaseError, match="No GitHub Release for tag 0.3.278"):
        _resolve(gh, sha=LATER_SHA, created_tag="0.3.279", requested_tag="0.3.278")


# ---------------------------------------------------------------------------
# check-latest-published: fail closed when a re-run cannot find its release
# ---------------------------------------------------------------------------

PYPI_FILES = {
    "urls": [{"packagetype": "bdist_wheel"}, {"packagetype": "sdist"}],
}
THIS_RUN = "1000"


class FakeRegistries:
    """PyPI and npm JSON for check_latest_published; None means 404."""

    def __init__(self) -> None:
        self.pypi: dict[str, Any] | None = PYPI_FILES
        self.npm: dict[str, Any] | None = {"version": "0.3.278"}
        self.fail: str | None = None  # "pypi" or "npm"

    def __call__(self, url: str) -> dict[str, Any] | None:
        registry = "pypi" if url.startswith("https://pypi.org/") else "npm"
        assert url.endswith(("/0.3.278/json", "/0.3.278"))
        if self.fail == registry:
            raise release_workflow.LookupFailed(f"{url} answered HTTP 503")
        return self.pypi if registry == "pypi" else self.npm


def _published_release() -> tuple[FakeGitHub, FakeRegistries]:
    """0.3.278, tagged on RELEASE_SHA and fully published."""
    gh = FakeGitHub()
    gh.add_release("0.3.278", RELEASE_SHA)
    gh.latest = "0.3.278"
    gh.release_runs = [{"databaseId": int(THIS_RUN), "status": "in_progress"}]
    return gh, FakeRegistries()


def _check(gh: FakeGitHub, registries: FakeRegistries) -> str:
    return release_workflow.check_latest_published(gh, registries, GH_REPO, THIS_RUN)


def test_all_jobs_retry_of_a_release_created_on_an_earlier_commit_fails() -> None:
    """The pass-3 sequence: created on an earlier merge SHA, retried on a later one."""
    gh, registries = _published_release()
    # Attempt 1 ran on LATER_SHA and created 0.3.278 on the release PR's merge
    # commit (RELEASE_SHA); its build failed, so nothing was published.
    assert _resolve(gh, sha=LATER_SHA, created_tag="0.3.278") == "0.3.278"
    registries.pypi = None
    registries.npm = None

    # Attempt 2 (Re-run all jobs): Release Please reports nothing.
    assert _resolve(gh, sha=LATER_SHA) == ""
    with pytest.raises(release_workflow.IncompleteRelease) as error:
        _check(gh, registries)
    assert str(error.value) == (
        "Release 0.3.278 exists but is not fully published (missing its PyPI "
        "wheel and sdist, its npm package); "
        "re-run the Release workflow with tag=0.3.278"
    )

    # The named recovery path resolves exactly that release.
    assert _resolve(gh, sha=LATER_SHA, requested_tag="0.3.278") == "0.3.278"


@pytest.mark.parametrize(
    "break_it,missing",
    [
        (lambda gh, r: setattr(r, "pypi", None), "its PyPI wheel and sdist"),
        (
            lambda gh, r: setattr(
                r, "pypi", {"urls": [{"packagetype": "bdist_wheel"}]}
            ),
            "its PyPI wheel and sdist",
        ),
        (lambda gh, r: setattr(r, "npm", None), "its npm package"),
    ],
    ids=["pypi-missing", "sdist-missing", "npm-missing"],
)
def test_each_missing_part_makes_the_latest_release_incomplete(
    break_it: Callable[[FakeGitHub, FakeRegistries], Any], missing: str
) -> None:
    gh, registries = _published_release()
    break_it(gh, registries)
    with pytest.raises(
        release_workflow.IncompleteRelease, match=f"missing {missing}\\)"
    ):
        _check(gh, registries)


def test_complete_latest_release_is_a_no_op() -> None:
    gh, registries = _published_release()
    assert _resolve(gh, sha=LATER_SHA) == ""
    assert _check(gh, registries) == "0.3.278"


def test_no_release_or_a_non_release_please_release_is_not_checked() -> None:
    gh, registries = _published_release()
    gh.latest = None
    assert _check(gh, registries) == ""
    gh, registries = _published_release()
    gh.manifests["0.3.278"] = "0.3.277"  # e.g. a break-glass release
    registries.pypi = None
    assert _check(gh, registries) == ""


def test_incomplete_release_is_not_reported_while_another_release_run_is_active() -> (
    None
):
    """The creating run may still be waiting for publish approval."""
    gh, registries = _published_release()
    registries.pypi = None
    gh.release_runs.append({"databaseId": 999, "status": "waiting"})
    assert _check(gh, registries) == "0.3.278"
    # Completed runs and this run itself do not count.
    gh.release_runs[-1]["status"] = "completed"
    with pytest.raises(release_workflow.IncompleteRelease):
        _check(gh, registries)


def test_waiting_run_older_than_50_completed_runs_still_suppresses_the_failure() -> (
    None
):
    """V-A: run 950 waits for approval behind 49 completed runs and this run."""
    gh, registries = _published_release()
    registries.npm = None
    gh.release_runs = (
        [{"databaseId": int(THIS_RUN), "status": "in_progress"}]
        + [{"databaseId": i, "status": "completed"} for i in range(999, 950, -1)]
        + [{"databaseId": 950, "status": "waiting"}]
    )
    assert len(gh.release_runs) == 51
    assert _check(gh, registries) == "0.3.278"
    # Without the waiting run, the same history fails.
    gh.release_runs[-1]["status"] = "completed"
    with pytest.raises(release_workflow.IncompleteRelease):
        _check(gh, registries)


@pytest.mark.parametrize("status", sorted(release_workflow.ACTIVE_RUN_STATUSES))
def test_every_active_status_suppresses_the_failure(status: str) -> None:
    gh, registries = _published_release()
    registries.pypi = None
    gh.release_runs.append({"databaseId": 999, "status": status})
    assert _check(gh, registries) == "0.3.278"


def test_active_runs_are_queried_by_status_on_the_server() -> None:
    gh, registries = _published_release()
    registries.pypi = None
    with pytest.raises(release_workflow.IncompleteRelease):
        _check(gh, registries)
    queries = [c for c in gh.calls if c[:3] == ["gh", "run", "list"]]
    assert sorted(q[q.index("--status") + 1] for q in queries) == sorted(
        release_workflow.ACTIVE_RUN_STATUSES
    )
    assert all(int(q[q.index("--limit") + 1]) >= 2 for q in queries)


@pytest.mark.parametrize(
    "fail",
    [
        "latest-release",
        "release-manifest",
        "pypi",
        "npm",
        "release-runs",
    ],
)
def test_lookup_failure_while_checking_completeness_fails(fail: str) -> None:
    gh, registries = _published_release()
    registries.pypi = None  # incomplete, so the run list is read too
    paths = {
        "latest-release": "/releases/latest",
        "release-manifest": ".release-please-manifest.json",
    }
    if fail in paths:
        gh.fail = lambda args: args[:2] == ["gh", "api"] and paths[fail] in args[2]
    elif fail == "release-runs":
        gh.fail = lambda args: args[:3] == ["gh", "run", "list"]
    else:
        registries.fail = fail
    with pytest.raises(release_workflow.LookupFailed):
        _check(gh, registries)


def test_fetch_json_separates_404_from_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def urlopen(url: str, timeout: int) -> Any:
        code = int(url.rsplit("/", 1)[1])
        raise release_workflow.urllib.error.HTTPError(url, code, "x", Message(), None)

    monkeypatch.setattr(release_workflow.urllib.request, "urlopen", urlopen)
    assert release_workflow.fetch_json("https://pypi.org/x/404") is None
    for code in (403, 429, 500, 503):
        with pytest.raises(release_workflow.LookupFailed, match=f"HTTP {code}"):
            release_workflow.fetch_json(f"https://pypi.org/x/{code}")


def test_cli_fails_with_the_recovery_instruction(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh, registries = _published_release()
    registries.npm = None
    monkeypatch.setattr(release_workflow, "run", gh)
    monkeypatch.setattr(release_workflow, "fetch_json", registries)
    assert (
        release_workflow.main(
            ["--repo", GH_REPO, "check-latest-published", "--run-id", THIS_RUN]
        )
        == 1
    )
    assert "re-run the Release workflow with tag=0.3.278" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# dispatch-checks: retrying the release PR's checks
# ---------------------------------------------------------------------------

WORKFLOWS = ["build.yml", "changelog-lint.yml", "release-pr-checks.yml"]


def _dispatch(gh: FakeGitHub) -> list[str]:
    return release_workflow.dispatch_checks(gh, GH_REPO, BRANCH, WORKFLOWS)


def test_rerun_after_failure_before_dispatching_dispatches_all() -> None:
    # Run 1 updated the release PR, then failed before dispatching. On re-run
    # nothing changes on the branch, but its head has no check runs.
    gh = FakeGitHub()
    assert _dispatch(gh) == WORKFLOWS
    assert gh.dispatches() == WORKFLOWS


def test_rerun_after_only_the_first_dispatches_succeeded_dispatches_the_last() -> None:
    gh = FakeGitHub()
    gh.fail = lambda args: (
        args[:4]
        == [
            "gh",
            "workflow",
            "run",
            "release-pr-checks.yml",
        ]
    )
    with pytest.raises(ReleaseError, match="release-pr-checks.yml"):
        _dispatch(gh)
    assert gh.dispatches() == ["build.yml", "changelog-lint.yml"]

    gh.fail = lambda args: False
    gh.dispatched.clear()
    assert _dispatch(gh) == ["release-pr-checks.yml"]
    assert gh.dispatches() == ["release-pr-checks.yml"]


def test_a_failed_dispatch_does_not_stop_the_next_one() -> None:
    gh = FakeGitHub()
    gh.fail = lambda args: args[:4] == ["gh", "workflow", "run", "build.yml"]
    with pytest.raises(ReleaseError, match=r"\['build.yml'\]"):
        _dispatch(gh)
    assert "release-pr-checks.yml" in gh.runs


def test_checks_that_already_ran_on_the_head_are_not_dispatched_again() -> None:
    gh = FakeGitHub()
    gh.runs = {
        "build.yml": [1],
        "changelog-lint.yml": [2],
        "release-pr-checks.yml": [3],
    }
    assert _dispatch(gh) == []
    assert gh.dispatches() == []


def test_a_new_head_gets_new_checks() -> None:
    gh = FakeGitHub()
    _dispatch(gh)
    gh.branch_head = "9" * 40
    gh.runs = {}
    assert _dispatch(gh) == WORKFLOWS


@pytest.mark.parametrize(
    "stderr,status",
    [
        # e.g. the release PR has merged and its branch is deleted.
        ("gh: Branch not found (HTTP 404)", 0),
        # e.g. the repository does not exist.
        ("gh: Not Found (HTTP 404)", 1),
        ("gh: Server Error (HTTP 502)", 1),
    ],
)
def test_only_a_missing_release_branch_is_nothing_to_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stderr: str,
    status: int,
) -> None:
    gh = FakeGitHub()
    gh.fail = lambda args: args[2].endswith(f"/branches/{BRANCH}")
    gh.fail_stderr = stderr
    monkeypatch.setattr(release_workflow, "run", gh)
    assert (
        release_workflow.main(
            ["--repo", GH_REPO, "dispatch-checks", "--branch", BRANCH, *WORKFLOWS]
        )
        == status
    )
    assert len(gh.calls) == 1
    captured = capsys.readouterr()
    if status == 0:
        assert f"No branch {BRANCH}" in captured.out
    else:
        assert stderr in captured.err


def test_cli_reports_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeGitHub()
    monkeypatch.setattr(release_workflow, "run", gh)
    assert (
        release_workflow.main(
            ["--repo", GH_REPO, "resolve-release", "--sha", RELEASE_SHA]
            + ["--requested-tag", "0.3.278"]
        )
        == 1
    )


# ---------------------------------------------------------------------------
# breaking-changes-heading: Release Please's heading, renamed on each update
# ---------------------------------------------------------------------------

GENERATED = "### \u26a0 BREAKING CHANGES"
RENAMED = "### Breaking Changes"
PR_NUMBER = 5900


def _section(version: str, heading: str, previous: str = "0.3.280") -> str:
    return (
        f"## [{version}](https://github.com/{GH_REPO}/compare/{previous}...{version})"
        " (2026-10-15)\n\n\n"
        f"{heading}\n\n"
        "* require Python 3.11 \u2014 see the \u26a0 note ([#5862](x))\n\n"
        "### Features\n\n"
        "* add swarm types ([#5860](x)) ([a11afc9](y))\n"
    )


def _changelog(new_heading: str, old_heading: str = GENERATED) -> str:
    return (
        "# Changelog\n\n"
        + _section("0.3.282", new_heading, "0.3.281")
        + "\n"
        + _section("0.3.281", old_heading)
        + "\n## 0.3.150 (2025-11-02)\n\n- Older hand-written notes.\n"
    )


def _body(heading: str) -> str:
    return (
        "Merging this PR tags the release.\n---\n\n\n"
        + _section("0.3.282", heading, "0.3.281")
        + "\n---\nThis PR was generated with [Release Please](https://github.com/"
        "googleapis/release-please). See [documentation](https://github.com/"
        "googleapis/release-please#release-please)."
    )


class ReleasePRGitHub(FakeGitHub):
    """Adds the release PR, its CHANGELOG.md blob and the writes to FakeGitHub."""

    def __init__(self, changelog: str | None, body: str) -> None:
        super().__init__()
        self.changelog = None if changelog is None else changelog.encode("utf-8")
        self.body = body
        self.open_prs = [(PR_NUMBER, False)]  # (number, from a fork)
        self.commits: list[dict[str, Any]] = []
        self.patches: list[dict[str, Any]] = []

    def _blob_sha(self) -> str:
        assert self.changelog is not None
        return hashlib.sha1(
            b"blob %d\0" % len(self.changelog) + self.changelog
        ).hexdigest()

    def __call__(self, args: Sequence[str]) -> str:
        args = list(args)
        if args[:3] == ["gh", "pr", "list"]:
            self.calls.append(args)
            assert args[args.index("--head") + 1] == BRANCH
            assert args[args.index("--state") + 1] == "open"
            return json.dumps(
                [
                    {"number": n, "body": self.body, "isCrossRepository": fork}
                    for n, fork in self.open_prs
                ]
            )
        if args[:2] == ["gh", "api"] and "--input" in args:
            self.calls.append(args)
            if self.fail(args):
                raise subprocess.CalledProcessError(1, args, stderr=self.fail_stderr)
            payload = json.loads(Path(args[args.index("--input") + 1]).read_text())
            if args[2] == "graphql":
                commit = payload["variables"]["input"]
                assert commit["expectedHeadOid"] == self.branch_head
                (change,) = commit["fileChanges"]["additions"]
                assert change["path"] == "CHANGELOG.md"
                self.changelog = base64.b64decode(change["contents"])
                self.commits.append(commit)
                self.branch_head = f"{len(self.commits):040x}"
                return json.dumps(
                    {"data": {"createCommitOnBranch": {"commit": {"oid": "x"}}}}
                )
            assert args[2:5] == ["-X", "PATCH", f"repos/{GH_REPO}/pulls/{PR_NUMBER}"]
            self.body = payload["body"]
            self.patches.append(payload)
            return "{}"
        if args[:2] == ["gh", "api"] and "/contents/CHANGELOG.md?ref=" in args[2]:
            self.calls.append(args)
            assert args[2].endswith(f"?ref={self.branch_head}")
            if self.changelog is None:
                raise subprocess.CalledProcessError(
                    1, args, stderr="gh: Not Found (HTTP 404)"
                )
            return self._blob_sha() + "\n"
        if args[:2] == ["gh", "api"] and "/git/blobs/" in args[2]:
            self.calls.append(args)
            assert self.changelog is not None
            assert args[2].endswith(self._blob_sha())
            # GitHub wraps the base64 content at 60 characters.
            encoded = base64.b64encode(self.changelog).decode("ascii")
            return "\n".join(encoded[i : i + 60] for i in range(0, len(encoded), 60))
        return super().__call__(args)

    def writes(self) -> int:
        return len(self.commits) + len(self.patches)


def _rename(gh: ReleasePRGitHub) -> list[str]:
    return release_workflow.breaking_changes_heading(gh, GH_REPO, BRANCH)


def test_heading_is_renamed_in_the_body_and_the_newest_changelog_section() -> None:
    gh = ReleasePRGitHub(_changelog(GENERATED), _body(GENERATED))
    assert _rename(gh) == ["CHANGELOG.md", "body"]
    # Everything else is byte-identical, including the older section's
    # heading (hand-fixed releases keep whatever they shipped with).
    assert gh.changelog == _changelog(RENAMED).encode("utf-8")
    assert gh.body == _body(RENAMED)
    (commit,) = gh.commits
    assert commit["branch"] == {
        "repositoryNameWithOwner": GH_REPO,
        "branchName": BRANCH,
    }
    assert re.match(r"chore: ", commit["message"]["headline"])


def test_renaming_again_changes_nothing() -> None:
    gh = ReleasePRGitHub(_changelog(GENERATED), _body(GENERATED))
    _rename(gh)
    head = gh.branch_head
    assert _rename(gh) == []
    assert gh.writes() == 2
    assert gh.branch_head == head


def test_release_without_breaking_changes_is_left_alone() -> None:
    changelog = _changelog("### Bug Fixes", old_heading="### Bug Fixes")
    gh = ReleasePRGitHub(changelog, _body("### Bug Fixes"))
    assert _rename(gh) == []
    assert gh.writes() == 0
    assert gh.changelog == changelog.encode("utf-8")


@pytest.mark.parametrize(
    "line",
    [
        f"{GENERATED} (extra)",
        f"#{GENERATED}",
        f" {GENERATED}",
        "### \u26a0\ufe0f BREAKING CHANGES",
        "### BREAKING CHANGES",
        f"* mentions {GENERATED} inline",
    ],
)
def test_only_the_exact_heading_line_is_renamed(line: str) -> None:
    gh = ReleasePRGitHub(_changelog(line), _body(line))
    assert _rename(gh) == []
    assert gh.writes() == 0


def test_crlf_body_keeps_its_line_endings() -> None:
    body = _body(GENERATED).replace("\n", "\r\n")
    gh = ReleasePRGitHub(_changelog(RENAMED), body)
    assert _rename(gh) == ["body"]
    assert gh.body == _body(RENAMED).replace("\n", "\r\n")
    assert gh.commits == []


def test_already_renamed_changelog_with_generated_body_updates_the_body_only() -> None:
    # A previous run committed the CHANGELOG.md rename but failed on the body.
    gh = ReleasePRGitHub(_changelog(RENAMED), _body(GENERATED))
    assert _rename(gh) == ["body"]
    assert gh.commits == []


def test_no_open_release_pr_changes_nothing() -> None:
    gh = ReleasePRGitHub(_changelog(GENERATED), _body(GENERATED))
    gh.open_prs = []
    assert _rename(gh) == []
    assert [c[:3] for c in gh.calls] == [["gh", "pr", "list"]]


def test_fork_pr_with_the_release_branch_name_is_ignored() -> None:
    gh = ReleasePRGitHub(_changelog(GENERATED), _body(GENERATED))
    gh.open_prs = [(PR_NUMBER - 1, True)]
    assert _rename(gh) == []
    assert gh.writes() == 0


def test_branch_without_a_changelog_still_gets_its_body_renamed() -> None:
    gh = ReleasePRGitHub(None, _body(GENERATED))
    assert _rename(gh) == ["body"]
    assert gh.commits == []


def test_failed_commit_fails_the_command(monkeypatch: pytest.MonkeyPatch) -> None:
    # e.g. Release Please pushed again after the branch head was read.
    gh = ReleasePRGitHub(_changelog(GENERATED), _body(GENERATED))
    gh.fail = lambda args: args[:3] == ["gh", "api", "graphql"]
    gh.fail_stderr = "gh: Expected branch to point to x"
    monkeypatch.setattr(release_workflow, "run", gh)
    assert (
        release_workflow.main(
            ["--repo", GH_REPO, "breaking-changes-heading", "--branch", BRANCH]
        )
        == 1
    )
    assert gh.writes() == 0


# ---------------------------------------------------------------------------
# Workflow wiring
# ---------------------------------------------------------------------------


def _load(path: str) -> dict[Any, Any]:
    loaded = yaml.safe_load((REPO / path).read_text())
    assert isinstance(loaded, dict)
    return loaded


def test_release_jobs_follow_the_resolved_tag() -> None:
    workflow = _load(".github/workflows/release.yml")
    jobs = workflow["jobs"]
    assert jobs["release-please"]["outputs"] == {
        "tag": "${{ steps.resolve.outputs.tag }}"
    }
    assert jobs["build"]["if"] == "needs.release-please.outputs.tag != ''"
    for name in ("publish-pypi", "publish-npm"):
        assert "build" in jobs[name]["needs"]
    assert "release_created" not in json.dumps(
        {k: v for k, v in jobs.items() if k != "release-please"}
    )
    # workflow_dispatch can name a release to finish
    assert "tag" in workflow[True]["workflow_dispatch"]["inputs"]


def test_docs_deploy_the_latest_release_after_pypi() -> None:
    """The docs job renders the resolved tag once PyPI has the release.

    The run's ref is main, so the shared workflow is passed the tag. An older
    release finished by a recovery run does not deploy, so the site never
    rolls back.
    """
    jobs = _load(".github/workflows/release.yml")["jobs"]
    latest = jobs["docs-latest"]
    assert latest["needs"] == ["release-please", "publish-pypi"]
    assert latest["permissions"] == {"contents": "read"}
    check = latest["steps"][0]
    assert check["env"]["TAG"] == "${{ needs.release-please.outputs.tag }}"
    assert "releases/latest" in check["run"]
    assert '[ "$LATEST" = "$TAG" ]' in check["run"]
    docs = jobs["docs"]
    assert docs["needs"] == ["release-please", "docs-latest"]
    assert docs["if"] == "needs.docs-latest.outputs.latest == 'true'"
    assert docs["permissions"] == {
        "contents": "read",
        "pages": "write",
        "id-token": "write",
    }
    workflow, ref = docs["uses"].split("@")
    assert workflow == "meridianlabs-ai/actions/.github/workflows/publish-docs.yml"
    assert re.fullmatch(r"[0-9a-f]{40}", ref), "pin a 40-character SHA"
    assert docs["with"]["tag"] == "${{ needs.release-please.outputs.tag }}"
    assert docs["with"]["extras"] == "doc"


def test_release_runs_only_in_the_upstream_repository() -> None:
    # Every later job needs release-please's tag, so guarding it skips them all.
    jobs = _load(".github/workflows/release.yml")["jobs"]
    assert jobs["release-please"]["if"] == (
        "github.repository == 'UKGovernmentBEIS/inspect_ai' "
        "&& github.ref == 'refs/heads/main'"
    )
    for name, job in jobs.items():
        if name != "release-please":
            assert "release-please" in job["needs"], name
            assert not re.search("always|cancelled|failure", job.get("if", "")), name


def test_completeness_check_runs_last_when_nothing_was_resolved() -> None:
    steps = _load(".github/workflows/release.yml")["jobs"]["release-please"]["steps"]
    last = steps[-1]
    assert last["name"] == "Check the latest release is fully published"
    assert last["if"] == "steps.resolve.outputs.tag == ''"
    assert 'check-latest-published --run-id "$GITHUB_RUN_ID"' in last["run"]


def test_tag_dispatch_is_recovery_only() -> None:
    """With a `tag` input, no release is created and the release PR is untouched."""
    job = _load(".github/workflows/release.yml")["jobs"]["release-please"]
    steps = {s.get("id") or s.get("name"): s for s in job["steps"]}
    assert steps["release"]["if"] == "${{ !inputs.tag }}"
    assert steps["pr"]["if"] == "${{ !inputs.tag }}"
    # The release PR step runs only when the (skipped) lookup found an open PR.
    assert steps["Run checks on the release PR"]["if"] == (
        "steps.pr.outputs.open == 'true'"
    )
    resolve = steps["resolve"]
    assert resolve["env"]["REQUESTED_TAG"] == "${{ inputs.tag }}"
    assert "--requested-tag" in resolve["run"]


def test_release_pr_check_dispatch_does_not_depend_on_this_run_changing_the_branch() -> (
    None
):
    steps = _load(".github/workflows/release.yml")["jobs"]["release-please"]["steps"]
    dispatch = next(s for s in steps if s.get("name") == "Run checks on the release PR")
    assert dispatch["if"] == "steps.pr.outputs.open == 'true'"
    assert "dispatch-checks" in dispatch["run"]


PYPI_PUBLISH = "pypa/gh-action-pypi-publish@"


def test_publish_steps_skip_what_the_registries_already_have() -> None:
    action = _load(".github/actions/publish-dist/action.yml")
    names = [s.get("name") for s in action["runs"]["steps"]]
    assert names.index("Verify distributions") < names.index(
        "Skip files already on PyPI"
    )
    assert action["outputs"]["count"]["value"] == "${{ steps.pending.outputs.count }}"

    for workflow, job in [("release.yml", "publish-pypi"), ("publish.yml", "publish")]:
        steps = _load(f".github/workflows/{workflow}")["jobs"][job]["steps"]
        dist = next(i for i, s in enumerate(steps) if s.get("id") == "dist")
        assert steps[dist]["uses"].endswith(".github/actions/publish-dist")
        upload = next(
            i for i, s in enumerate(steps) if s.get("uses", "").startswith(PYPI_PUBLISH)
        )
        assert dist < upload
        assert steps[upload]["if"] == "steps.dist.outputs.count != '0'"


DIGEST_STEP = "Record distribution digests"
DIGEST_CHECK_STEP = "Check the files are the build job's"
PUBLISH_JOBS = [("release.yml", "publish-pypi"), ("publish.yml", "publish")]
DIST_FILES = {
    "inspect_ai-1.2.3.tar.gz": "sdist\n",
    "inspect_ai-1.2.3-py3-none-any.whl": "wheel\n",
}


def test_publish_jobs_check_the_files_against_the_build_jobs_digests() -> None:
    """The dist artifact is found by name, so the build job's digests bind it."""
    steps = _load(".github/actions/publish-dist/action.yml")["runs"]["steps"]
    # Right after the download, before any other step reads the files.
    assert steps[0]["uses"].startswith("actions/download-artifact@")
    check = steps[1]
    assert check["name"] == DIGEST_CHECK_STEP
    assert "if" not in check
    assert check["env"] == {"DIGESTS": "${{ inputs.digests }}"}

    records = []
    for workflow, job in PUBLISH_JOBS:
        jobs = _load(f".github/workflows/{workflow}")["jobs"]
        build = jobs["build"]
        assert build["outputs"]["digests"] == "${{ steps.digests.outputs.digests }}"
        steps = build["steps"]
        record = steps[_step_index(steps, DIGEST_STEP)]
        assert record["id"] == "digests" and "if" not in record
        assert (
            _step_index(steps, "./.github/actions/build-dist")
            < steps.index(record)
            < _step_index(steps, "actions/upload-artifact@")
        )
        records.append(record)
        dist = next(s for s in jobs[job]["steps"] if s.get("id") == "dist")
        assert dist["with"]["digests"] == "${{ needs.build.outputs.digests }}"
    # A step of each workflow, not of build-dist, so release.yml records the
    # digests for a tag older than the check too; both record them alike.
    assert records[0] == records[1]


needs_digest_tools = pytest.mark.skipif(
    os.name == "nt" or any(shutil.which(t) is None for t in ("bash", "sha256sum")),
    reason="needs bash and sha256sum on POSIX",
)


def _record_digests(tmp_path: Path) -> str:
    """Run the build job's digest step on DIST_FILES; return its output."""
    build = tmp_path / "build"
    _write_files(build / "dist", DIST_FILES)
    steps = _load(".github/workflows/release.yml")["jobs"]["build"]["steps"]
    result, outputs = _run_workflow_step(
        steps[_step_index(steps, DIGEST_STEP)], build, {}
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return outputs["digests"]


def _check_digests(dist: Path, digests: str) -> subprocess.CompletedProcess[str]:
    """Run publish-dist's digest check in the parent of `dist`."""
    steps = _load(".github/actions/publish-dist/action.yml")["runs"]["steps"]
    check = steps[_step_index(steps, DIGEST_CHECK_STEP)]
    assert check["shell"] == "bash"
    return subprocess.run(
        # The runner's command for `shell: bash`.
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", check["run"]],
        cwd=dist.parent,
        env={**os.environ, "DIGESTS": digests},
        capture_output=True,
        text=True,
    )


@needs_digest_tools
@pytest.mark.parametrize("change", [None, "replaced", "extra", "missing"])
def test_publish_refuses_files_the_build_job_did_not_record(
    tmp_path: Path, change: str | None
) -> None:
    digests = _record_digests(tmp_path)
    assert digests.splitlines() == [
        f"{hashlib.sha256(content.encode()).hexdigest()}  ./{name}"
        for name, content in sorted(DIST_FILES.items())
    ]

    dist = tmp_path / "publish" / "dist"
    _write_files(dist, DIST_FILES)
    wheel = dist / "inspect_ai-1.2.3-py3-none-any.whl"
    if change == "replaced":
        wheel.write_text("another wheel\n")
    elif change == "extra":
        (dist / "inspect_ai-1.2.4-py3-none-any.whl").write_text("wheel\n")
    elif change == "missing":
        wheel.unlink()
    result = _check_digests(dist, digests)
    if change is None:
        assert result.returncode == 0, result.stdout + result.stderr
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        assert (
            "::error::The downloaded distributions are not the files the build "
            "job recorded" in result.stdout
        )


@needs_digest_tools
def test_build_records_no_digests_when_listing_fails(tmp_path: Path) -> None:
    """A listing that fails part way fails the step rather than record a part."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    find = bin_dir / "find"
    find.write_text("#!/bin/bash\nprintf './inspect_ai-1.2.3.tar.gz\\0'\nexit 1\n")
    find.chmod(0o755)
    build = tmp_path / "build"
    _write_files(build / "dist", DIST_FILES)
    steps = _load(".github/workflows/release.yml")["jobs"]["build"]["steps"]
    result, outputs = _run_workflow_step(
        steps[_step_index(steps, DIGEST_STEP)],
        build,
        {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert outputs == {}


@needs_digest_tools
def test_publish_refuses_without_digests(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    _write_files(dist, DIST_FILES)
    result = _check_digests(dist, "")
    assert result.returncode == 1
    assert "::error::No digests from the build job" in result.stdout


def test_build_dist_builds_with_the_hashed_toolchain() -> None:
    # Without isolation, the build backend is the one installed from the
    # hashed requirements rather than whatever PyPI serves at build time.
    action_dir = REPO / ".github" / "actions" / "build-dist"
    steps = _load(".github/actions/build-dist/action.yml")["runs"]["steps"]
    runs = [s.get("run", "").strip() for s in steps]
    installs = [r for r in runs if "pip install" in r]
    assert installs == [
        'python -m pip install --require-hashes --only-binary :all: --no-deps -r "$REQUIREMENTS"'
    ]
    # The wheel is built from the checkout, not the sdist, so it keeps the
    # sandbox tools binaries that MANIFEST.in leaves out of the sdist.
    assert "python -m build --no-isolation --sdist --wheel" in runs

    # The action's own revision supplies the requirements, wherever the source is.
    (install,) = [s for s in steps if "pip install" in s.get("run", "")]
    path = install["env"]["REQUIREMENTS"].replace(
        "${{ github.action_path }}", str(action_dir)
    )
    assert (
        Path(path).resolve()
        == (REPO / "scripts" / "build-dist" / "requirements.txt").resolve()
    )

    # The documented refresh must not keep existing pins as preferences.
    action = (action_dir / "action.yml").read_text()
    refresh = re.search(r"#\s+(uv pip compile .*?-o requirements\.txt)", action, re.S)
    assert refresh
    assert "--upgrade " in refresh.group(1)
    assert '--exclude-newer "7 days"' in refresh.group(1)

    requirements = (REPO / "scripts" / "build-dist" / "requirements.txt").read_text()
    pins = re.findall(r"^([A-Za-z0-9_.-]+)==\S+ \\$", requirements, re.MULTILINE)
    assert {"build", "setuptools", "setuptools-scm"} <= set(pins)
    requirement_lines = [
        line
        for line in requirements.splitlines()
        if line and not line.startswith(("#", " "))
    ]
    assert len(requirement_lines) == len(pins)


def test_dependabot_updates_the_build_toolchain_with_a_cooldown() -> None:
    updates = _load(".github/dependabot.yml")["updates"]
    (update,) = [u for u in updates if u["directory"] == "/scripts/build-dist"]
    assert update["package-ecosystem"] == "uv"
    # Dependabot can't open PRs that change files under .github/ for any
    # ecosystem but github-actions (dependabot/dependabot-core#15237).
    assert not update["directory"].startswith("/.github/")
    assert update["cooldown"]["default-days"] == 7
    assert update["schedule"]["interval"] == "weekly"
    assert [group["patterns"] for group in update["groups"].values()] == [["*"]]


def test_no_composite_action_runs_the_pypi_publish_docker_action() -> None:
    # pypa/gh-action-pypi-publish is a Docker action, unsupported inside a
    # composite: its image resolves against the calling repo and fails.
    for path in (REPO / ".github" / "actions").glob("*/action.yml"):
        steps = _load(str(path.relative_to(REPO)))["runs"].get("steps", [])
        assert not any(s.get("uses", "").startswith(PYPI_PUBLISH) for s in steps), path


def test_release_publishes_with_this_runs_publish_steps() -> None:
    # A recovery dispatch on main publishes an older tag; the tag's own
    # publish-dist may predate a fix, so the action comes from the run's commit.
    steps = _load(".github/workflows/release.yml")["jobs"]["publish-pypi"]["steps"]
    ci = next(s for s in steps if s.get("with", {}).get("path") == ".ci")
    assert "ref" not in ci["with"]
    assert ci["with"]["sparse-checkout"] == ".github/actions"
    dist = next(s for s in steps if s.get("id") == "dist")
    assert dist["uses"] == "./.ci/.github/actions/publish-dist"

    npm_steps = _load(".github/workflows/npm-publish.yml")["jobs"]["publish"]["steps"]
    publish = next(s for s in npm_steps if s.get("name") == "Publish to NPM")
    assert "steps.npm-version.outputs.published != 'true'" in publish["if"]


def test_release_pr_gets_every_required_check() -> None:
    # Release Please pushes the release PR with GITHUB_TOKEN, so it gets no
    # pull_request runs; each workflow providing a required status check on
    # main must be dispatched on it.
    steps = _load(".github/workflows/release.yml")["jobs"]["release-please"]["steps"]
    dispatch = next(s for s in steps if s.get("name") == "Run checks on the release PR")
    for workflow in ["build.yml", "changelog-lint.yml"]:
        assert workflow in dispatch["run"].split()


def test_release_notes_are_release_pleases() -> None:
    """release.yml changes Release Please's notes only by renaming one heading."""
    workflow = (REPO / ".github" / "workflows" / "release.yml").read_text()
    assert "gh release edit" not in workflow
    assert "release_changelog" not in workflow
    assert not (REPO / ".github" / "scripts" / "release_changelog.py").exists()


def test_heading_is_renamed_before_the_release_pr_checks_are_dispatched() -> None:
    steps = _load(".github/workflows/release.yml")["jobs"]["release-please"]["steps"]
    names = [s.get("id") or s.get("name") for s in steps]
    rename = steps[names.index("Rename the breaking changes heading")]
    assert names.index("pr") < names.index("Rename the breaking changes heading")
    assert names.index("Rename the breaking changes heading") < names.index(
        "Run checks on the release PR"
    )
    assert rename["if"] == "steps.pr.outputs.open == 'true'"
    # A failed rename must not fail the job and skip the publish jobs.
    assert rename["continue-on-error"] is True
    assert rename["env"] == {"GH_TOKEN": "${{ github.token }}"}
    assert 'breaking-changes-heading --branch "$RELEASE_BRANCH"' in rename["run"]


# ---------------------------------------------------------------------------
# Slack announcement
# ---------------------------------------------------------------------------

SLACK_ACTION = "meridianlabs-ai/actions/slack-release-announce@"
NOTES_STEP = "Read the release notes"


def test_announce_runs_only_after_pypi_publishing_succeeds() -> None:
    jobs = _load(".github/workflows/release.yml")["jobs"]
    announce = jobs["announce"]
    # A rejected or failed PyPI publish skips it; npm does not hold it back.
    assert announce["needs"] == ["release-please", "publish-pypi"]
    # No condition beyond the implicit success() of its needs, as in
    # inspect_flow and inspect_swarm.
    assert "if" not in announce
    assert announce["permissions"] == {"contents": "read"}
    assert announce["timeout-minutes"] <= 10

    steps = announce["steps"]
    assert not any(s.get("uses", "").startswith("actions/checkout@") for s in steps)
    (slack,) = [s for s in steps if s.get("uses", "").startswith(SLACK_ACTION)]
    assert re.fullmatch(r"[0-9a-f]{40}", slack["uses"].removeprefix(SLACK_ACTION))
    assert slack["with"] == {
        "webhook": "${{ secrets.SLACK_WEBHOOK_URL }}",
        "title": ":rocket: inspect-ai ${{ needs.release-please.outputs.tag }} released",
        "release-url": "${{ steps.notes.outputs.url }}",
        "release-body": "${{ steps.notes.outputs.body }}",
    }
    notes = next(s for s in steps if s.get("name") == NOTES_STEP)
    assert notes["env"]["TAG"] == "${{ needs.release-please.outputs.tag }}"
    # Untrusted text reaches the script only through the environment.
    assert "${{" not in notes["run"]


def test_only_the_announce_job_gets_the_slack_webhook() -> None:
    for path in (REPO / ".github").rglob("*.y*ml"):
        text = path.read_text()
        if path.name != "release.yml":
            assert "SLACK_WEBHOOK_URL" not in text, path
    jobs = _load(".github/workflows/release.yml")["jobs"]
    users = [name for name, job in jobs.items() if "SLACK_WEBHOOK_URL" in str(job)]
    assert users == ["announce"]


def _parse_github_output(text: str) -> dict[str, str]:
    """Parse a $GITHUB_OUTPUT file the way the runner does."""
    outputs: dict[str, str] = {}
    lines = iter(text.split("\n"))
    for line in lines:
        if "<<" in line and ("=" not in line or line.index("<<") < line.index("=")):
            key, delimiter = line.split("<<", 1)
            value: list[str] = []
            for body_line in lines:
                if body_line == delimiter:
                    break
                value.append(body_line)
            else:
                raise AssertionError(f"unterminated output {key}")
            outputs[key] = "\n".join(value)
        elif line:
            key, value_text = line.split("=", 1)
            outputs[key] = value_text
    return outputs


def _run_notes_step(
    tmp_path: Path, gh_script: str
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Run the announce job's notes step with a fake `gh`; return its $GITHUB_OUTPUT."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(f"#!/bin/bash\n{gh_script}\n")
    gh.chmod(0o755)
    output = tmp_path / "github-output"
    output.write_text("")
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    steps = _load(".github/workflows/release.yml")["jobs"]["announce"]["steps"]
    step = next(s for s in steps if s.get("name") == NOTES_STEP)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GH_TOKEN": "token",
        "TAG": "0.3.300",
        "GITHUB_REPOSITORY": GH_REPO,
        "GITHUB_OUTPUT": str(output),
        "RUNNER_TEMP": str(runner_temp),
    }
    # The runner's default shell for `run:` steps.
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    return result, output


needs_notes_tools = pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in ("bash", "jq", "openssl")),
    reason="needs bash, jq and openssl",
)


@needs_notes_tools
@pytest.mark.parametrize("trailing_newline", [True, False])
def test_announce_reads_the_notes_of_the_resolved_tag(
    tmp_path: Path, trailing_newline: bool
) -> None:
    """The notes reach the step output intact, however hostile their text."""
    body = (
        "## [0.3.300](https://github.com/x/y/compare/0.3.299...0.3.300)\n"
        "\n"
        "* fix: $(touch pwned) `touch pwned` ${HOME} <!channel>\n"
        "EOF\n"
        "body<<EOF\n"
        "url=https://evil.example"
    ) + ("\n" if trailing_newline else "")
    url = f"https://github.com/{GH_REPO}/releases/tag/0.3.300"
    release = tmp_path / "release.json"
    release.write_text(json.dumps({"url": url, "body": body}))
    gh_args = tmp_path / "gh-args"

    result, output = _run_notes_step(tmp_path, f'echo "$@" > {gh_args}\ncat {release}')

    assert result.returncode == 0, result.stdout + result.stderr
    assert gh_args.read_text().split() == [
        "release",
        "view",
        "0.3.300",
        "--repo",
        GH_REPO,
        "--json",
        "url,body",
    ]
    assert _parse_github_output(output.read_text()) == {
        "url": url,
        "body": body,
    }
    assert not (tmp_path / "pwned").exists()


@needs_notes_tools
def test_announce_fails_when_the_release_cannot_be_read(tmp_path: Path) -> None:
    result, output = _run_notes_step(tmp_path, "echo 'release not found' >&2\nexit 1")
    assert result.returncode != 0
    assert output.read_text() == ""


# ---------------------------------------------------------------------------
# Changelog Lint: PRs other than the release PR must not edit CHANGELOG.md
# ---------------------------------------------------------------------------

CHANGELOG_LINT = ".github/workflows/changelog-lint.yml"
LINT_STEP = "Check CHANGELOG.md is not edited"


def test_changelog_lint_runs_on_every_pr_and_on_dispatch() -> None:
    # A required check filtered by path would leave PRs that don't touch
    # CHANGELOG.md waiting for a check that never runs.
    workflow = _load(CHANGELOG_LINT)
    triggers = workflow[True]
    assert triggers["pull_request"] is None
    assert "workflow_dispatch" in triggers
    # A dispatched run needs main's history for the merge base. 0 is falsy in
    # expressions, so the depths must be quoted.
    checkout = workflow["jobs"]["lint"]["steps"][0]
    assert checkout["with"]["fetch-depth"] == (
        "${{ github.event_name == 'workflow_dispatch' && '0' || '2' }}"
    )
    # The required check's name: a fixed string, with no matrix or job `if`.
    job = workflow["jobs"]["lint"]
    assert job["name"] == "no-changelog-edits"
    assert "if" not in job and "strategy" not in job


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _lint(
    tmp_path: Path,
    *,
    edit: bool,
    event: str = "pull_request",
    branch: str = "feature",
    head_repo: str = GH_REPO,
) -> subprocess.CompletedProcess[str]:
    """Run the lint step on a PR branch that does or doesn't edit CHANGELOG.md.

    A pull_request run checks out the PR's merge commit; a dispatched run
    checks out the branch with origin/main available.
    """
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n\n## 0.3.278\n\n- x\n")
    (tmp_path / "code.py").write_text("x = 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "base")
    _git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(tmp_path, "checkout", "-qb", branch)
    (tmp_path / "code.py").write_text("x = 2\n")
    if edit:
        (tmp_path / "CHANGELOG.md").write_text(
            "# Changelog\n\n## Unreleased\n\n- y\n\n## 0.3.278\n\n- x\n"
        )
    _git(tmp_path, "commit", "-qam", "change")
    if event == "pull_request":
        # Move main on, so the PR's merge commit has a distinct base parent.
        _git(tmp_path, "checkout", "-q", "main")
        (tmp_path / "other.py").write_text("y = 1\n")
        _git(tmp_path, "add", "other.py")
        _git(tmp_path, "commit", "-qm", "main moves on")
        _git(tmp_path, "merge", "-q", "--no-ff", "-m", "merge", branch)

    steps = _load(CHANGELOG_LINT)["jobs"]["lint"]["steps"]
    step = next(s for s in steps if s.get("name") == LINT_STEP)
    env = {
        **os.environ,
        "EVENT_NAME": event,
        "BRANCH": branch,
        "HEAD_REPO": head_repo if event == "pull_request" else "",
        "RELEASE_BRANCH": step["env"]["RELEASE_BRANCH"],
        "GITHUB_REPOSITORY": GH_REPO,
    }
    return subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )


needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


@needs_bash
@pytest.mark.parametrize("event", ["pull_request", "workflow_dispatch"])
def test_changelog_lint_passes_when_changelog_md_is_untouched(
    tmp_path: Path, event: str
) -> None:
    result = _lint(tmp_path, edit=False, event=event)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "CHANGELOG.md is unchanged." in result.stdout


@needs_bash
@pytest.mark.parametrize("event", ["pull_request", "workflow_dispatch"])
def test_changelog_lint_fails_a_pr_that_edits_changelog_md(
    tmp_path: Path, event: str
) -> None:
    result = _lint(tmp_path, edit=True, event=event)
    assert result.returncode == 1
    assert "::error file=CHANGELOG.md::" in result.stdout
    assert "your PR title is the changelog line" in result.stdout


@needs_bash
@pytest.mark.parametrize("event", ["pull_request", "workflow_dispatch"])
def test_changelog_lint_exempts_the_release_pr(tmp_path: Path, event: str) -> None:
    result = _lint(tmp_path, edit=True, event=event, branch=BRANCH)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Release PR" in result.stdout


@needs_bash
def test_changelog_lint_does_not_exempt_a_fork_branch_named_like_the_release_pr(
    tmp_path: Path,
) -> None:
    result = _lint(tmp_path, edit=True, branch=BRANCH, head_repo="someone/inspect_ai")
    assert result.returncode == 1


# ---------------------------------------------------------------------------
# Viewer bundle check: the committed bundle is a build of the pinned ts-mono
# ---------------------------------------------------------------------------

BUILD_DIST = ".github/actions/build-dist/action.yml"
CHECK_VIEWER = ".github/actions/check-viewer-dist/action.yml"
VIEWER_SCRIPT = REPO / "scripts" / "build-dist" / "viewer-dist.sh"
VIEWER_DIST = "src/inspect_ai/_view/dist"
VIEWER_SUBMODULE = "src/inspect_ai/_view/ts-mono"
EXPORT_STEP = "Export pinned viewer source"
VIEWER_BUILD_STEP = "Build viewer from pinned source"
VIEWER_CHECK_STEP = "Check committed viewer bundle"
PACKAGED_STEP = "Check viewer bundle files"
PREPARE_STEP = "Download and verify sandbox tools"
BUNDLE = {
    "index.html": "<html></html>\n",
    "assets/index.js": "console.log(1);\n",
}
OTHER_BUNDLE = {**BUNDLE, "assets/index.js": "console.log(2);\n"}
PINNED_MANIFEST = '{"packageManager": "pnpm@1.0.0"}\n'
# Every job that calls build-dist, with the checkout it builds. In each of
# these workflows the job VIEWER_JOB calls check-viewer-dist on that checkout.
BUILD_DIST_CALLERS = [
    ("release.yml", "build", "."),
    ("publish.yml", "build", "."),
    ("release-pr-checks.yml", "checks", "."),
    ("publish-parity.yml", "parity", "release-source"),
]
VIEWER_JOB = "viewer"

needs_viewer_tools = pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None, reason="needs bash on POSIX"
)


def _write_files(root: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def _viewer_checkout(
    root: Path,
    *,
    committed: dict[str, str] | None,
    source: dict[str, str],
    stale_output: dict[str, str] | None = None,
) -> Path:
    """Create a checkout whose ts-mono submodule builds `source`.

    The stand-in viewer source keeps its bundle in apps/inspect/bundle, which
    the fake pnpm in `_run_viewer_steps` copies to apps/inspect/dist. The
    checkout commits `committed` as its viewer bundle (None: no bundle). The
    pinned source commits `stale_output` in its build output directory.
    """
    origin = root.parent / f"{root.name}-ts-mono"
    origin.mkdir(parents=True)
    _git(origin, "init", "-q", "-b", "main")
    _write_files(origin, {"package.json": PINNED_MANIFEST})
    _write_files(origin / "apps" / "inspect" / "bundle", source)
    if stale_output is not None:
        _write_files(origin / "apps" / "inspect" / "dist", stale_output)
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "viewer source")

    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _write_files(root, {"pyproject.toml": "[project]\n"})
    if committed is not None:
        _write_files(root / VIEWER_DIST, committed)
    _git(root, "clone", "-q", str(origin), VIEWER_SUBMODULE)
    # Adding a repository records it as a gitlink, as a submodule is.
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "checkout")
    return root


def _viewer_script(
    checkout: Path, command: str, *args: Path | str
) -> subprocess.CompletedProcess[str]:
    temp = checkout.parent / "runner-temp"
    temp.mkdir(exist_ok=True)
    return subprocess.run(
        ["bash", str(VIEWER_SCRIPT), command, *map(str, args)],
        cwd=checkout,
        env={**os.environ, "RUNNER_TEMP": str(temp)},
        capture_output=True,
        text=True,
    )


def _tree(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): path.read_text()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


@needs_viewer_tools
def test_viewer_export_writes_the_pinned_commit(tmp_path: Path) -> None:
    checkout = _viewer_checkout(tmp_path / "repo", committed=BUNDLE, source=BUNDLE)
    submodule = checkout / VIEWER_SUBMODULE
    # Neither uncommitted changes nor untracked files reach the export.
    _write_files(submodule / "apps" / "inspect" / "bundle", OTHER_BUNDLE)
    _write_files(submodule, {"untracked.js": "x\n"})
    before = [_git(repo, "status", "--porcelain") for repo in (checkout, submodule)]
    export = tmp_path / "export"
    result = _viewer_script(checkout, "export", export)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _tree(export) == {
        "package.json": PINNED_MANIFEST,
        **{f"apps/inspect/bundle/{name}": text for name, text in BUNDLE.items()},
    }
    # The checkout's and the submodule's indexes and files are left alone.
    assert before == [
        _git(repo, "status", "--porcelain") for repo in (checkout, submodule)
    ]
    assert _tree(submodule / "apps" / "inspect" / "bundle") == OTHER_BUNDLE


@needs_viewer_tools
@pytest.mark.parametrize(
    "state", ["not checked out", "other commit", "not a submodule"]
)
def test_viewer_export_fails_unless_the_submodule_is_at_the_pinned_commit(
    tmp_path: Path, state: str
) -> None:
    checkout = _viewer_checkout(tmp_path / "repo", committed=BUNDLE, source=BUNDLE)
    submodule = checkout / VIEWER_SUBMODULE
    if state == "not checked out":
        # What a checkout without submodules leaves: an empty directory.
        shutil.rmtree(submodule)
        submodule.mkdir()
        message = "is not checked out"
    elif state == "other commit":
        _write_files(submodule, {"package.json": '{"name": "other"}\n'})
        _git(submodule, "commit", "-qam", "unpinned")
        message = "but the commit pins"
    else:
        shutil.rmtree(submodule)
        _git(checkout, "rm", "-q", "--cached", VIEWER_SUBMODULE)
        _write_files(submodule, {"package.json": "{}\n"})
        _git(checkout, "add", ".")
        _git(checkout, "commit", "-qm", "vendored source")
        message = "is missing or not a submodule in the commit"
    export = tmp_path / "export"
    result = _viewer_script(checkout, "export", export)
    assert result.returncode == 1, result.stdout + result.stderr
    assert message in result.stdout
    assert not export.exists() or not any(export.iterdir())


# The stand-in for the viewer's build: the bundle is the exported source's
# apps/inspect/bundle, plus a source map. PNPM_BUILD_ALSO is a command the
# build runs as well, as code in the viewer's dependencies could.
FAKE_PNPM = """#!/bin/bash
set -e
echo "$PWD|$*" >> "$PNPM_LOG"
if [ "$1" = "--filter" ] && [ -z "$PNPM_BUILDS_NOTHING" ]; then
  mkdir -p apps/inspect/dist
  cp -R apps/inspect/bundle/. apps/inspect/dist/
  echo '{}' > apps/inspect/dist/assets/index.js.map
  eval "$PNPM_BUILD_ALSO"
fi
"""


def _viewer_workspace(
    workspace: Path,
    source: str,
    *,
    committed: dict[str, str],
    other: dict[str, str],
    stale_output: dict[str, str] | None = None,
) -> Path:
    """Create the checkout a job checks or builds; return it.

    Its pinned viewer source builds BUNDLE.

    With a `source` other than the workspace (publish-parity.yml), the
    workspace is the checkout that supplies the actions, and commits `other`
    as its bundle, so a check of the wrong checkout gives the wrong result.
    """
    if source != ".":
        _viewer_checkout(workspace, committed=other, source=BUNDLE)
    return _viewer_checkout(
        workspace / source,
        committed=committed,
        source=BUNDLE,
        stale_output=stale_output,
    )


class ActionSteps(NamedTuple):
    ran: list[str]
    result: subprocess.CompletedProcess[str]
    outputs: dict[str, str]
    pnpm_manifest: Path | None
    pnpm_calls: list[str]

    @property
    def export(self) -> Path:
        return Path(self.outputs["dir"])


def _run_action_steps(
    action: str,
    workspace: Path,
    inputs: dict[str, str],
    *,
    only: str | None = None,
    pnpm_builds: bool = True,
    build_also: str = "",
) -> ActionSteps:
    """Run a composite action's `run` steps as the runner would, with a fake pnpm.

    Runs the steps (or the one named `only`) in order, in their working
    directories and with their environments, and stops at the first failure.
    The setup-pnpm and setup-node steps are skipped; `pnpm_manifest` is the
    file the setup-pnpm step would read. `outputs` holds every output the
    steps wrote.
    """
    scratch = workspace.parent
    bin_dir = scratch / "bin"
    bin_dir.mkdir(exist_ok=True)
    pnpm = bin_dir / "pnpm"
    pnpm.write_text(FAKE_PNPM)
    pnpm.chmod(0o755)
    pnpm_log = scratch / "pnpm-log"
    pnpm_log.write_text("")
    runner_temp = scratch / "runner-temp"
    runner_temp.mkdir(exist_ok=True)

    steps = _load(action)["runs"]["steps"]
    if only is not None:
        steps = [s for s in steps if s.get("name") == only]
        assert len(steps) == 1
    values = {
        "github.action_path": str((REPO / action).parent),
        **{f"inputs.{name}": value for name, value in inputs.items()},
    }

    def evaluate(text: str) -> str:
        for expression, value in values.items():
            text = text.replace("${{ " + expression + " }}", value)
        assert "${{" not in text, text
        return text

    ran: list[str] = []
    result: subprocess.CompletedProcess[str] | None = None
    outputs: dict[str, str] = {}
    pnpm_manifest: Path | None = None
    for step in steps:
        if step.get("uses", "").startswith("pnpm/action-setup@"):
            # The action joins its input to the workspace, without resolving
            # symlinks (path.join in Node).
            manifest = evaluate(step["with"]["package_json_file"])
            assert not os.path.isabs(manifest), manifest
            pnpm_manifest = Path(os.path.normpath(os.path.join(workspace, manifest)))
        if "run" not in step:
            continue
        output = scratch / "github-output"
        output.write_text("")
        env = {
            **os.environ,
            # The runner has python3, which check-viewer-dist uses.
            "PATH": os.pathsep.join(
                [str(bin_dir), str(Path(sys.executable).parent), os.environ["PATH"]]
            ),
            "PNPM_LOG": str(pnpm_log),
            "PNPM_BUILDS_NOTHING": "" if pnpm_builds else "1",
            "PNPM_BUILD_ALSO": build_also,
            "RUNNER_TEMP": str(runner_temp),
            "GITHUB_WORKSPACE": str(workspace),
            "GITHUB_OUTPUT": str(output),
            **{k: evaluate(v) for k, v in step.get("env", {}).items()},
        }
        assert step["shell"] == "bash"
        # The runner's command for `shell: bash`.
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
            cwd=workspace / evaluate(step["working-directory"]),
            env=env,
            capture_output=True,
            text=True,
        )
        ran.append(step["name"])
        # The runner keeps a failed step's outputs too.
        for key, value in _parse_github_output(output.read_text()).items():
            values[f"steps.{step['id']}.outputs.{key}"] = value
            outputs[key] = value
        if result.returncode != 0:
            break
    assert result is not None
    return ActionSteps(
        ran, result, outputs, pnpm_manifest, pnpm_log.read_text().splitlines()
    )


def _run_viewer_steps(
    workspace: Path, source: str, *, pnpm_builds: bool = True, build_also: str = ""
) -> ActionSteps:
    """Run check-viewer-dist, as the job that checks the viewer bundle does."""
    return _run_action_steps(
        CHECK_VIEWER,
        workspace,
        {"source": source},
        pnpm_builds=pnpm_builds,
        build_also=build_also,
    )


def _run_packaged_step(
    workspace: Path, source: str, viewer_commit: str
) -> subprocess.CompletedProcess[str]:
    """Run build-dist's viewer step, as the job that builds the distributions does."""
    return _run_action_steps(
        BUILD_DIST,
        workspace,
        {"source": source, "viewer-commit": viewer_commit},
        only=PACKAGED_STEP,
    ).result


@needs_viewer_tools
@pytest.mark.parametrize("source", [".", "release-source"])
def test_release_build_passes_when_the_committed_bundle_is_the_pinned_build(
    tmp_path: Path, source: str
) -> None:
    workspace = tmp_path / "workspace"
    checkout = _viewer_workspace(
        workspace, source, committed=BUNDLE, other=OTHER_BUNDLE
    )
    steps = _run_viewer_steps(workspace, source)
    assert steps.result.returncode == 0, steps.result.stdout + steps.result.stderr
    assert steps.ran == [EXPORT_STEP, VIEWER_BUILD_STEP, VIEWER_CHECK_STEP]
    assert f"{VIEWER_DIST} matches the build" in steps.result.stdout
    # The viewer is installed and built in the export, outside the checkout.
    assert checkout not in steps.export.parents
    assert steps.pnpm_calls == [
        f"{steps.export}|install --frozen-lockfile",
        f"{steps.export}|--filter @meridianlabs/log-viewer --fail-if-no-match build",
    ]
    assert _git(checkout, "status", "--porcelain", "--ignored") == ""
    assert _git(checkout / VIEWER_SUBMODULE, "status", "--porcelain", "--ignored") == ""

    # The job that builds the distributions accepts a checkout of the commit
    # this job reports.
    assert steps.outputs["commit"] == _git(checkout, "rev-parse", "HEAD").strip()
    packaged = _run_packaged_step(workspace, source, steps.outputs["commit"])
    assert packaged.returncode == 0, packaged.stdout + packaged.stderr
    assert f"{VIEWER_DIST} in the checkout is the committed bundle" in packaged.stdout


@needs_viewer_tools
@pytest.mark.parametrize("source", [".", "release-source"])
@pytest.mark.parametrize("checked", ["an earlier commit", "no commit"])
def test_release_build_fails_unless_the_viewer_check_covered_its_commit(
    tmp_path: Path, source: str, checked: str
) -> None:
    """The bundle is checked in one job and packaged from another's checkout."""
    workspace = tmp_path / "workspace"
    checkout = _viewer_workspace(
        workspace, source, committed=BUNDLE, other=OTHER_BUNDLE
    )
    earlier = _git(checkout, "rev-parse", "HEAD").strip()
    _write_files(checkout, {"pyproject.toml": "[project]\nname = 'later'\n"})
    _git(checkout, "commit", "-qam", "later")
    commit = earlier if checked == "an earlier commit" else ""
    packaged = _run_packaged_step(workspace, source, commit)
    assert packaged.returncode == 1, packaged.stdout + packaged.stderr
    assert "::error::The viewer bundle check covered" in packaged.stdout
    assert f"{VIEWER_DIST} in the checkout is" not in packaged.stdout


@needs_viewer_tools
def test_viewer_commit_is_recorded_before_the_viewer_code_runs(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    checkout = _viewer_workspace(workspace, ".", committed=BUNDLE, other=OTHER_BUNDLE)
    shutil.rmtree(checkout / VIEWER_SUBMODULE)
    (checkout / VIEWER_SUBMODULE).mkdir()
    steps = _run_viewer_steps(workspace, ".")
    # The export failed, and the commit was written before it started.
    assert steps.ran == [EXPORT_STEP]
    assert steps.result.returncode == 1
    assert steps.outputs == {"commit": _git(checkout, "rev-parse", "HEAD").strip()}
    action = _load(CHECK_VIEWER)
    assert action["outputs"]["commit"]["value"] == "${{ steps.viewer.outputs.commit }}"
    export = action["runs"]["steps"][0]
    assert (export["name"], export["id"]) == (EXPORT_STEP, "viewer")
    assert export["run"].splitlines()[0] == (
        'echo "commit=$(git rev-parse HEAD)" >> "$GITHUB_OUTPUT"'
    )


@needs_viewer_tools
@pytest.mark.parametrize("source", [".", "release-source"])
def test_viewer_check_compares_with_the_commit_recorded_before_the_build(
    tmp_path: Path, source: str
) -> None:
    """The build cannot have the check compare another commit than the one reported."""
    workspace = tmp_path / "workspace"
    checkout = _viewer_workspace(
        workspace, source, committed=OTHER_BUNDLE, other=BUNDLE
    )
    reported = _git(checkout, "rev-parse", "HEAD")
    # A later commit's bundle is the pinned build; the checked-out one's is not.
    _write_files(checkout / VIEWER_DIST, BUNDLE)
    _git(checkout, "commit", "-qam", "matching bundle")
    _git(checkout, "branch", "matching")
    _git(checkout, "reset", "-q", "--hard", reported)
    steps = _run_viewer_steps(
        workspace, source, build_also=f"git -C '{checkout}' checkout -q matching"
    )
    assert steps.ran == [EXPORT_STEP, VIEWER_BUILD_STEP, VIEWER_CHECK_STEP]
    assert _git(checkout, "rev-parse", "HEAD") != reported
    assert steps.outputs["commit"] == reported
    assert steps.result.returncode == 1, steps.result.stdout + steps.result.stderr
    assert f"::error::{VIEWER_DIST} is out of sync" in steps.result.stdout


@needs_viewer_tools
@pytest.mark.parametrize("commit", ["", "0123456789abcdef0123456789abcdef01234567"])
def test_viewer_check_fails_for_a_commit_the_checkout_does_not_have(
    tmp_path: Path, commit: str
) -> None:
    checkout = _viewer_checkout(tmp_path / "repo", committed=BUNDLE, source=BUNDLE)
    build = tmp_path / "build"
    _write_files(build, BUNDLE)
    # Without a commit, as dist-validation runs it, the check reads HEAD.
    assert _viewer_script(checkout, "check", build).returncode == 0
    result = _viewer_script(checkout, "check", build, commit)
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"::error::'{commit}' is not a commit" in result.stdout


@needs_viewer_tools
@pytest.mark.parametrize("source", [".", "release-source"])
def test_release_build_sets_up_pnpm_from_the_exported_manifest(
    tmp_path: Path, source: str
) -> None:
    workspace = tmp_path / "workspace"
    checkout = _viewer_workspace(
        workspace, source, committed=BUNDLE, other=OTHER_BUNDLE
    )
    # An uncommitted edit leaves the submodule at the pinned commit.
    _write_files(
        checkout / VIEWER_SUBMODULE, {"package.json": '{"packageManager": "other"}\n'}
    )
    steps = _run_viewer_steps(workspace, source)
    assert steps.result.returncode == 0, steps.result.stdout + steps.result.stderr
    assert steps.pnpm_manifest is not None
    assert steps.pnpm_manifest == steps.export / "package.json"
    assert steps.pnpm_manifest.read_text() == PINNED_MANIFEST


NOT_COMMITTED_FILES = f"::error::{VIEWER_DIST} in the checkout is not the committed"
NOT_A_CHECKOUT_DIRECTORY = (
    f"::error::{VIEWER_DIST} is missing or not a directory in the"
)
ATTRIBUTES_APPLY = f"::error::Git attributes apply to {VIEWER_DIST}"
PACKAGED_CHANGES = {
    "ignored file added": NOT_COMMITTED_FILES,
    "file changed": NOT_COMMITTED_FILES,
    "file removed": NOT_COMMITTED_FILES,
    "symlink": NOT_A_CHECKOUT_DIRECTORY,
    "line endings, converted by config": NOT_COMMITTED_FILES,
    "line endings, converted by configured attributes": NOT_COMMITTED_FILES,
    "line endings, converted by the bundle's attributes": ATTRIBUTES_APPLY,
    "line endings, converted by the repository's attributes": ATTRIBUTES_APPLY,
}


@needs_viewer_tools
@pytest.mark.parametrize("source", [".", "release-source"])
@pytest.mark.parametrize("change", PACKAGED_CHANGES)
def test_release_build_fails_when_the_packaged_bundle_is_not_the_committed_one(
    tmp_path: Path, source: str, change: str
) -> None:
    """The distributions package the checkout's files, which the commit does not fix."""
    bundle = BUNDLE
    if change == "line endings, converted by the bundle's attributes":
        bundle = {**BUNDLE, ".gitattributes": "* text\n"}
    workspace = tmp_path / "workspace"
    checkout = _viewer_workspace(
        workspace, source, committed=bundle, other=OTHER_BUNDLE
    )
    dist = checkout / VIEWER_DIST
    if change == "ignored file added":
        # As the repository ignores the bundle's source maps.
        (checkout / ".git" / "info" / "exclude").write_text("*.map\n")
        _write_files(dist, {"assets/index.js.map": "{}\n"})
        assert _git(checkout, "status", "--porcelain") == ""
    elif change == "file changed":
        _write_files(dist, {"assets/index.js": "console.log(2);\n"})
    elif change == "file removed":
        (dist / "index.html").unlink()
    elif change == "symlink":
        moved = checkout.parent / "moved-bundle"
        dist.rename(moved)
        dist.symlink_to(moved, target_is_directory=True)
    else:
        # git reads the file as its committed content, which the
        # distributions would not package.
        if change == "line endings, converted by config":
            _git(checkout, "config", "core.autocrlf", "input")
        elif change == "line endings, converted by configured attributes":
            attributes = checkout.parent / "attributes"
            attributes.write_text("* text\n")
            _git(checkout, "config", "core.attributesFile", str(attributes))
        elif change == "line endings, converted by the repository's attributes":
            (checkout / ".git" / "info" / "attributes").write_text("* text\n")
        (dist / "index.html").write_bytes(b"<html></html>\r\n")
    # The checkout is at the commit the viewer check covered; only its files
    # differ.
    head = _git(checkout, "rev-parse", "HEAD").strip()
    packaged = _run_packaged_step(workspace, source, head)
    assert packaged.returncode == 1, packaged.stdout + packaged.stderr
    assert PACKAGED_CHANGES[change] in packaged.stdout


@needs_viewer_tools
def test_release_build_compares_only_the_output_of_its_own_build(
    tmp_path: Path,
) -> None:
    # The pinned source commits build output that the committed bundle
    # matches, and its build writes nothing.
    stale = {**BUNDLE, "assets/stale.js": "console.log(0);\n"}
    workspace = tmp_path / "workspace"
    _viewer_workspace(
        workspace, ".", committed=stale, other=OTHER_BUNDLE, stale_output=stale
    )
    steps = _run_viewer_steps(workspace, ".", pnpm_builds=False)
    assert steps.ran == [EXPORT_STEP, VIEWER_BUILD_STEP, VIEWER_CHECK_STEP]
    assert steps.result.returncode == 1, steps.result.stdout + steps.result.stderr
    assert "::error::Viewer build output" in steps.result.stdout


@needs_viewer_tools
@pytest.mark.parametrize("source", [".", "release-source"])
@pytest.mark.parametrize("bundle", ["differs", "built from unpinned source"])
def test_release_build_fails_when_the_committed_bundle_is_not_the_pinned_build(
    tmp_path: Path, source: str, bundle: str
) -> None:
    workspace = tmp_path / "workspace"
    checkout = _viewer_workspace(
        workspace, source, committed=OTHER_BUNDLE, other=BUNDLE
    )
    if bundle == "built from unpinned source":
        # The submodule's files, but not its pinned commit, give the bundle.
        _write_files(
            checkout / VIEWER_SUBMODULE / "apps" / "inspect" / "bundle", OTHER_BUNDLE
        )
    steps = _run_viewer_steps(workspace, source)
    assert steps.ran == [EXPORT_STEP, VIEWER_BUILD_STEP, VIEWER_CHECK_STEP]
    # The job fails, so the job that builds the distributions, which needs
    # it, does not run (test_distributions_are_built_only_after_the_viewer_check).
    assert steps.result.returncode == 1, steps.result.stdout + steps.result.stderr
    assert f"::error::{VIEWER_DIST} is out of sync" in steps.result.stdout


@needs_viewer_tools
def test_release_build_fails_when_the_submodule_is_not_checked_out(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    checkout = _viewer_checkout(workspace, committed=BUNDLE, source=BUNDLE)
    shutil.rmtree(checkout / VIEWER_SUBMODULE)
    (checkout / VIEWER_SUBMODULE).mkdir()
    steps = _run_viewer_steps(workspace, ".")
    assert steps.ran == [EXPORT_STEP]
    assert steps.result.returncode == 1
    assert "is not checked out" in steps.result.stdout
    assert steps.pnpm_calls == []


def _step_index(steps: list[dict[str, Any]], key: str) -> int:
    return next(
        i
        for i, s in enumerate(steps)
        if s.get("name") == key or s.get("uses", "").startswith(key)
    )


def test_check_viewer_dist_builds_the_pinned_source_and_compares() -> None:
    action_dir = (REPO / CHECK_VIEWER).parent
    steps = _load(CHECK_VIEWER)["runs"]["steps"]
    assert [s.get("name") or s["uses"].split("@")[0] for s in steps] == [
        EXPORT_STEP,
        "pnpm/action-setup",
        "Set up Node.js",
        VIEWER_BUILD_STEP,
        VIEWER_CHECK_STEP,
    ]
    export, pnpm, node, build, check = steps

    # The action's own revision supplies the script, wherever the source is,
    # and the script runs in the source.
    for step in (export, check):
        path = step["env"]["VIEWER_SCRIPT"].replace(
            "${{ github.action_path }}", str(action_dir)
        )
        assert Path(path).resolve() == VIEWER_SCRIPT
        assert step["working-directory"] == "${{ inputs.source }}"
    assert 'bash "$VIEWER_SCRIPT" export "$dir"' in export["run"]
    # The comparison names the commit recorded before the build.
    assert (
        check["run"] == 'bash "$VIEWER_SCRIPT" check "$VIEWER_BUILD" "$VIEWER_COMMIT"'
    )
    assert check["env"]["VIEWER_COMMIT"] == "${{ steps.viewer.outputs.commit }}"
    assert check["env"]["VIEWER_BUILD"] == (
        "${{ steps.viewer.outputs.dir }}/apps/inspect/dist"
    )

    # The viewer is built in the export of the pinned commit.
    assert build["working-directory"] == "${{ steps.viewer.outputs.dir }}"
    # A filter that selects no package fails instead of building nothing.
    assert [line for line in build["run"].splitlines() if not line.startswith("#")] == [
        "pnpm install --frozen-lockfile",
        "rm -rf apps/inspect/dist",
        "pnpm --filter @meridianlabs/log-viewer --fail-if-no-match build",
    ]

    # The same pnpm and Node setup as dist-validation, with no cache.
    validation = _load(".github/workflows/log_viewer.yml")["jobs"]["dist-validation"][
        "steps"
    ]
    assert pnpm["uses"] == validation[_step_index(validation, "pnpm/")]["uses"]
    assert pnpm["with"] == {"package_json_file": "${{ steps.viewer.outputs.manifest }}"}
    validation_node = validation[_step_index(validation, "actions/setup-node@")]
    assert node["uses"] == validation_node["uses"]
    assert node["with"] == validation_node["with"]
    assert node["with"] == {"node-version": "22.x", "package-manager-cache": False}


def test_build_dist_runs_no_viewer_build() -> None:
    action = _load(BUILD_DIST)
    steps = action["runs"]["steps"]
    # No Node toolchain is set up and no npm code runs where the sdist and
    # wheel are built.
    assert [s["uses"].split("@")[0] for s in steps if "uses" in s] == [
        "actions/setup-python"
    ]
    for step in steps:
        assert not re.search(
            r"\b(pnpm|npm|npx|node|yarn|corepack)\b", step.get("run", "")
        )

    # The checkout's bundle files and commit are checked, then the sandbox
    # tools are packaged right after their digest gate.
    packaged = _step_index(steps, PACKAGED_STEP)
    assert [s["name"] for s in steps[packaged : packaged + 3]] == [
        PACKAGED_STEP,
        PREPARE_STEP,
        "Build",
    ]
    assert steps[packaged + 1]["run"] == 'python "$RELEASE_SCRIPT" prepare'
    assert steps[packaged + 2]["run"].startswith("python -m build ")

    # The action's own revision supplies the script, which runs in the source
    # with the commit the caller passes.
    step = steps[packaged]
    path = step["env"]["VIEWER_SCRIPT"].replace(
        "${{ github.action_path }}", str((REPO / BUILD_DIST).parent)
    )
    assert Path(path).resolve() == VIEWER_SCRIPT
    assert step["working-directory"] == "${{ inputs.source }}"
    assert step["run"] == 'bash "$VIEWER_SCRIPT" packaged "$VIEWER_COMMIT"'
    assert step["env"]["VIEWER_COMMIT"] == "${{ inputs.viewer-commit }}"
    assert action["inputs"]["viewer-commit"]["required"] is True
    assert "default" not in action["inputs"]["viewer-commit"]


def _source_checkout(steps: list[dict[str, Any]], source: str) -> dict[str, Any]:
    (checkout,) = [
        s
        for s in steps
        if s.get("uses", "").startswith("actions/checkout@")
        and s.get("with", {}).get("path", ".") == source
    ]
    return checkout


@pytest.mark.parametrize("workflow,job_name,source", BUILD_DIST_CALLERS)
def test_distributions_are_built_only_after_the_viewer_check(
    workflow: str, job_name: str, source: str
) -> None:
    """The viewer build's npm code runs in a job apart from the packaging job."""
    jobs = _load(f".github/workflows/{workflow}")["jobs"]
    job, viewer = jobs[job_name], jobs[VIEWER_JOB]

    # The viewer job checks the bundle of the source, with no cache, no
    # credentials and nothing to hand on but its result and its `commit`.
    assert viewer["permissions"] == {"contents": "read"}
    assert viewer["cache-mode"] == "none"
    assert "secrets." not in json.dumps(viewer)
    assert "environment" not in viewer
    assert viewer["outputs"]["commit"] == "${{ steps.check.outputs.commit }}"
    # release.yml's viewer job also reports the commit it read the tag at
    # (test_release_builds_only_the_commit_the_viewer_job_read_the_tag_at).
    taken = {"commit", "tag-commit"} if workflow == "release.yml" else {"commit"}
    assert set(viewer["outputs"]) == taken
    check = next(s for s in viewer["steps"] if s.get("id") == "check")
    assert check["uses"] == "./.github/actions/check-viewer-dist"
    assert check.get("with", {}).get("source", ".") == source
    assert {s["uses"].split("@")[0] for s in viewer["steps"] if "uses" in s} == {
        "actions/checkout",
        check["uses"],
    }
    viewer_checkout = _source_checkout(viewer["steps"], source)
    assert viewer_checkout["with"]["submodules"] is True
    assert viewer_checkout["with"]["persist-credentials"] is False

    # The packaging job runs only if the viewer job succeeded, on a checkout
    # of its own of the same ref, and passes build-dist the commit that job
    # checked. Nothing else comes from the viewer job.
    needs = job["needs"]
    assert VIEWER_JOB in ([needs] if isinstance(needs, str) else needs)
    assert not re.search("always|cancelled|failure", job.get("if", ""))
    steps = job["steps"]
    call = steps[_step_index(steps, "./.github/actions/build-dist")]
    assert call["with"].get("source", ".") == source
    assert call["with"]["viewer-commit"] == "${{ needs.viewer.outputs.commit }}"
    references = re.findall(r"needs\.viewer\.([\w.-]+)", json.dumps(job))
    assert sorted(references) == sorted(f"outputs.{name}" for name in taken)
    checkout = _source_checkout(steps[: steps.index(call)], source)
    assert checkout["with"].get("ref") == viewer_checkout["with"].get("ref")
    assert "needs.viewer." not in checkout["with"].get("ref", "")
    uses = [s.get("uses", "") for s in steps]
    assert not any(
        u.startswith(("pnpm/", "actions/setup-node@", "actions/download-artifact@"))
        for u in uses
    )

    # The checkout build-dist builds has the submodule, with the history and
    # tags the sdist and wheel build needs, and leaves no token behind.
    assert checkout["with"]["submodules"] is True
    assert checkout["with"]["fetch-depth"] == 0
    assert checkout["with"]["persist-credentials"] is False

    assert job["permissions"] == {"contents": "read"}
    assert "secrets." not in json.dumps(job)
    assert "environment" not in job


def test_every_build_dist_caller_is_covered() -> None:
    callers: dict[str, list[tuple[str, str]]] = {
        "build-dist": [],
        "check-viewer-dist": [],
    }
    for path in sorted((REPO / ".github" / "workflows").glob("*.yml")):
        for job_name, job in yaml.safe_load(path.read_text())["jobs"].items():
            for step in job.get("steps", []):
                action = step.get("uses", "").rpartition(".github/actions/")[2]
                if action in callers:
                    callers[action].append((path.name, job_name))
    assert sorted(callers["build-dist"]) == sorted(
        (w, j) for w, j, _ in BUILD_DIST_CALLERS
    )
    assert sorted(callers["check-viewer-dist"]) == sorted(
        (w, VIEWER_JOB) for w, _, _ in BUILD_DIST_CALLERS
    )


def test_release_checks_the_viewer_bundle_with_the_tags_own_steps() -> None:
    """A recovery run can build a tag from before the check (see the design doc)."""
    jobs = _load(".github/workflows/release.yml")["jobs"]
    viewer = jobs[VIEWER_JOB]
    assert viewer["if"] == jobs["build"]["if"]
    checkout, _, check, report = viewer["steps"]
    assert (
        checkout["with"]["ref"] == "refs/tags/${{ needs.release-please.outputs.tag }}"
    )
    assert "path" not in checkout["with"]
    # Skipped only when the tag has no check. A tag that has it also has a
    # build-dist that fails without the checked commit
    # (test_release_build_fails_unless_the_viewer_check_covered_its_commit).
    assert check["if"] == (
        "hashFiles('.github/actions/check-viewer-dist/action.yml') != ''"
    )
    assert (REPO / CHECK_VIEWER).is_file()
    assert report["if"] == "steps.check.conclusion == 'skipped'"
    assert "::notice::" in report["run"]
    for workflow in ("publish.yml", "release-pr-checks.yml", "publish-parity.yml"):
        steps = _load(f".github/workflows/{workflow}")["jobs"][VIEWER_JOB]["steps"]
        assert not any("if" in s for s in steps), workflow


def _run_workflow_step(
    step: dict[str, Any], cwd: Path, env: dict[str, str]
) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    """Run a workflow `run` step as the runner would; return it and its outputs."""
    assert "shell" not in step and not any("${{" in v for v in env.values())
    output = cwd.parent / "github-output"
    output.write_text("")
    result = subprocess.run(
        # The runner's command for a step with no `shell`.
        ["bash", "-e", "-c", step["run"]],
        cwd=cwd,
        env={**os.environ, **env, "GITHUB_OUTPUT": str(output)},
        capture_output=True,
        text=True,
    )
    return result, _parse_github_output(output.read_text())


# Answers `gh pr list` like gh: the newest --limit PRs (30 by default) that match,
# with only the --json fields, passed through --jq.
FAKE_PR_LIST = """\
import argparse, json, subprocess, sys

assert sys.argv[1:3] == ["pr", "list"]
parser = argparse.ArgumentParser()
for name in ("repo", "head", "base", "state", "json", "jq"):
    parser.add_argument(f"--{name}", required=True)
parser.add_argument("--limit", type=int, default=30)
args = parser.parse_args(sys.argv[3:])
query = [args.repo, args.head, args.base, args.state]
assert query == ["UKGovernmentBEIS/inspect_ai", "release-please--branches--main"] + [
    "main",
    "open",
], query
with open("../prs.json") as f:
    prs = json.load(f)[: args.limit]
fields = args.json.split(",")
prs = [{field: pr[field] for field in fields} for pr in prs]
subprocess.run(["jq", args.jq], input=json.dumps(prs), text=True, check=True)
"""


@pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in ("bash", "jq")),
    reason="needs bash and jq",
)
@pytest.mark.parametrize(
    "forks,expected",
    [
        ([], "false"),
        ([True], "false"),
        ([False], "true"),
        ([True] * 30 + [False], "true"),
    ],
    ids=["none", "fork", "same-repo", "same-repo-past-default-limit"],
)
def test_only_this_repositorys_release_pr_is_found(
    tmp_path: Path, forks: list[bool], expected: str
) -> None:
    prs = [{"number": n, "isCrossRepository": fork} for n, fork in enumerate(forks)]
    (tmp_path / "prs.json").write_text(json.dumps(prs))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(f"#!{sys.executable}\n{FAKE_PR_LIST}")
    gh.chmod(0o755)
    cwd = tmp_path / "work"
    cwd.mkdir()
    steps = _load(".github/workflows/release.yml")["jobs"]["release-please"]["steps"]
    step = next(s for s in steps if s.get("id") == "pr")

    result, outputs = _run_workflow_step(
        step,
        cwd,
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_REPOSITORY": GH_REPO,
            "RELEASE_BRANCH": BRANCH,
        },
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert outputs == {"open": expected}


@needs_viewer_tools
@pytest.mark.parametrize("tag", ["where the viewer job read it", "moved", "not read"])
def test_release_builds_only_the_commit_the_viewer_job_read_the_tag_at(
    tmp_path: Path, tag: str
) -> None:
    """Both jobs check the tag out by name, and a tag can be moved in between.

    The workflow compares the commits itself: build-dist comes from the tag,
    and at a commit from before the viewer check it does not compare them.
    """
    jobs = _load(".github/workflows/release.yml")["jobs"]
    viewer, build = jobs[VIEWER_JOB], jobs["build"]

    # The viewer job records the commit in a step of the workflow, right
    # after the checkout: before any step from the tag, and whether or not
    # the tag has the check.
    record = viewer["steps"][1]
    assert viewer["steps"][0]["uses"].startswith("actions/checkout@")
    assert "if" not in record and "uses" not in record
    assert viewer["outputs"]["tag-commit"] == "${{ steps.tag.outputs.commit }}"
    assert record["id"] == "tag"

    # The build job compares in a step of the workflow, before build-dist.
    steps = build["steps"]
    check = steps[_step_index(steps, "Check release tag")]
    assert steps.index(check) < _step_index(steps, "./.github/actions/build-dist")
    assert "if" not in check
    assert check["env"] == {
        "TAG": "${{ needs.release-please.outputs.tag }}",
        "VIEWER_TAG_COMMIT": "${{ needs.viewer.outputs.tag-commit }}",
    }

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _write_files(repo, {"pyproject.toml": "[project]\n"})
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "before the viewer check")
    _write_files(repo, {"pyproject.toml": "[project]\nname = 'release'\n"})
    _git(repo, "commit", "-qam", "release")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    result, outputs = _run_workflow_step(record, repo, {})
    assert result.returncode == 0, result.stdout + result.stderr
    assert outputs == {"commit": _git(repo, "rev-parse", "HEAD")}

    read_at = outputs["commit"]
    if tag == "moved":
        # To an earlier commit on main, which passes the ancestry check.
        _git(repo, "checkout", "-q", "HEAD~1")
    elif tag == "not read":
        read_at = ""
    # The later jobs take the commit from this step's output.
    assert build["outputs"]["commit"] == "${{ steps.tag.outputs.commit }}"
    assert check["id"] == "tag"
    result, outputs = _run_workflow_step(
        check, repo, {"TAG": "1.2.3", "VIEWER_TAG_COMMIT": read_at}
    )
    if tag == "where the viewer job read it":
        assert result.returncode == 0, result.stdout + result.stderr
        assert outputs == {"commit": read_at}
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        assert "::error::Tag 1.2.3 is at" in result.stdout
        assert f"read it at '{read_at}'" in result.stdout
        assert outputs == {}


def test_jobs_after_the_build_use_the_commit_it_checked() -> None:
    """The PyPI release script and the npm build use the build job's commit.

    publish-pypi checks out the build job's commit, and runs publish-dist from
    the run's own commit (test_release_publishes_with_this_runs_publish_steps).
    No later job checks out the tag; announce and docs still read it by name.
    """
    jobs = _load(".github/workflows/release.yml")["jobs"]
    commit = "${{ needs.build.outputs.commit }}"
    for name, job in jobs.items():
        if name not in (VIEWER_JOB, "build"):
            assert "refs/tags/" not in json.dumps(job), name

    checkouts = [
        s
        for s in jobs["publish-pypi"]["steps"]
        if s.get("uses", "").startswith("actions/checkout@")
    ]
    assert [c["with"].get("ref") for c in checkouts] == [commit, None]
    assert "path" not in checkouts[0]["with"]
    assert jobs["publish-npm"]["with"]["commit"] == commit


@needs_bash
@pytest.mark.parametrize(
    "commit,ok", [("a" * 40, True), ("", False), ("1.2.3", False), ("main", False)]
)
def test_publish_refuses_to_check_out_anything_but_the_build_commit(
    tmp_path: Path, commit: str, ok: bool
) -> None:
    """An empty ref would make the checkout take the run's own commit."""
    steps = _load(".github/workflows/release.yml")["jobs"]["publish-pypi"]["steps"]
    check = steps[0]
    assert check["name"] == "Check the release commit"
    assert "if" not in check
    assert steps[1]["uses"].startswith("actions/checkout@")
    assert check["env"] == {"COMMIT": "${{ needs.build.outputs.commit }}"}
    cwd = tmp_path / "work"
    cwd.mkdir()
    result, _ = _run_workflow_step(check, cwd, {"COMMIT": commit})
    assert (result.returncode == 0) is ok, result.stdout + result.stderr
    if not ok:
        assert "::error::No release commit from the build job" in result.stdout


@pytest.mark.parametrize("workflow", ["publish.yml", "release-pr-checks.yml"])
def test_jobs_on_the_event_revision_check_out_the_same_commit(workflow: str) -> None:
    """Without a `ref`, a checkout is of the run's own commit, which cannot move.

    The run's workflow and its build-dist come from that commit too, so these
    workflows need no comparison of their own before build-dist's.
    """
    for job in _load(f".github/workflows/{workflow}")["jobs"].values():
        for step in job.get("steps", []):
            if step.get("uses", "").startswith("actions/checkout@"):
                assert "ref" not in step.get("with", {})
                assert "repository" not in step.get("with", {})
            if ".github/actions/" in step.get("uses", ""):
                assert step["uses"].startswith("./.github/actions/")


def test_parity_jobs_rebuild_the_version_resolved_before_the_viewer_check() -> None:
    jobs = _load(".github/workflows/publish-parity.yml")["jobs"]
    version = jobs["version"]
    assert "needs" not in version
    assert version["permissions"] == {}
    assert not any("uses" in s for s in version["steps"])
    assert version["outputs"] == {"version": "${{ steps.version.outputs.version }}"}
    ref = "refs/tags/${{ needs.version.outputs.version }}"
    for name in (VIEWER_JOB, "parity"):
        assert "version" in jobs[name]["needs"]
        assert (
            _source_checkout(jobs[name]["steps"], "release-source")["with"]["ref"]
            == ref
        )


def test_dist_validation_keeps_its_check_and_shares_the_comparison() -> None:
    workflow = _load(".github/workflows/log_viewer.yml")
    assert workflow[True] == {
        "push": {"branches": ["main"]},
        "pull_request": {"branches": ["*"]},
    }
    # The status check's name is the job id: the job has no `name`.
    job = workflow["jobs"]["dist-validation"]
    assert "name" not in job and "strategy" not in job and "if" not in job
    steps = job["steps"]
    names = [s.get("name") for s in steps]
    assert names[-2:] == ["Build", "Check dist is up-to-date"]
    # The viewer is built in the submodule, and compared by the script the
    # release build uses.
    assert steps[-2]["working-directory"] == VIEWER_SUBMODULE
    assert steps[-2]["run"] == "pnpm --filter @meridianlabs/log-viewer build"
    assert steps[-1]["run"] == (
        f"bash {VIEWER_SCRIPT.relative_to(REPO)} check "
        f"{VIEWER_SUBMODULE}/apps/inspect/dist"
    )
    assert steps[-1]["if"] == steps[-2]["if"]


# ---------------------------------------------------------------------------
# Release Please configuration
# ---------------------------------------------------------------------------

# meridianlabs-ai/inspect_scout's changelog-sections.
CHANGELOG_SECTIONS = [
    {"type": "security", "section": "Security"},
    {"type": "feat", "section": "Features"},
    {"type": "fix", "section": "Bug Fixes"},
    {"type": "perf", "section": "Performance Improvements"},
    {"type": "revert", "section": "Reverts"},
    {"type": "refactor", "section": "Code Refactoring", "hidden": True},
    {"type": "docs", "section": "Documentation", "hidden": True},
    {"type": "chore", "section": "Miscellaneous", "hidden": True},
    {"type": "build", "section": "Build System", "hidden": True},
    {"type": "ci", "section": "Continuous Integration", "hidden": True},
    {"type": "test", "section": "Tests", "hidden": True},
    {"type": "style", "section": "Styles", "hidden": True},
]


def test_release_please_config_invariants() -> None:
    config = json.loads((REPO / ".release-please-config.json").read_text())
    manifest = json.loads((REPO / ".release-please-manifest.json").read_text())
    package = config["packages"]["."]

    assert config["release-type"] == "python"
    # Bare tags; release-please ignores these two at the top level.
    assert package["include-v-in-tag"] is False
    assert package["include-component-in-tag"] is False
    # Every release is a patch, breaking changes included; a minor or major
    # release is set with a temporary release-as.
    assert package["versioning"] == "always-bump-patch"
    # Inert under always-bump-patch; kept so switching back to default
    # versioning restores the 0.x behavior.
    assert package["bump-minor-pre-major"] is True
    assert package["bump-patch-for-minor-pre-major"] is True
    # Release Please writes CHANGELOG.md.
    assert "skip-changelog" not in package and "skip-changelog" not in config
    assert package["changelog-sections"] == CHANGELOG_SECTIONS
    # package-name or component would change the release branch name from
    # release-please--branches--main, which the workflows refer to.
    assert "package-name" not in package and "component" not in package

    assert list(manifest) == ["."]
    assert re.fullmatch(r"\d+\.\d+\.\d+", manifest["."])


def test_changelog_md_starts_with_the_title_and_a_release_section() -> None:
    """Release Please inserts each release's section after the `# Changelog` line."""
    lines = (REPO / "CHANGELOG.md").read_text(encoding="utf-8").splitlines()
    assert lines[0] == "# Changelog"
    first_section = next(line for line in lines[1:] if line.strip())
    # Not necessarily the manifest version: a break-glass release adds none.
    assert re.match(r"## \[?\d+\.\d+\.\d+\b", first_section)


def test_release_workflow_passes_no_release_type() -> None:
    """A release-type input puts the action in simple mode, ignoring the config."""
    workflow = (REPO / ".github" / "workflows" / "release.yml").read_text()
    assert "release-type:" not in workflow
    assert "config-file: .release-please-config.json" in workflow
