"""Tests for .github/workflows/npm-publish.yml.

The build job selects the viewer package with ``pnpm --filter``. A filter
that matches no workspace package makes pnpm print "No projects matched the
filters" and exit 0, which turned the quality checks and the prerelease
library build into silent no-ops. These tests resolve every filter against
the ts-mono workspace, require ``--fail-if-no-match``, and check that the
gitignored CSS-module typings are generated before ``check-all`` runs tsc.

They also check the build/publish split: only the publish job holds the
publishing id-token, and it runs nothing from the repository. The publish job
unpacks the tarball once, checks the unpacked package and publishes that
directory.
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
    assert publish["run"].startswith('npm publish "$PACKAGE" --ignore-scripts')


def test_build_runs_prepublish_before_packing() -> None:
    # The publish job runs no lifecycle scripts, so the build job must run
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
    unpacked: pathlib.Path


def run_package_check(
    tmp_path: pathlib.Path,
    version: str,
    tag: str,
    prerelease: str = "",
    name: str = "@meridianlabs/log-viewer",
    tarballs: int = 1,
    manifest: dict[str, Any] | None = None,
    members: tuple[str, ...] = (),
    links: tuple[tuple[str, bytes, str], ...] = (),
) -> PackageCheck:
    """Run the publish job's "Check the package" script on packed tarballs.

    ``members`` names extra files, or directories when ending in ``/``.
    ``links`` adds ``(name, tarfile type, target)`` link members.
    """
    package = tmp_path / "package"
    package.mkdir()
    (package / "package.json").write_text(
        json.dumps({"name": name, "version": version, **(manifest or {})})
    )
    (tmp_path / "npm-package").mkdir()
    for i in range(tarballs):
        with tarfile.open(tmp_path / "npm-package" / f"pkg{i}.tgz", "w:gz") as tar:
            tar.add(package, arcname="package")
            for member in members:
                info = tarfile.TarInfo(member)
                if member.endswith("/"):
                    info.type = tarfile.DIRTYPE
                    info.mode = 0o755
                    tar.addfile(info)
                else:
                    info.size = 2
                    tar.addfile(info, io.BytesIO(b"{}"))
            for name, kind, target in links:
                info = tarfile.TarInfo(name)
                info.type = kind
                info.linkname = target
                tar.addfile(info)
    output = tmp_path / "github_output"
    output.touch()
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    runner_temp = tmp_path / "runner_temp"
    runner_temp.mkdir()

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
        },
        capture_output=True,
        text=True,
    )
    assert not any(scratch.iterdir()), "the check left temporary files behind"
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    return PackageCheck(
        result.returncode, result.stdout, outputs, runner_temp / "npm-unpacked"
    )


_no_package_check = sys.platform == "win32" or shutil.which("jq") is None


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell and jq")
def test_package_check_hands_npm_the_unpacked_package(
    tmp_path: pathlib.Path,
) -> None:
    # npm publishes the directory the check read, outside the working
    # directory. A relative `dir/pkg` would be a GitHub `user/repo` shorthand.
    check = run_package_check(
        tmp_path,
        "0.3.285",
        "0.3.285",
        manifest={"description": "Inspect log viewer"},
        members=("package/lib/", "package/lib/a.js"),
    )
    assert check.returncode == 0, check.stdout
    package = pathlib.Path(check.outputs["package"])
    assert package == check.unpacked / "package"
    assert package.is_absolute()
    assert not package.is_relative_to(tmp_path / "npm-package")
    assert (package / "lib" / "a.js").read_bytes() == b"{}"
    manifest = json.loads((package / "package.json").read_text())
    assert manifest["version"] == check.outputs["version"] == "0.3.285"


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
        ({}, ("packages/a.js",), "Tarball member outside package/: packages"),
        ({}, ("a.js",), "Tarball member outside package/: a.js"),
        ({}, ("package/../x.js",), "Could not unpack"),
        ({}, ("",), "Could not unpack"),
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
@pytest.mark.parametrize(
    "link",
    [
        ("package/lib", tarfile.SYMTYPE, "/tmp"),
        ("package/readme.md", tarfile.LNKTYPE, "package/package.json"),
    ],
    ids=["symlink", "hardlink"],
)
def test_package_check_rejects_links(
    tmp_path: pathlib.Path, link: tuple[str, bytes, str]
) -> None:
    check = run_package_check(tmp_path, "0.3.285", "0.3.285", links=(link,))
    assert check.returncode != 0
    # A hard link names either of its paths.
    error = "::error::Tarball member is not a regular file or directory: package/"
    assert error in check.stdout
    assert check.outputs == {}


@pytest.mark.parametrize("prerelease,tag", [(False, []), (True, ["--tag", "beta"])])
def test_publish_sets_the_registry_and_tags_only_prereleases(
    prerelease: bool, tag: list[str]
) -> None:
    publish = next(s for s in job_steps("publish") if s.get("name") == "Publish to NPM")
    expression = "${{ inputs.prerelease && '--tag beta' || '' }}"
    rendered = publish["run"].replace(expression, "--tag beta" if prerelease else "")
    assert "\n" not in rendered.strip()
    expected = "npm publish $PACKAGE --ignore-scripts --access public"
    expected += " --registry https://registry.npmjs.org/"
    assert shlex.split(rendered) == expected.split() + tag


def test_publish_runs_npm_outside_the_unpacked_package() -> None:
    # npm reads a project .npmrc from its working directory, so it must not
    # run inside the package it publishes.
    publish = next(s for s in job_steps("publish") if s.get("name") == "Publish to NPM")
    assert publish["env"] == {"PACKAGE": "${{ steps.package.outputs.package }}"}
    assert "working-directory" not in publish
    assert "defaults" not in job("publish")
