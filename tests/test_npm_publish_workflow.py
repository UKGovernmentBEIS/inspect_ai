"""Tests for .github/workflows/npm-publish.yml.

The build job selects the viewer package with ``pnpm --filter``. A filter
that matches no workspace package makes pnpm print "No projects matched the
filters" and exit 0, which turned the quality checks and the prerelease
library build into silent no-ops. These tests resolve every filter against
the ts-mono workspace, require ``--fail-if-no-match``, and check that the
gitignored CSS-module typings are generated before ``check-all`` runs tsc.

They also check the build/publish split: only the publish job holds the
publishing id-token, and it runs nothing from the repository.
"""

import io
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
from typing import Any, NamedTuple

import pytest
import yaml

REPO = pathlib.Path(__file__).parents[1]
WORKFLOW = REPO / ".github" / "workflows" / "npm-publish.yml"
TS_MONO = REPO / "src" / "inspect_ai" / "_view" / "ts-mono"

_submodule_missing = not (TS_MONO / "pnpm-workspace.yaml").exists()


def job(name: str) -> dict[str, Any]:
    workflow = yaml.safe_load(WORKFLOW.read_text())
    config: dict[str, Any] = workflow["jobs"][name]
    return config


def job_steps(name: str) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = job(name)["steps"]
    return steps


def pnpm_commands() -> list[list[str]]:
    """Every ``pnpm ...`` command line in the build job's run scripts, tokenized."""
    commands = []
    for step in job_steps("build"):
        for line in step.get("run", "").splitlines():
            if line.strip().startswith("pnpm "):
                commands.append(shlex.split(line))
    return commands


def filter_selectors(command: list[str]) -> list[str]:
    """Package names selected by ``--filter`` in a pnpm command line.

    Strips the ``...`` dependency and ``^`` exclusion markers so that
    ``pkg...`` and ``^pkg`` resolve to ``pkg``.
    """
    selectors = []
    for i, token in enumerate(command):
        if token == "--filter" and i + 1 < len(command):
            selectors.append(command[i + 1])
        elif token.startswith("--filter="):
            selectors.append(token.removeprefix("--filter="))
    return [s.strip("^").removesuffix("...").removeprefix("...") for s in selectors]


def filtered_commands() -> list[list[str]]:
    commands = [c for c in pnpm_commands() if filter_selectors(c)]
    assert commands, "expected the build job to filter pnpm to the viewer package"
    return commands


def workspace_package_names() -> set[str]:
    globs = yaml.safe_load((TS_MONO / "pnpm-workspace.yaml").read_text())["packages"]
    return {
        json.loads(pkg.read_text())["name"]
        for pattern in globs
        for pkg in TS_MONO.glob(f"{pattern}/package.json")
    }


@pytest.mark.skipif(_submodule_missing, reason="ts-mono submodule not initialized")
def test_filters_name_a_workspace_package() -> None:
    names = workspace_package_names()
    for command in filtered_commands():
        for selector in filter_selectors(command):
            assert selector in names, (
                f"{shlex.join(command)!r} filters on {selector!r}, which is not "
                f"a ts-mono workspace package; pnpm would silently run nothing"
            )


def test_filters_fail_if_no_match() -> None:
    for command in filtered_commands():
        assert "--fail-if-no-match" in command, (
            f"{shlex.join(command)!r} must fail loudly if its filter matches "
            f"no package instead of exiting 0 having run nothing"
        )


def test_css_typings_generated_before_checks() -> None:
    steps = job_steps("build")
    checks = [i for i, s in enumerate(steps) if "check-all" in s.get("run", "")]
    assert len(checks) == 1, "expected exactly one step running check-all"
    generated = [i for i, s in enumerate(steps) if "generate:css" in s.get("run", "")]
    assert generated and generated[0] < checks[0], (
        "check-all runs tsc outside turbo, so the gitignored *.module.css.d.ts "
        "typings must be generated in an earlier step"
    )


def npm_upgrade_spec(job_name: str) -> str:
    upgrade = next(s for s in job_steps(job_name) if "npm-upgrade" in s.get("run", ""))
    (install,) = [
        shlex.split(line)
        for line in upgrade["run"].splitlines()
        if line.strip().startswith("npm install")
    ]
    assert "--ignore-scripts" in install
    (spec,) = [token for token in install if token.startswith("npm@")]
    return spec


def test_npm_upgrade_is_pinned_without_install_scripts() -> None:
    # The publish job holds the npm publishing id-token, so the npm it runs
    # must not float or run install scripts. The build job's dry-run uses the
    # same npm, so it applies the same publish checks.
    spec = npm_upgrade_spec("publish")
    assert re.fullmatch(r"npm@\d+\.\d+\.\d+", spec), spec
    assert npm_upgrade_spec("build") == spec


def test_only_the_publish_job_holds_the_id_token() -> None:
    build = job("build")
    assert build["permissions"] == {"contents": "read"}
    assert "environment" not in build

    publish = job("publish")
    assert publish["needs"] == "build"
    assert publish["permissions"]["id-token"] == "write"
    assert publish["environment"] == "npm"


def test_publish_job_runs_nothing_from_the_repository() -> None:
    steps = job_steps("publish")
    actions = [s["uses"].split("@")[0] for s in steps if "uses" in s]
    assert actions == ["actions/setup-node", "actions/download-artifact"]
    for step in steps:
        assert "pnpm" not in step.get("run", "")
    publish = next(s for s in steps if s.get("name") == "Publish to NPM")
    assert 'npm publish "$TARBALL" --ignore-scripts' in publish["run"]
    assert publish["env"]["TARBALL"] == "${{ steps.package.outputs.tarball }}"


def test_called_build_checks_out_the_commit_it_is_passed() -> None:
    """release.yml passes the commit its build job checked; no checkout takes the tag."""
    workflow = yaml.safe_load(WORKFLOW.read_text())
    call_inputs = workflow[True]["workflow_call"]["inputs"]
    assert call_inputs["commit"]["required"] is True
    checkouts = [
        step
        for steps in (job_steps("build"), job_steps("publish"))
        for step in steps
        if step.get("uses", "").startswith("actions/checkout@")
    ]
    assert [c["with"]["ref"] for c in checkouts] == ["${{ inputs.commit }}"]
    assert "inputs.tag" not in json.dumps(checkouts)

    release = yaml.safe_load((REPO / ".github/workflows/release.yml").read_text())
    call = release["jobs"]["publish-npm"]
    assert call["uses"] == "./.github/workflows/npm-publish.yml"
    assert call["with"]["commit"] == "${{ needs.build.outputs.commit }}"


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize(
    "commit,ok", [("a" * 40, True), ("", False), ("1.2.3", False), ("main", False)]
)
def test_called_build_refuses_anything_but_a_commit(
    tmp_path: pathlib.Path, commit: str, ok: bool
) -> None:
    steps = job_steps("build")
    check = next(s for s in steps if s.get("name") == "Check the release commit")
    # Before the checkout, and only when called: release events and
    # dispatches pass neither input.
    assert steps.index(check) < next(
        i for i, s in enumerate(steps) if s.get("name") == "Checkout"
    )
    assert check["if"] == "${{ inputs.tag || inputs.commit }}"
    assert check["env"] == {"COMMIT": "${{ inputs.commit }}"}
    result = subprocess.run(
        ["bash", "-e", "-c", check["run"]],
        cwd=tmp_path,
        env={**os.environ, "COMMIT": commit},
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) is ok, result.stdout + result.stderr
    if not ok:
        assert "::error::Called without the release commit" in result.stdout


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize("tag", ["0.3.298", ""])
def test_build_packs_the_version_it_is_passed(tmp_path: pathlib.Path, tag: str) -> None:
    """A call packs its release tag's version, whatever git describe answers."""
    step = next(
        s for s in job_steps("build") if s.get("name") == "Sync version from git tag"
    )
    assert step["env"] == {"TAG": "${{ inputs.tag }}"}
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    for tool in ("git", "npm"):
        fake = bin_dir / tool
        fake.write_text(
            f'#!/bin/bash\necho "{tool} $*" >> "{calls}"\n'
            + ("echo 0.3.297\n" if tool == "git" else "")
        )
        fake.chmod(0o755)
    result = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_WORKSPACE": str(tmp_path),
            "TAG": tag,
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    npm_calls = [c for c in calls.read_text().splitlines() if c.startswith("npm ")]
    expected = tag or "0.3.297"
    assert npm_calls == [f"npm version {expected} --no-git-tag-version"]
    assert any(
        c.startswith("git ") for c in calls.read_text().splitlines()
    ) is not bool(tag)


def test_build_runs_prepublish_before_packing() -> None:
    # Publishing a tarball runs no lifecycle scripts, so the build job must run
    # prepublishOnly itself.
    runs = [s.get("run", "") for s in job_steps("build")]
    prepublish = next(i for i, r in enumerate(runs) if "run prepublishOnly" in r)
    pack = next(i for i, r in enumerate(runs) if "npm pack" in r)
    assert prepublish < pack
    assert "--ignore-scripts" in runs[pack]


class PackageCheck(NamedTuple):
    returncode: int
    stdout: str
    outputs: dict[str, str]


def run_package_check(
    tmp_path: pathlib.Path,
    version: str,
    tag: str,
    prerelease: str = "",
    name: str = "@meridianlabs/log-viewer",
    tarballs: int = 1,
    manifest: dict[str, Any] | None = None,
    members: tuple[str, ...] = (),
    tarball_name: str = "pkg{i}.tgz",
    artifact: tuple[str, ...] = (),
    stubs: dict[str, str] | None = None,
) -> PackageCheck:
    """Run the publish job's "Check the package" script on packed tarballs.

    ``members`` names extra tarball members, and ``artifact`` extra entries
    in the downloaded artifact; both are files, or directories when ending
    in ``/``. ``tarball_name`` is formatted with the tarball's index ``i``.
    ``stubs`` maps command names to bash scripts put first on ``PATH``.
    """
    package = tmp_path / "package"
    package.mkdir()
    (package / "package.json").write_text(
        json.dumps({"name": name, "version": version, **(manifest or {})})
    )
    (tmp_path / "npm-package").mkdir(exist_ok=True)
    for i in range(tarballs):
        tarball = tmp_path / "npm-package" / tarball_name.format(i=i)
        with tarfile.open(tarball, "w:gz") as tar:
            tar.add(package, arcname="package")
            for member in members:
                info = tarfile.TarInfo(member)
                if member.endswith("/"):
                    info.type = tarfile.DIRTYPE
                    tar.addfile(info)
                else:
                    info.size = 2
                    tar.addfile(info, io.BytesIO(b"{}"))
    for entry in artifact:
        if entry.endswith("/"):
            (tmp_path / "npm-package" / entry).mkdir()
        else:
            (tmp_path / "npm-package" / entry).write_text("{}")
    output = tmp_path / "github_output"
    output.touch()
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    runner_temp = tmp_path / "runner_temp"
    runner_temp.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for command, body in (stubs or {}).items():
        (bin_dir / command).write_text(f"#!/bin/bash\n{body}")
        (bin_dir / command).chmod(0o755)

    script = next(s for s in job_steps("publish") if s.get("id") == "package")["run"]
    result = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=tmp_path,
        env={
            **os.environ,
            "TAG": tag,
            "PRERELEASE": prerelease,
            "GITHUB_OUTPUT": str(output),
            "TMPDIR": str(scratch),
            "RUNNER_TEMP": str(runner_temp),
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        },
        capture_output=True,
        text=True,
    )
    assert not any(scratch.iterdir()), "the check left temporary files behind"
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    return PackageCheck(result.returncode, result.stdout, outputs)


_no_package_check = sys.platform == "win32" or shutil.which("jq") is None


def tar_logger() -> str:
    """A ``tar`` stub that records its archive argument, then runs tar."""
    tar = shutil.which("tar")
    assert tar is not None
    return f'printf "%s\\0" "$2" >> "$PWD/tar.log"\nexec {shlex.quote(tar)} "$@"\n'


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell and jq")
@pytest.mark.parametrize("tarball_name", ["pkg{i}.tgz", ".pkg\n{i}.tgz"])
def test_package_check_hands_npm_an_absolute_tarball_path(
    tmp_path: pathlib.Path, tarball_name: str
) -> None:
    # npm reads a relative `dir/file.tgz` as a GitHub `user/repo` shorthand.
    check = run_package_check(
        tmp_path,
        "0.3.285",
        "0.3.285",
        manifest={"description": "Inspect log viewer"},
        members=("package/lib/", "package/lib/a.js"),
        tarball_name=tarball_name,
        stubs={"tar": tar_logger()},
    )
    assert check.returncode == 0, check.stdout
    tarball = pathlib.Path(check.outputs["tarball"])
    assert tarball.is_absolute()
    # A path the workflow chose, holding the checked artifact's bytes.
    assert tarball == tmp_path / "runner_temp" / "log-viewer.tgz"
    assert tarball.is_file() and not tarball.is_symlink()
    source = tmp_path / "npm-package" / tarball_name.format(i=0)
    assert tarball.read_bytes() == source.read_bytes()
    checked = (tmp_path / "tar.log").read_text().split("\0")[:-1]
    assert checked == [str(tarball)] * 2
    assert check.outputs["version"] == "0.3.285"


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell and jq")
@pytest.mark.parametrize(
    "tarball_name,artifact,error",
    [
        (
            "pkg{i}\n.tgz",
            ("pkg0/",),
            "Expected only the package tarball in the artifact, found 2 entries",
        ),
        (
            "pkg{i}.tgz",
            ("extra.js",),
            "Expected only the package tarball in the artifact, found 2 entries",
        ),
        (
            "pkg{i}.tgz",
            ("extra/",),
            "Expected only the package tarball in the artifact, found 2 entries",
        ),
        (
            "pkg{i}.tgz",
            (".extra",),
            "Expected only the package tarball in the artifact, found 2 entries",
        ),
    ],
)
def test_package_check_rejects_anything_else_in_the_artifact(
    tmp_path: pathlib.Path,
    tarball_name: str,
    artifact: tuple[str, ...],
    error: str,
) -> None:
    check = run_package_check(
        tmp_path, "0.3.285", "0.3.285", tarball_name=tarball_name, artifact=artifact
    )
    assert check.returncode != 0
    assert f"::error::{error}" in check.stdout
    assert check.outputs == {}


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell and jq")
def test_package_check_rejects_a_link_beside_the_tarball(
    tmp_path: pathlib.Path,
) -> None:
    (tmp_path / "npm-package").mkdir()
    (tmp_path / "npm-package" / "extra").symlink_to(tmp_path / "missing")
    check = run_package_check(tmp_path, "0.3.285", "0.3.285")
    assert check.returncode != 0
    error = "Expected only the package tarball in the artifact, found 2 entries"
    assert f"::error::{error}" in check.stdout
    assert check.outputs == {}


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell and jq")
def test_package_check_stops_when_the_copy_fails(tmp_path: pathlib.Path) -> None:
    check = run_package_check(
        tmp_path,
        "0.3.285",
        "0.3.285",
        stubs={"cp": "exit 1\n", "tar": tar_logger()},
    )
    assert check.returncode != 0
    assert not (tmp_path / "tar.log").exists()
    assert check.outputs == {}


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell and jq")
@pytest.mark.parametrize("kind", ["directory", "link"])
def test_package_check_rejects_a_tarball_that_is_not_a_regular_file(
    tmp_path: pathlib.Path, kind: str
) -> None:
    (tmp_path / "npm-package").mkdir()
    entry = tmp_path / "npm-package" / "pkg.tgz"
    if kind == "directory":
        entry.mkdir()
    else:
        with tarfile.open(tmp_path / "elsewhere.tgz", "w:gz"):
            pass
        entry.symlink_to(tmp_path / "elsewhere.tgz")
    check = run_package_check(tmp_path, "0.3.285", "0.3.285", tarballs=0)
    assert check.returncode != 0
    assert "::error::The package tarball is not a regular file" in check.stdout
    assert check.outputs == {}


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell and jq")
@pytest.mark.parametrize(
    "version,tag,prerelease,ok",
    [
        ("0.3.285", "0.3.284", "", False),
        ("0.3.285", "main", "", False),
        ("0.3.285", "main", "true", False),
        ("0.3.286-beta.1761500000", "main", "true", True),
    ],
)
def test_package_check_publishes_only_the_release_version(
    tmp_path: pathlib.Path, version: str, tag: str, prerelease: str, ok: bool
) -> None:
    check = run_package_check(tmp_path, version, tag, prerelease)
    assert (check.returncode == 0) is ok, check.stdout


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell and jq")
@pytest.mark.parametrize(
    "name,tarballs,error",
    [
        ("@meridianlabs/log-viewer", 0, "Expected one package tarball, found 0"),
        ("@meridianlabs/log-viewer", 2, "Expected one package tarball, found 2"),
        ("@meridianlabs/other", 1, "Unexpected package name '@meridianlabs/other'"),
    ],
)
def test_package_check_rejects_anything_but_one_log_viewer_tarball(
    tmp_path: pathlib.Path, name: str, tarballs: int, error: str
) -> None:
    check = run_package_check(
        tmp_path, "0.3.285", "0.3.285", name=name, tarballs=tarballs
    )
    assert check.returncode != 0
    assert f"::error::{error}" in check.stdout
    assert check.outputs == {}


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell and jq")
@pytest.mark.parametrize(
    "manifest,members,error",
    [
        ({}, ("packages/a.js",), "Tarball member outside package/: packages/a.js"),
        ({}, ("/package/x.js",), "Tarball member outside package/: /package/x.js"),
        ({}, ("package/../x.js",), "Tarball member with a .. component"),
        (
            {},
            ("package/a.js", "package/a.js"),
            "Duplicate tarball member: package/a.js",
        ),
        ({}, ("package/lib/package.json",), "Unexpected package.json in tarball"),
        ({}, ("package/lib/package.json/",), "Unexpected package.json in tarball"),
        ({}, ("",), "Tarball member outside package/: "),
        ({"publishConfig": None}, (), "package.json must not set publishConfig or tag"),
        ({"tag": None}, (), "package.json must not set publishConfig or tag"),
    ],
)
def test_package_check_rejects_other_manifests_and_publish_settings(
    tmp_path: pathlib.Path,
    manifest: dict[str, Any],
    members: tuple[str, ...],
    error: str,
) -> None:
    check = run_package_check(
        tmp_path, "0.3.285", "0.3.285", manifest=manifest, members=members
    )
    assert check.returncode != 0
    assert f"::error::{error}" in check.stdout
    assert check.outputs == {}


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell and jq")
@pytest.mark.parametrize("prerelease", [False, True])
@pytest.mark.parametrize(
    "name,version,exit_code,error",
    [
        ("@meridianlabs/log-viewer", None, 0, None),
        ("@meridianlabs/log-viewer", "0.3.284", 0, "@meridianlabs/log-viewer@0.3.284"),
        ("@meridianlabs/other", None, 0, "@meridianlabs/other@"),
        # npm fails the dry-run (e.g. the version exists) after printing JSON.
        ("@meridianlabs/log-viewer", None, 1, None),
    ],
)
def test_publish_checks_what_npm_reads_and_pins_the_registry(
    tmp_path: pathlib.Path,
    prerelease: bool,
    name: str,
    version: str | None,
    exit_code: int,
    error: str | None,
) -> None:
    expected_version = "0.3.286-beta.1" if prerelease else "0.3.285"
    stub = tmp_path / "npm"
    stub.write_text(
        '#!/bin/bash\nprintf "%q " "$@" >> calls; echo >> calls\n'
        '[[ " $* " == *" --dry-run "* ]] || exit 0\n'
        'jq -n --arg n "$REPORTED_NAME" --arg v "$REPORTED_VERSION" '
        "'{($n): {name: $n, version: $v}}'\n"
        'exit "$NPM_EXIT"\n'
    )
    stub.chmod(0o755)
    publish = next(s for s in job_steps("publish") if s.get("name") == "Publish to NPM")
    expression = "${{ inputs.prerelease && '--tag beta' || '' }}"
    script = publish["run"].replace(expression, "--tag beta" if prerelease else "")
    result = subprocess.run(
        # The default Actions shell is `bash -e {0}`, without pipefail.
        ["bash", "-e", "-c", script],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "TARBALL": "/npm-package/pkg.tgz",
            "NAME": "@meridianlabs/log-viewer",
            "VERSION": expected_version,
            "REPORTED_NAME": name,
            "REPORTED_VERSION": version or expected_version,
            "NPM_EXIT": str(exit_code),
        },
        capture_output=True,
        text=True,
    )
    published = exit_code == 0 and error is None
    assert (result.returncode == 0) is published, result.stdout + result.stderr
    if error:
        assert f"::error::npm reads '{error}" in result.stdout
    calls = [
        shlex.split(line) for line in (tmp_path / "calls").read_text().splitlines()
    ]
    command = "publish /npm-package/pkg.tgz --ignore-scripts --access public"
    command += " --registry https://registry.npmjs.org/"
    command += " --@meridianlabs:registry=https://registry.npmjs.org/"
    expected = command.split() + (["--tag", "beta"] if prerelease else [])
    assert calls == [expected + ["--dry-run", "--json"]] + (
        [expected] if published else []
    )
