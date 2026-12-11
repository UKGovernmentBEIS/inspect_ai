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

import gzip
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
    assert publish["run"].startswith('npm publish "$TARBALL" --ignore-scripts')


def test_build_runs_prepublish_before_packing() -> None:
    # Publishing a tarball runs no lifecycle scripts, so the build job must run
    # prepublishOnly itself.
    runs = [s.get("run", "") for s in job_steps("build")]
    prepublish = next(i for i, r in enumerate(runs) if "run prepublishOnly" in r)
    pack = next(i for i, r in enumerate(runs) if "npm pack" in r)
    assert prepublish < pack
    assert "--ignore-scripts" in runs[pack]


class StepRun(NamedTuple):
    returncode: int
    stdout: str
    outputs: dict[str, str]


def run_publish_step(
    tmp_path: pathlib.Path, step_id: str, env: dict[str, str]
) -> StepRun:
    """Run a publish job step's script in ``tmp_path`` with ``env`` added."""
    output = tmp_path / "github_output"
    output.touch()
    script = next(s for s in job_steps("publish") if s.get("id") == step_id)["run"]
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        cwd=tmp_path,
        env={**os.environ, **env, "GITHUB_OUTPUT": str(output)},
        capture_output=True,
        text=True,
    )
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    return StepRun(result.returncode, result.stdout, outputs)


def tar_member(name: str, data: bytes = b"{}") -> bytes:
    """One ustar regular-file member: header and padded data."""
    info = tarfile.TarInfo(name)
    info.size = len(data)
    padding = b"\0" * (-len(data) % tarfile.BLOCKSIZE)
    return info.tobuf(format=tarfile.USTAR_FORMAT) + data + padding


def run_package_check(
    tmp_path: pathlib.Path,
    version: str,
    tag: str,
    prerelease: str = "",
    name: str = "@meridianlabs/log-viewer",
    tarballs: int = 1,
    manifest: dict[str, Any] | None = None,
    members: tuple[str | tarfile.TarInfo, ...] = (),
    with_manifest: bool = True,
    archive: bytes | None = None,
) -> StepRun:
    """Run the publish job's "Check the package" script on packed tarballs.

    ``manifest`` adds fields to ``package/package.json``; ``members`` adds
    archive members (file members for names). ``archive`` replaces the
    tarball's uncompressed content.
    """
    contents: list[tuple[tarfile.TarInfo, bytes]] = []
    if with_manifest:
        fields = {"name": name, "version": version, **(manifest or {})}
        contents.append(
            (tarfile.TarInfo("package/package.json"), json.dumps(fields).encode())
        )
    for member in members:
        if isinstance(member, str):
            contents.append((tarfile.TarInfo(member), b"{}"))
        else:
            contents.append((member, b""))
    (tmp_path / "npm-package").mkdir()
    for i in range(tarballs):
        path = tmp_path / "npm-package" / f"pkg{i}.tgz"
        if archive is not None:
            path.write_bytes(gzip.compress(archive))
            continue
        with tarfile.open(path, "w:gz") as tar:
            for info, data in contents:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return run_publish_step(tmp_path, "package", {"TAG": tag, "PRERELEASE": prerelease})


_no_jq = sys.platform == "win32" or shutil.which("jq") is None
_no_package_check = _no_jq or any(shutil.which(t) is None for t in ("node", "npm"))
_needs = "needs a POSIX shell, jq, node and npm"


@pytest.mark.skipif(_no_package_check, reason=_needs)
def test_package_check_hands_npm_an_absolute_tarball_path(
    tmp_path: pathlib.Path,
) -> None:
    # npm reads a relative `dir/file.tgz` as a GitHub `user/repo` shorthand.
    check = run_package_check(tmp_path, "0.3.285", "0.3.285")
    assert check.returncode == 0, check.stdout
    assert pathlib.Path(check.outputs["tarball"]).is_absolute()
    assert check.outputs["version"] == "0.3.285"


@pytest.mark.skipif(_no_package_check, reason=_needs)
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


@pytest.mark.skipif(_no_package_check, reason=_needs)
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


def _symlink(name: str) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = tarfile.SYMTYPE
    info.linkname = "index.js"
    return info


@pytest.mark.skipif(_no_package_check, reason=_needs)
@pytest.mark.parametrize(
    "members,error",
    [
        (
            ("package.json",),
            'Package member "package.json" is not a plain path under package/',
        ),
        (
            ("other/index.js",),
            'Package member "other/index.js" is not a plain path under package/',
        ),
        (
            ("/package/x.js",),
            'Package member "/package/x.js" is not a plain path under package/',
        ),
        (
            ("package/../x.js",),
            'Package member "package/../x.js" is not a plain path under package/',
        ),
        # npm extracts these to package/package.json.
        (
            ("package/./package.json",),
            'Package member "package/./package.json" is not a plain path under package/',
        ),
        (
            ("package//package.json",),
            'Package member "package//package.json" is not a plain path under package/',
        ),
        (
            ("package/lib/package.json",),
            'Package member "package/lib/package.json" is a second package.json',
        ),
        (
            ("package/package.json",),
            'Package member "package/package.json" appears more than once',
        ),
        (
            (_symlink("package/link.js"),),
            'Package member "package/link.js" is a SymbolicLink, not a file',
        ),
        (
            ("package/.gitignore",),
            'Package member "package/.gitignore" is a .gitignore, which npm renames',
        ),
    ],
)
def test_package_check_refuses_members_npm_would_not_pack(
    tmp_path: pathlib.Path, members: tuple[str | tarfile.TarInfo, ...], error: str
) -> None:
    check = run_package_check(tmp_path, "0.3.285", "0.3.285", members=members)
    assert check.returncode != 0
    assert f"::error::{error}" in check.stdout
    assert check.outputs == {}


@pytest.mark.skipif(_no_package_check, reason=_needs)
def test_package_check_reads_past_a_lone_zero_block(tmp_path: pathlib.Path) -> None:
    # GNU tar and Python's tarfile stop at one zero block; npm's tar parser
    # needs two, so it reads the member after it.
    manifest = {"name": "@meridianlabs/log-viewer", "version": "0.3.285"}
    archive = (
        tar_member("package/package.json", json.dumps(manifest).encode())
        + b"\0" * tarfile.BLOCKSIZE
        + tar_member("package/package.json", b"{}")
        + b"\0" * (2 * tarfile.BLOCKSIZE)
    )
    check = run_package_check(tmp_path, "0.3.285", "0.3.285", archive=archive)
    assert check.returncode != 0
    assert (
        '::error::Package member "package/package.json" appears more than once'
        in check.stdout
    )
    assert check.outputs == {}


@pytest.mark.skipif(_no_package_check, reason=_needs)
def test_package_check_refuses_an_unreadable_tarball(tmp_path: pathlib.Path) -> None:
    check = run_package_check(tmp_path, "0.3.285", "0.3.285", archive=b"not a tar")
    assert check.returncode != 0
    assert "::error::Cannot read the package tarball" in check.stdout
    assert check.outputs == {}


@pytest.mark.skipif(_no_package_check, reason=_needs)
def test_package_check_requires_the_manifest(tmp_path: pathlib.Path) -> None:
    check = run_package_check(
        tmp_path,
        "0.3.285",
        "0.3.285",
        members=("package/index.js",),
        with_manifest=False,
    )
    assert check.returncode != 0
    assert "::error::Package has no package/package.json" in check.stdout
    assert check.outputs == {}


@pytest.mark.skipif(_no_package_check, reason=_needs)
@pytest.mark.parametrize(
    "manifest,field",
    [
        (
            {"publishConfig": {"registry": "https://registry.example.com/"}},
            "publishConfig",
        ),
        ({"publishConfig": {"tag": "next"}}, "publishConfig"),
        ({"publishConfig": {"access": "public"}}, "publishConfig"),
        # npm publishes under a top-level tag in place of --tag.
        ({"tag": "next"}, "tag"),
    ],
)
def test_package_check_refuses_manifest_publish_settings(
    tmp_path: pathlib.Path, manifest: dict[str, Any], field: str
) -> None:
    # No manifest in the repository sets these; the publish step chooses the
    # registry and dist-tag.
    check = run_package_check(tmp_path, "0.3.285", "0.3.285", manifest=manifest)
    assert check.returncode != 0
    assert f"::error::Package manifest sets {field}" in check.stdout
    assert check.outputs == {}


def test_publish_sets_the_dist_tag_and_registry() -> None:
    publish = next(s for s in job_steps("publish") if s.get("name") == "Publish to NPM")
    command = shlex.split(publish["run"])
    assert command[command.index("--tag") + 1] == "$DIST_TAG"
    assert command[command.index("--registry") + 1] == "https://registry.npmjs.org/"
    # latest for a normal release (inputs.prerelease unset or false), beta
    # for a prerelease.
    assert (
        publish["env"]["DIST_TAG"] == "${{ inputs.prerelease && 'beta' || 'latest' }}"
    )


def run_version_check(
    tmp_path: pathlib.Path, version: str, published: str, versions: str
) -> StepRun:
    """Run "Check npm for this version" against a stub npm.

    The stub prints ``published`` for ``npm view NAME@VERSION version`` and
    ``versions`` for ``npm view NAME versions --json``.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    npm = bin_dir / "npm"
    npm.write_text(
        '#!/bin/sh\nif [ "$3" = versions ]; then printf %s "$STUB_VERSIONS"; '
        'else printf %s "$STUB_PUBLISHED"; fi\n'
    )
    npm.chmod(0o755)
    return run_publish_step(
        tmp_path,
        "npm-version",
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "NAME": "@meridianlabs/log-viewer",
            "VERSION": version,
            "STUB_PUBLISHED": published,
            "STUB_VERSIONS": versions,
        },
    )


@pytest.mark.skipif(_no_jq, reason="needs a POSIX shell and jq")
@pytest.mark.parametrize(
    "version,published,versions,outputs",
    [
        # a retried release
        ("0.3.297", "0.3.297", '["0.3.296", "0.3.297"]', {"published": "true"}),
        ("0.3.298", "", '["0.3.297", "0.3.299-beta.1"]', {}),
        ("0.3.10", "", '["0.3.8", "0.3.9"]', {}),
        # npm prints a string for a single version
        ("0.3.298", "", '"0.3.297"', {}),
    ],
)
def test_version_check_allows_a_new_highest_release(
    tmp_path: pathlib.Path,
    version: str,
    published: str,
    versions: str,
    outputs: dict[str, str],
) -> None:
    check = run_version_check(tmp_path, version, published, versions)
    assert check.returncode == 0, check.stdout
    assert check.outputs == outputs


@pytest.mark.skipif(_no_jq, reason="needs a POSIX shell and jq")
def test_version_check_refuses_to_move_latest_back(tmp_path: pathlib.Path) -> None:
    check = run_version_check(tmp_path, "0.3.296", "", '["0.3.295", "0.3.297"]')
    assert check.returncode != 0
    assert (
        "::error::npm has @meridianlabs/log-viewer@0.3.297, which is higher than "
        "0.3.296; publishing 0.3.296 would move the latest tag back" in check.stdout
    )
    assert check.outputs == {}
