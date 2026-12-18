"""Contracts shared between the sandbox-tools CI gate and the release wizard.

`slow-tool-tests-release` in build.yml and `scripts/release-sandbox-tools.sh`
each carry a `BUILD_INPUTS` array. The gate uses it to reject published bytes
whose source differs from the PR; the wizard uses the same comparison to decide
when an earlier build can be reused instead of rebuilt. If the two drift, the
wizard could reuse bytes the gate then rejects, burning a version. They must be
identical.

A second test covers the wizard's `require_main_merged` guard. It computes the
PR's merge with main locally (`git merge-tree`) and stops the release when that
merge would change the build inputs away from HEAD, since the gate runs on the
same merge and would reject a build that lacks those changes.
"""

import hashlib
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

import pytest
import yaml

REPO = Path(__file__).parents[1]
WIZARD = REPO / "scripts" / "release-sandbox-tools.sh"
WORKFLOWS = REPO / ".github" / "workflows"
PUBLISH_WORKFLOW = WORKFLOWS / "sandbox-tools-publish.yml"

# A file inside the build inputs, and one outside them (the excluded tests dir).
BUILD_INPUT = "src/inspect_ai/tool/_sandbox_tools_utils/sandbox.py"
NON_BUILD_INPUT = "src/inspect_sandbox_tools/tests/x.py"

# Isolate git from the developer's global/system config so these tests don't
# pick up signing, hooks, or an ambient identity. Signing is also disabled with
# a local `commit.gpgsign false` in _init_repo for safety.
GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _build_inputs(text: str) -> list[str]:
    matches = re.findall(r"BUILD_INPUTS=\(\n(.*?)\n[ \t]*\)", text, re.S)
    assert len(matches) == 1, f"expected one BUILD_INPUTS array, found {len(matches)}"
    items = []
    for line in matches[0].splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            items.append(line.strip('"').strip("'"))
    return items


def test_build_inputs_match_between_gate_and_wizard() -> None:
    gate = _build_inputs((REPO / ".github" / "workflows" / "build.yml").read_text())
    wizard = _build_inputs(WIZARD.read_text())
    assert gate, "no BUILD_INPUTS entries parsed"
    assert gate == wizard


def _require_main_merged_fn(text: str) -> str:
    match = re.search(r"\nrequire_main_merged\(\) \{\n.*?\n\}\n", text, re.S)
    assert match, "require_main_merged function not found in the wizard"
    return match.group(0)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=GIT_ENV,
    ).stdout.strip()


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "commit.gpgsign", "false")


def _write(repo: Path, rel: str, content: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _run_require_main_merged(repo: Path, main: str) -> subprocess.CompletedProcess[str]:
    build_inputs = _build_inputs(WIZARD.read_text())
    array = "\n".join(f"  {shlex.quote(item)}" for item in build_inputs)
    script = (
        "set -euo pipefail\n"
        'warn() { printf "%s\\n" "$1" >&2; }\n'
        f"BUILD_INPUTS=(\n{array}\n)\n"
        f"{_require_main_merged_fn(WIZARD.read_text())}\n"
        f"require_main_merged {shlex.quote(main)}\n"
    )
    return subprocess.run(
        ["bash", "-c", script], cwd=repo, capture_output=True, text=True, env=GIT_ENV
    )


def _base_repo(repo: Path) -> tuple[str, str]:
    """Repo with one commit touching a build input and a non-build-input file.

    Returns the current branch name and the base commit SHA.
    """
    _init_repo(repo)
    _write(repo, BUILD_INPUT, "v0\n")
    _write(repo, NON_BUILD_INPUT, "t0\n")
    base = _commit(repo, "base")
    return _git(repo, "rev-parse", "--abbrev-ref", "HEAD"), base


def _main_side(repo: Path, branch: str, rel: str, content: str) -> str:
    """Commit a change to `rel` on a detached main line, then return to `branch`.

    Leaves HEAD back on `branch` at its original commit and returns main's SHA.
    """
    _git(repo, "checkout", "-q", "--detach")
    _write(repo, rel, content)
    main = _commit(repo, f"main: {rel}")
    _git(repo, "checkout", "-q", branch)
    return main


def test_require_main_merged_passes_when_main_changed_non_build_input(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "non_build"
    branch, _ = _base_repo(repo)
    main = _main_side(repo, branch, NON_BUILD_INPUT, "t1\n")
    result = _run_require_main_merged(repo, main)
    assert result.returncode == 0, result.stderr


def test_require_main_merged_fails_when_main_changed_build_input(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "build"
    branch, _ = _base_repo(repo)
    main = _main_side(repo, branch, BUILD_INPUT, "v1\n")
    result = _run_require_main_merged(repo, main)
    assert result.returncode == 1
    assert "merging main changes the build inputs" in result.stderr


def test_require_main_merged_passes_after_merging_main(tmp_path: Path) -> None:
    repo = tmp_path / "merged"
    branch, _ = _base_repo(repo)
    main = _main_side(repo, branch, BUILD_INPUT, "v1\n")
    # The PR branch does its own work, then merges main in.
    _write(repo, NON_BUILD_INPUT, "branch\n")
    _commit(repo, "branch work")
    _git(repo, "merge", "-q", "--no-edit", main)
    result = _run_require_main_merged(repo, main)
    assert result.returncode == 0, result.stderr


def test_require_main_merged_passes_when_branch_cherry_picked_main(
    tmp_path: Path,
) -> None:
    # The branch carries main's build-input change as an independent commit
    # (identical content). The three-dot diff would falsely block this; the
    # merge comparison sees the build inputs already equal.
    repo = tmp_path / "cherry"
    branch, _ = _base_repo(repo)
    main = _main_side(repo, branch, BUILD_INPUT, "v1\n")
    _git(repo, "cherry-pick", main)
    result = _run_require_main_merged(repo, main)
    assert result.returncode == 0, result.stderr


def test_require_main_merged_fails_when_branch_conflicts_with_main(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "conflict"
    branch, _ = _base_repo(repo)
    main = _main_side(repo, branch, BUILD_INPUT, "main-side\n")
    _write(repo, BUILD_INPUT, "branch-side\n")
    _commit(repo, "branch: sandbox.py")
    result = _run_require_main_merged(repo, main)
    assert result.returncode == 1
    assert "conflicts with main" in result.stderr


# ──────────────────────────────────────────────────────────────────────────
# The sandbox-tools-publish.yml workflow: the only credentialed uploader.
# ──────────────────────────────────────────────────────────────────────────

CHECK_PERMISSIONS = {
    "actions": "read",
    "attestations": "read",
    "contents": "read",
    "pull-requests": "read",
}
PUBLISH_PERMISSIONS = {
    "id-token": "write",
    "actions": "read",
    "contents": "read",
}


def _job_steps(config: dict[str, Any], job: str) -> list[dict[str, Any]]:
    return config["jobs"][job].get("steps") or []


def _uses_aws_credentials(step: dict[str, Any]) -> bool:
    action = step.get("uses", "").split("@")[0]
    inputs = step.get("with") or {}
    return (
        action == "aws-actions/configure-aws-credentials" or "role-to-assume" in inputs
    )


def test_only_publish_job_assumes_an_aws_role() -> None:
    """configure-aws-credentials / role-to-assume appears in exactly one job."""
    found: set[tuple[str, str]] = set()
    for workflow in sorted(WORKFLOWS.glob("*.yml")):
        config = yaml.safe_load(workflow.read_text())
        for job in config.get("jobs", {}):
            for step in _job_steps(config, job):
                if _uses_aws_credentials(step):
                    found.add((workflow.name, job))
    assert found == {("sandbox-tools-publish.yml", "publish")}


def test_publish_workflow_is_locked_down() -> None:
    config = yaml.safe_load(PUBLISH_WORKFLOW.read_text())
    # Top-level permissions empty; each job grants only what it needs.
    assert config["permissions"] == {}
    check = config["jobs"]["check"]
    assert check["permissions"] == CHECK_PERMISSIONS
    # The checks finish before anyone is asked to approve.
    assert "environment" not in check
    publish = config["jobs"]["publish"]
    assert publish["permissions"] == PUBLISH_PERMISSIONS
    assert publish["environment"] == "sandbox-tools-release"
    assert publish["needs"] == "check"
    # Concurrency serializes publishes and never cancels one mid-upload.
    assert config["concurrency"]["group"] == "sandbox-tools-publish"
    assert config["concurrency"]["cancel-in-progress"] is False


@pytest.mark.parametrize("job", ["check", "publish"])
def test_publish_jobs_install_nothing_and_restore_no_cache(job: str) -> None:
    config = yaml.safe_load(PUBLISH_WORKFLOW.read_text())
    toolchain = {
        "actions/setup-python",
        "astral-sh/setup-uv",
        "actions/setup-node",
        "actions/cache",
        "actions/cache/restore",
    }
    for step in _job_steps(config, job):
        action = step.get("uses", "").split("@")[0]
        assert action not in toolchain, f"{job} must not use {action}"
        run = step.get("run", "")
        assert "pip install" not in run
        assert not re.search(r"\buv\b", run)
        assert not re.search(r"\bnpm\b", run)


def test_wizard_publish_title_matches_workflow_run_name() -> None:
    run_name = yaml.safe_load(PUBLISH_WORKFLOW.read_text())["run-name"]
    run_name = run_name.replace("${{ inputs.version }}", "9").replace(
        "${{ inputs.run_id }}", "123"
    )
    match = re.search(
        r'displayTitle == \\"(Publish sandbox tools[^\\"]*)\\"', WIZARD.read_text()
    )
    assert match, "publish run-name match not found in the wizard"
    title = match.group(1).replace("$2", "9").replace("$1", "123")
    assert title == run_name


# ──────────────────────────────────────────────────────────────────────────
# upload_to_s3.py: skip matching objects, upload missing, abort on mismatch.
# ──────────────────────────────────────────────────────────────────────────

ARCH_VARIANTS = ["amd64", "amd64-musl", "arm64", "arm64-musl"]


def _make_binaries(tmp_path: Path, version: int) -> tuple[Path, dict[str, str]]:
    bindir = tmp_path / "binaries"
    bindir.mkdir()
    digests: dict[str, str] = {}
    for variant in ARCH_VARIANTS:
        name = f"inspect-sandbox-tools-{variant}-v{version}"
        data = f"bytes-of-{name}".encode()
        (bindir / name).write_bytes(data)
        digests[name] = hashlib.sha256(data).hexdigest()
    return bindir, digests


class _FakeS3:
    """A publicly readable bucket and `aws s3api put-object`, keyed by object name."""

    def __init__(self, published: dict[str, str]) -> None:
        self.published = dict(published)  # name -> digest; absent means not published
        self.puts: list[list[str]] = []
        self.sums_written: dict[str, str] | None = None

    def hash_obj(self, name: str) -> str | None:
        return self.published.get(name)

    def record_sums(self, entries: dict[str, str], path: Path | None = None) -> None:
        self.sums_written = dict(entries)

    def run(self, cmd: list[str], check: bool = False) -> subprocess.CompletedProcess:
        self.puts.append(cmd)
        key = cmd[cmd.index("--key") + 1]
        body = cmd[cmd.index("--body") + 1]
        self.published[key] = hashlib.sha256(Path(body).read_bytes()).hexdigest()
        return subprocess.CompletedProcess(cmd, 0)


def _setup_upload(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    version: int,
    make_published: Callable[[dict[str, str]], dict[str, str]],
) -> tuple[Any, _FakeS3, dict[str, str]]:
    from inspect_ai.tool._sandbox_tools_utils import upload_to_s3

    bindir, digests = _make_binaries(tmp_path, version)
    version_file = tmp_path / "sandbox_tools_version.txt"
    version_file.write_text(f"{version}\n")
    fake = _FakeS3(make_published(digests))
    monkeypatch.setattr(upload_to_s3, "BINARIES_DIR", bindir)
    monkeypatch.setattr(upload_to_s3, "VERSION_FILE", version_file)
    monkeypatch.setattr(upload_to_s3, "_sha256_of_s3_object", fake.hash_obj)
    # upload_to_s3 calls subprocess.run via this same module object.
    monkeypatch.setattr(subprocess, "run", fake.run)
    monkeypatch.setattr(upload_to_s3, "write_sha256sums", fake.record_sums)
    monkeypatch.setattr(sys, "argv", ["upload_to_s3.py", str(version)])
    return upload_to_s3, fake, digests


def test_upload_skips_matching_and_uploads_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    version = 36

    def make_published(digests: dict[str, str]) -> dict[str, str]:
        names = list(digests)
        # Two already published with matching bytes; the other two missing.
        return {names[0]: digests[names[0]], names[1]: digests[names[1]]}

    mod, fake, digests = _setup_upload(monkeypatch, tmp_path, version, make_published)
    mod.main()

    names = list(digests)
    uploaded = {cmd[cmd.index("--key") + 1] for cmd in fake.puts}
    assert uploaded == {names[2], names[3]}
    # The sums file gets all four local digests, including the skipped objects.
    assert fake.sums_written == digests
    for cmd in fake.puts:
        assert cmd[:3] == ["aws", "s3api", "put-object"]
        assert cmd[cmd.index("--bucket") + 1] == "inspect-sandbox-tools"
        assert cmd[cmd.index("--if-none-match") + 1] == "*"
        # Public read comes from the bucket policy, not an object ACL.
        assert "--acl" not in cmd


def test_upload_is_idempotent_when_all_match(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    version = 36
    mod, fake, digests = _setup_upload(
        monkeypatch, tmp_path, version, lambda d: dict(d)
    )
    mod.main()
    assert fake.puts == []
    # Even with nothing to upload, the sums file still gets all four local digests.
    assert fake.sums_written == digests


def test_upload_aborts_on_mismatch_without_uploading(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    version = 36

    def make_published(digests: dict[str, str]) -> dict[str, str]:
        names = list(digests)
        # Mismatch on the LAST filename, earlier ones missing (would be queued
        # for upload): proves every check runs before any upload happens.
        return {names[3]: "0" * 64}  # published with different bytes

    mod, fake, _ = _setup_upload(monkeypatch, tmp_path, version, make_published)
    with pytest.raises(SystemExit):
        mod.main()
    assert fake.puts == []


@pytest.mark.parametrize("all_published", [True, False])
def test_wizard_already_published_grep_matches_dry_run_output(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    all_published: bool,
) -> None:
    match = re.search(
        r'grep -q "(\^--dry-run: [^"]*)" <<<"\$PRECHECK"', WIZARD.read_text()
    )
    assert match, "already-published grep not found in the wizard"
    pattern = match.group(1)
    run_unpatched = subprocess.run

    mod, _, _ = _setup_upload(
        monkeypatch,
        tmp_path,
        36,
        (lambda d: dict(d)) if all_published else (lambda d: {}),
    )
    monkeypatch.setattr(sys, "argv", ["upload_to_s3.py", "36", "--dry-run"])
    mod.main()

    out = capsys.readouterr().out
    grep = run_unpatched(["grep", "-q", pattern], input=out, text=True)
    assert (grep.returncode == 0) == all_published
    # The wizard's real run prints this output too, so it must not call the
    # release a dry run or ask for a separate real upload.
    assert "Dry run:" not in out
    assert "real upload" not in out
    if not all_published:
        assert "do not commit SHA256SUMS until they are" in out


# ──────────────────────────────────────────────────────────────────────────
# upload_to_s3.py --check-no-overwrite: the probe of the role's IAM condition.
# ──────────────────────────────────────────────────────────────────────────

_S3_ERROR = "\nAn error occurred ({}) when calling the PutObject operation: x\n"


def _probe_results(
    monkeypatch: pytest.MonkeyPatch, outcomes: list[str]
) -> list[list[str]]:
    """Answer each probe put with the next outcome ("ok" or an S3 error code)."""
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        calls.append(cmd)
        outcome = outcomes[len(calls) - 1]
        if outcome == "ok":
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 254, "", _S3_ERROR.format(outcome))

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


@pytest.mark.parametrize("seed", ["ok", "PreconditionFailed"])
def test_no_overwrite_check_passes(monkeypatch: pytest.MonkeyPatch, seed: str) -> None:
    from inspect_ai.tool._sandbox_tools_utils import upload_to_s3

    calls = _probe_results(monkeypatch, [seed, "AccessDenied", "PreconditionFailed"])
    upload_to_s3._check_no_overwrite()
    assert [cmd[cmd.index("--key") + 1] for cmd in calls] == [
        "inspect-sandbox-tools-no-overwrite-probe"
    ] * 3
    assert ["--if-none-match" in cmd for cmd in calls] == [True, False, True]
    # The probe sets no ACL.
    assert all("--acl" not in cmd for cmd in calls)


@pytest.mark.parametrize(
    "outcomes",
    [
        # The condition is missing: the put without If-None-Match overwrote.
        ["PreconditionFailed", "ok"],
        # S3 ignored If-None-Match on an existing key.
        ["PreconditionFailed", "AccessDenied", "ok"],
        # No permission at all, or another error.
        ["AccessDenied"],
        ["ok", "PreconditionFailed"],
        ["PreconditionFailed", "AccessDenied", "AccessDenied"],
        ["InternalError"],
    ],
)
def test_no_overwrite_check_fails(
    monkeypatch: pytest.MonkeyPatch, outcomes: list[str]
) -> None:
    from inspect_ai.tool._sandbox_tools_utils import upload_to_s3

    calls = _probe_results(monkeypatch, outcomes)
    with pytest.raises(SystemExit):
        upload_to_s3._check_no_overwrite()
    # It stops at the first unexpected result.
    assert len(calls) == len(outcomes)


def test_upload_runs_no_overwrite_check_before_any_upload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mod, fake, _ = _setup_upload(monkeypatch, tmp_path, 36, lambda d: {})
    puts_at_check: list[int] = []
    monkeypatch.setattr(
        mod, "_check_no_overwrite", lambda: puts_at_check.append(len(fake.puts))
    )
    monkeypatch.setattr(sys, "argv", ["upload_to_s3.py", "36", "--check-no-overwrite"])
    mod.main()
    assert puts_at_check == [0]
    assert len(fake.puts) == 4


def test_upload_runs_no_overwrite_check_when_nothing_to_upload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mod, fake, _ = _setup_upload(monkeypatch, tmp_path, 36, lambda d: dict(d))
    checks: list[None] = []
    monkeypatch.setattr(mod, "_check_no_overwrite", lambda: checks.append(None))
    monkeypatch.setattr(sys, "argv", ["upload_to_s3.py", "36", "--check-no-overwrite"])
    mod.main()
    assert len(checks) == 1
    assert fake.puts == []


def test_upload_rejects_no_overwrite_check_with_dry_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mod, fake, _ = _setup_upload(monkeypatch, tmp_path, 36, lambda d: {})
    monkeypatch.setattr(mod, "_check_no_overwrite", lambda: pytest.fail("probed"))
    monkeypatch.setattr(
        sys, "argv", ["upload_to_s3.py", "36", "--dry-run", "--check-no-overwrite"]
    )
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 2
    assert fake.sums_written is None


def test_upload_without_flag_skips_no_overwrite_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mod, fake, _ = _setup_upload(monkeypatch, tmp_path, 36, lambda d: {})
    monkeypatch.setattr(mod, "_check_no_overwrite", lambda: pytest.fail("probed"))
    mod.main()
    assert len(fake.puts) == 4


def test_publish_workflow_checks_no_overwrite_with_the_environment_role() -> None:
    steps = _job_steps(yaml.safe_load(PUBLISH_WORKFLOW.read_text()), "publish")
    [aws] = [step for step in steps if _uses_aws_credentials(step)]
    assert aws["with"]["role-to-assume"] == "${{ vars.SANDBOX_TOOLS_AWS_ROLE_ARN }}"
    assert steps[-1]["run"].endswith('upload_to_s3.py "$VERSION" --check-no-overwrite')


def test_publish_workflow_verifies_in_check_and_matches_digests_before_the_role() -> (
    None
):
    config = yaml.safe_load(PUBLISH_WORKFLOW.read_text())
    check_names = [step.get("name") for step in _job_steps(config, "check")]
    assert "Verify attestations" in check_names
    assert config["jobs"]["check"]["outputs"]["sha256sums"]
    steps = _job_steps(config, "publish")
    names = [step.get("name") for step in steps]
    aws = next(i for i, step in enumerate(steps) if _uses_aws_credentials(step))
    match = names.index("Match the digests check verified")
    assert match < aws
    assert "needs.check.outputs.sha256sums" in steps[match]["env"]["SHA256SUMS"]
    assert "sha256sum --strict --check" in steps[match]["run"]


def test_publish_checkout_is_the_default_ref_never_the_built_commit() -> None:
    steps = _job_steps(yaml.safe_load(PUBLISH_WORKFLOW.read_text()), "publish")
    [checkout] = [
        step for step in steps if step.get("uses", "").startswith("actions/checkout@")
    ]
    assert "ref" not in (checkout.get("with") or {})


def test_publish_requires_exactly_four_digests_from_check() -> None:
    steps = _job_steps(yaml.safe_load(PUBLISH_WORKFLOW.read_text()), "publish")
    [match] = [
        step for step in steps if step.get("name") == "Match the digests check verified"
    ]
    assert '[[ $(grep -c . <<<"$SHA256SUMS") == 4 ]]' in match["run"]


def test_check_summary_survives_a_failed_pr_lookup() -> None:
    steps = _job_steps(yaml.safe_load(PUBLISH_WORKFLOW.read_text()), "check")
    [summary] = [step for step in steps if step.get("name") == "Write the job summary"]
    assert '|| prs="(lookup failed)"' in summary["run"]


def _wizard_fn(name: str) -> str:
    match = re.search(rf"\n{name}\(\) \{{\n.*?\n\}}\n", WIZARD.read_text(), re.S)
    assert match, f"{name} function not found in the wizard"
    return match.group(0)


def _fake_gh(tmp_path: Path, body: str) -> dict[str, str]:
    """An environment whose PATH starts with a `gh` stub running `body`."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text(f"#!/usr/bin/env bash\n{body}\n")
    gh.chmod(0o755)
    return {**GIT_ENV, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}


@pytest.mark.parametrize("exit_status", [0, 1])
def test_auto_watch_run_is_quiet_and_keeps_exit_status(
    tmp_path: Path, exit_status: int
) -> None:
    calls = tmp_path / "calls"
    # `gh run watch` floods stdout; `gh run view` prints the status or jobs.
    env = _fake_gh(
        tmp_path,
        f'printf "%s\\n" "$*" >> {shlex.quote(str(calls))}\n'
        'if [[ "$2" == watch ]]; then\n'
        '  for i in $(seq 500); do echo "refresh $i"; done\n'
        f"  exit {exit_status}\n"
        "fi\n"
        'if [[ "$*" == *--json* ]]; then echo FINAL-STATUS; else echo JOBS-SUMMARY; fi',
    )
    script = (
        "set -euo pipefail\n"
        'note() { printf "%s\\n" "$1"; }\n'
        "AUTO=1\nUPSTREAM_REPO=o/r\n"
        f"{_wizard_fn('watch_run')}\n"
        "watch_run 7\n"
    )
    result = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, env=env
    )
    assert result.returncode == exit_status
    assert "refresh" not in result.stdout
    assert "FINAL-STATUS" in result.stdout
    # A failed run also shows its jobs, so the log names the job that failed.
    assert ("JOBS-SUMMARY" in result.stdout) == (exit_status != 0)
    watch = calls.read_text().splitlines()[0].split()
    assert watch[:3] == ["run", "watch", "7"]
    assert "--exit-status" in watch
    assert watch[watch.index("--interval") + 1] == "30"


def test_wizard_stops_when_no_pr_has_the_branch_as_head(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write(repo, "README", "x\n")
    _commit(repo, "base")
    _git(repo, "checkout", "-q", "-b", "feature-orca-suffix")
    # `gh pr list --head` matches no PR, so its jq prints three empty fields.
    env = _fake_gh(tmp_path, 'if [[ "$1" == pr ]]; then echo "  "; fi')
    result = subprocess.run(
        ["bash", str(WIZARD), "--auto"],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 1
    assert "No open PR in UKGovernmentBEIS/inspect_ai has the head branch" in (
        result.stdout
    )
    assert "'feature-orca-suffix'" in result.stdout
