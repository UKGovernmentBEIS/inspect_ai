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
    # must not float or run install scripts. The build job's dry run uses the
    # same npm, so it applies npm's own publish checks.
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
    # The publish step's --ignore-scripts skips npm's publish-time lifecycle
    # scripts, so the build job must run prepublishOnly itself.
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
    output.write_text("")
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


def tar_member(name: str, data: bytes = b"{}", mode: int = 0o644) -> bytes:
    """One ustar regular-file member: header and padded data."""
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = mode
    padding = b"\0" * (-len(data) % tarfile.BLOCKSIZE)
    return info.tobuf(format=tarfile.USTAR_FORMAT) + data + padding


def tar_directory(name: str) -> bytes:
    """One ustar directory member."""
    info = tarfile.TarInfo(name)
    info.type = tarfile.DIRTYPE
    info.mode = 0o755
    return info.tobuf(format=tarfile.USTAR_FORMAT)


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


def _npm_tar_loads() -> bool:
    """Whether the step script can load tar from the npm on PATH."""
    node, npm = shutil.which("node"), shutil.which("npm")
    if sys.platform == "win32" or not node or not npm:
        return False
    npm_dir = pathlib.Path(npm).resolve().parents[1]
    script = 'require("module").createRequire(process.argv[1] + "/package.json")("tar")'
    result = subprocess.run([node, "-e", script, str(npm_dir)], capture_output=True)
    return result.returncode == 0


_no_package_check = not _npm_tar_loads()
_needs = "needs a POSIX shell, node, and an npm whose tar module loads"


@pytest.mark.skipif(_no_package_check, reason=_needs)
def test_package_check_hands_npm_an_absolute_package_directory(
    tmp_path: pathlib.Path,
) -> None:
    # npm reads a relative `dir/package` as a GitHub `user/repo` shorthand.
    check = run_package_check(tmp_path, "0.3.285", "0.3.285")
    assert check.returncode == 0, check.stdout
    directory = pathlib.Path(check.outputs["directory"])
    assert directory.is_absolute()
    assert (directory / "package.json").is_file()
    assert check.outputs["version"] == "0.3.285"


@pytest.mark.skipif(_no_package_check, reason=_needs)
@pytest.mark.parametrize(
    "version,tag,prerelease,ok",
    [
        ("0.3.285", "0.3.284", "", False),
        ("0.3.285", "main", "", False),
        ("0.3.285", "main", "true", False),
        ("0.3.286-beta.1761500000", "main", "true", True),
        # npm publishes the version it normalizes, so only canonical forms pass.
        ("0.3.285\n", "0.3.285", "", False),
        ("v0.3.285", "v0.3.285", "", False),
        ("0.3.285+build", "0.3.285+build", "", False),
        ("00.3.286-beta.1761500000", "main", "true", False),
        ("0.3.286-beta.01761500000", "main", "true", False),
        ("9007199254740992.0.0", "9007199254740992.0.0", "", False),
        ("0.3.286-beta." + "1" * 300, "main", "true", False),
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
        ("@meridianlabs/other", 1, 'Unexpected package name "@meridianlabs/other"'),
        (
            "@meridianlabs/log-viewer\n",
            1,
            'Unexpected package name "@meridianlabs/log-viewer\\n"',
        ),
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


def _sparse(name: str) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = tarfile.GNUTYPE_SPARSE
    return info


@pytest.mark.skipif(_no_package_check, reason=_needs)
@pytest.mark.parametrize(
    "member,error",
    [
        ("index.js", 'Package member "index.js" is not under package/'),
        (
            "other/package.json",
            'Package member "other/package.json" is not under package/',
        ),
        ("/package/x.js", 'Package member "/package/x.js" is not under package/'),
        ("package/../x.js", 'Package member "package/../x.js" is not under package/'),
        (
            _symlink("package/link.js"),
            'Package member "package/link.js" is a SymbolicLink, not a file or '
            "directory",
        ),
        (
            _sparse("package/index.js"),
            'Package member "package/index.js" is a SparseFile, not a file or '
            "directory",
        ),
        ("package", 'Package member "package" is a File, not a directory'),
    ],
)
def test_package_check_refuses_members_outside_files_under_package(
    tmp_path: pathlib.Path, member: str | tarfile.TarInfo, error: str
) -> None:
    check = run_package_check(tmp_path, "0.3.285", "0.3.285", members=(member,))
    assert check.returncode != 0
    assert f"::error::{error}" in check.stdout
    assert check.outputs == {}


_TOP_LEVEL = "is not one of package.json, README.md, lib"
_CHARACTER = "has a character outside A-Z a-z 0-9 . _ @ + -"


@pytest.mark.skipif(_no_package_check, reason=_needs)
@pytest.mark.parametrize(
    "member,error",
    [
        ("package/CHANGELOG.md", f'Package path "package/CHANGELOG.md" {_TOP_LEVEL}'),
        ("package/.git/HEAD", f'Package path "package/.git" {_TOP_LEVEL}'),
        # The check reads the name on disk, not the archive's spelling.
        (
            "package/./package-lock.json",
            f'Package path "package/package-lock.json" {_TOP_LEVEL}',
        ),
        (
            "package/node_modules/dep/package.json",
            f'Package path "package/node_modules" {_TOP_LEVEL}',
        ),
        ("package/lib/a*b.js", f'Package path "package/lib/a*b.js" {_CHARACTER}'),
        ("package/lib/a\\b.js", f'Package path "package/lib/a\\\\b.js" {_CHARACTER}'),
        ("package/lib/a\nb.js", f'Package path "package/lib/a\\nb.js" {_CHARACTER}'),
    ],
)
def test_package_check_accepts_only_plain_names_the_viewer_ships(
    tmp_path: pathlib.Path, member: str, error: str
) -> None:
    check = run_package_check(tmp_path, "0.3.285", "0.3.285", members=(member,))
    assert check.returncode != 0
    assert f"::error::{error}" in check.stdout
    assert check.outputs == {}


@pytest.mark.skipif(_no_package_check, reason=_needs)
def test_package_check_refuses_an_unreadable_tarball(tmp_path: pathlib.Path) -> None:
    check = run_package_check(tmp_path, "0.3.285", "0.3.285", archive=b"not a tar")
    assert check.returncode != 0
    assert "::error::Cannot extract the package tarball" in check.stdout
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


def _manifest_archive(data: bytes) -> bytes:
    return tar_member("package/package.json", data) + b"\0" * (2 * tarfile.BLOCKSIZE)


@pytest.mark.skipif(_no_package_check, reason=_needs)
@pytest.mark.parametrize(
    "data,error",
    [
        (b"[]", "Package manifest is not a JSON object"),
        # A parser message that quotes the manifest stays one annotation.
        (b'{\n"name": x}', "Package manifest is not valid UTF-8 JSON: "),
        (
            b'{"name": "@meridianlabs/log-viewer", "version": "0.3.285",'
            b' "description": "\xff"}',
            "Package manifest is not valid UTF-8 JSON: ",
        ),
    ],
)
def test_package_check_refuses_a_manifest_it_cannot_read_as_an_object(
    tmp_path: pathlib.Path, data: bytes, error: str
) -> None:
    check = run_package_check(
        tmp_path, "0.3.285", "0.3.285", archive=_manifest_archive(data)
    )
    assert check.returncode != 0
    assert check.stdout.startswith(f"::error::{error}")
    assert check.stdout.count("\n") == 1
    assert check.outputs == {}


@pytest.mark.skipif(_no_package_check, reason=_needs)
def test_package_check_publishes_the_manifest_it_validated(
    tmp_path: pathlib.Path,
) -> None:
    # With a repeated key, the published manifest holds the one value checked.
    data = (
        b'{"name": "@meridianlabs/other", "name": "@meridianlabs/log-viewer",'
        b' "version": "0.3.285"}'
    )
    check = run_package_check(
        tmp_path, "0.3.285", "0.3.285", archive=_manifest_archive(data)
    )
    assert check.returncode == 0, check.stdout
    published = pathlib.Path(check.outputs["directory"]) / "package.json"
    validated = {"name": "@meridianlabs/log-viewer", "version": "0.3.285"}
    assert published.read_text() == json.dumps(validated, indent=2) + "\n"


@pytest.mark.skipif(_no_package_check, reason=_needs)
@pytest.mark.parametrize(
    "manifest,error",
    [
        (
            {"publishConfig": {"access": "public"}},
            'Package manifest sets "publishConfig", which the viewer package does '
            "not use",
        ),
        (
            {"keywords": ["viewer"]},
            'Package manifest sets "keywords", which the viewer package does not use',
        ),
        (
            {"tag": "next"},
            'Package manifest sets "tag", which the viewer package does not use',
        ),
        (
            {"workspaces": ["../*"]},
            'Package manifest sets "workspaces", which the viewer package does not use',
        ),
        (
            {"main": "/etc/index.js"},
            'Package manifest main "/etc/index.js" is not a plain relative path inside the '
            "package",
        ),
        (
            {"types": "../index.d.ts"},
            'Package manifest types "../index.d.ts" is not a plain relative path inside the '
            "package",
        ),
        (
            {"files": ["lib", "lib/../../x"]},
            'Package manifest files "lib/../../x" is not a plain relative path inside the '
            "package",
        ),
        # files entries must be literal relative paths: no "!" or globs.
        (
            {"files": ["!../outside"]},
            'Package manifest files "!../outside" is not a plain relative path inside '
            "the package",
        ),
        (
            {"files": ["lib/**/*.js"]},
            'Package manifest files "lib/**/*.js" is not a plain relative path inside '
            "the package",
        ),
        ({"files": "lib"}, "Package manifest files is not a list"),
        (
            {"repository": {"directory": 1}},
            "Package manifest has a number, which the viewer manifest does not use",
        ),
        (
            {"description": "\ud800"},
            "Package manifest has a string that is not valid Unicode",
        ),
    ],
)
def test_package_check_accepts_only_the_manifest_the_viewer_uses(
    tmp_path: pathlib.Path, manifest: dict[str, Any], error: str
) -> None:
    # The publish step chooses the registry and the dist-tag, and npm's repack
    # must not read outside the package directory.
    check = run_package_check(tmp_path, "0.3.285", "0.3.285", manifest=manifest)
    assert check.returncode != 0
    assert f"::error::{error}" in check.stdout
    assert check.outputs == {}


class PackedFile(NamedTuple):
    data: bytes
    executable: bool


def checked_files(directory: pathlib.Path) -> dict[str, PackedFile]:
    """The checked directory's files, named as in a package tarball."""
    return {
        f"package/{path.relative_to(directory).as_posix()}": PackedFile(
            path.read_bytes(), bool(path.stat().st_mode & 0o111)
        )
        for path in directory.rglob("*")
        if path.is_file()
    }


def repack(tmp_path: pathlib.Path, directory: pathlib.Path) -> dict[str, PackedFile]:
    """Run ``npm pack`` on ``directory`` and read back the files it packed."""
    out = tmp_path / "out"
    out.mkdir()
    subprocess.run(
        ["npm", "pack", "--ignore-scripts", "--dry-run=false"]
        + ["--pack-destination", str(out)]
        + [str(directory)],
        cwd=tmp_path,
        env={**os.environ, "npm_config_cache": str(tmp_path / "npm-cache")},
        capture_output=True,
        check=True,
    )
    (packed,) = out.glob("*.tgz")
    repacked: dict[str, PackedFile] = {}
    with tarfile.open(packed) as tar:
        for member in tar.getmembers():
            data = tar.extractfile(member)
            assert data is not None, member.name
            repacked[member.name] = PackedFile(data.read(), bool(member.mode & 0o111))
    return repacked


_VIEWER_MANIFEST = TS_MONO / "apps" / "inspect" / "package.json"


@pytest.mark.skipif(_no_package_check, reason=_needs)
@pytest.mark.skipif(
    not _VIEWER_MANIFEST.exists(), reason="ts-mono submodule not initialized"
)
def test_package_check_accepts_the_viewer_manifest(tmp_path: pathlib.Path) -> None:
    # A new key in the viewer's manifest must be added to the check's list.
    # npm repacks the viewer's files whole under its own `files` rules.
    manifest = {**json.loads(_VIEWER_MANIFEST.read_text()), "version": "0.3.285"}
    check = run_package_check(
        tmp_path,
        "0.3.285",
        "0.3.285",
        manifest=manifest,
        members=(
            "package/README.md",
            "package/lib/index.js",
            "package/lib/styles/index.css",
            "package/lib/assets/logo.svg",
            "package/lib/src/@types/extraInspect.d.ts",
        ),
    )
    assert check.returncode == 0, check.stdout
    directory = pathlib.Path(check.outputs["directory"])
    assert json.loads((directory / "package.json").read_text()) == manifest
    assert repack(tmp_path, directory) == checked_files(directory)


@pytest.mark.skipif(_no_package_check, reason=_needs)
def test_publish_uploads_only_what_the_check_extracted(tmp_path: pathlib.Path) -> None:
    # npm repacks the checked directory: its tarball holds exactly the
    # extracted files. The extraction stops at the end-of-archive marker, so
    # the member after it is not published.
    manifest = {"name": "@meridianlabs/log-viewer", "version": "0.3.285"}
    end = b"\0" * (2 * tarfile.BLOCKSIZE)
    archive = (
        tar_directory("package/")
        + tar_member("package/package.json", json.dumps(manifest).encode())
        + tar_member("package/README.md", b"# Viewer\n")
        + tar_directory("package/lib/")
        + tar_member("package/lib/cli.js", b"#!/usr/bin/env node\n", mode=0o755)
        + end
        + tar_member("package/lib/hidden.js")
        + end
    )
    check = run_package_check(tmp_path, "0.3.285", "0.3.285", archive=archive)
    assert check.returncode == 0, check.stdout
    directory = pathlib.Path(check.outputs["directory"])
    checked = checked_files(directory)
    assert sorted(checked) == [
        "package/README.md",
        "package/lib/cli.js",
        "package/package.json",
    ]
    assert checked["package/lib/cli.js"].executable
    assert repack(tmp_path, directory) == checked


@pytest.mark.skipif(_no_package_check, reason=_needs)
def test_version_lookup_uses_the_checked_name_and_version(
    tmp_path: pathlib.Path,
) -> None:
    lookup = next(s for s in job_steps("publish") if s.get("id") == "npm-version")
    assert lookup["env"] == {
        "NAME": "${{ steps.package.outputs.name }}",
        "VERSION": "${{ steps.package.outputs.version }}",
    }
    check = run_package_check(tmp_path, "0.3.285", "0.3.285")
    assert check.returncode == 0, check.stdout
    assert check.outputs["name"] == "@meridianlabs/log-viewer"
    assert check.outputs["version"] == "0.3.285"
    stub = tmp_path / "bin" / "npm"
    stub.parent.mkdir()
    stub.write_text('#!/bin/sh\nprintf \'%s\\n\' "$@" > "$NPM_ARGS"\n')
    stub.chmod(0o755)
    args_file = tmp_path / "npm-args"
    lookup_run = run_publish_step(
        tmp_path,
        "npm-version",
        {
            "PATH": f"{stub.parent}{os.pathsep}{os.environ['PATH']}",
            "NAME": check.outputs["name"],
            "VERSION": check.outputs["version"],
            "NPM_ARGS": str(args_file),
        },
    )
    assert lookup_run.returncode == 0, lookup_run.stdout
    assert lookup_run.outputs == {}
    assert args_file.read_text().splitlines() == [
        "view",
        "@meridianlabs/log-viewer@0.3.285",
        "version",
    ]


@pytest.mark.skipif(_no_package_check, reason=_needs)
@pytest.mark.parametrize("prerelease", ["", "true"])
def test_publish_step_publishes_the_checked_directory(
    tmp_path: pathlib.Path, prerelease: str
) -> None:
    publish = next(s for s in job_steps("publish") if s.get("name") == "Publish to NPM")
    assert publish["env"] == {"PACKAGE": "${{ steps.package.outputs.directory }}"}
    version = "0.3.286-beta.1761500000" if prerelease else "0.3.285"
    check = run_package_check(tmp_path, version, "0.3.285", prerelease)
    assert check.returncode == 0, check.stdout
    # A normal release takes npm's default tag, so npm's own checks on
    # latest apply; a prerelease publishes under beta.
    tag_expression = "${{ inputs.prerelease && '--tag beta' || '' }}"
    assert publish["run"].count("${{") == 1
    assert tag_expression in publish["run"]
    script = publish["run"].replace(tag_expression, "--tag beta" if prerelease else "")
    stub = tmp_path / "bin" / "npm"
    stub.parent.mkdir()
    stub.write_text('#!/bin/sh\nprintf \'%s\\n\' "$@" > "$NPM_ARGS"\n')
    stub.chmod(0o755)
    args_file = tmp_path / "npm-args"
    subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{stub.parent}{os.pathsep}{os.environ['PATH']}",
            "PACKAGE": check.outputs["directory"],
            "NPM_ARGS": str(args_file),
        },
        check=True,
    )
    tag = ["--tag", "beta"] if prerelease else []
    assert args_file.read_text().splitlines() == [
        "publish",
        check.outputs["directory"],
        "--ignore-scripts",
        "--access",
        "public",
        "--registry",
        "https://registry.npmjs.org/",
        *tag,
    ]
