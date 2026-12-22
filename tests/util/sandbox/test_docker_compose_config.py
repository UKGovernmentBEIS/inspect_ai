"""Tests for ComposeConfig support in Docker sandbox."""

import json
import os
import re
from pathlib import Path
from typing import Any

import anyio
import pytest
import yaml
from test_helpers.utils import skip_if_no_docker

from inspect_ai._util.appdirs import inspect_data_dir
from inspect_ai._util.error import PrerequisiteError
from inspect_ai.util import (
    ComposeConfig,
    ComposeService,
    ComposeVolumeMount,
    ExecResult,
)
from inspect_ai.util._sandbox.docker import compose as compose_module
from inspect_ai.util._sandbox.docker import config as config_module
from inspect_ai.util._sandbox.docker import docker as docker_module
from inspect_ai.util._sandbox.docker import internet as internet_module
from inspect_ai.util._sandbox.docker import mounts as mounts_module
from inspect_ai.util._sandbox.docker import prereqs as prereqs_module
from inspect_ai.util._sandbox.docker.compose import (
    compose_down,
    compose_exec,
    compose_services,
    compose_up,
)
from inspect_ai.util._sandbox.docker.config import (
    auto_compose_dir,
    is_auto_compose_file,
)
from inspect_ai.util._sandbox.docker.docker import DockerSandboxEnvironment
from inspect_ai.util._sandbox.docker.internet import (
    validate_compose_internet_access,
)
from inspect_ai.util._sandbox.docker.mounts import validate_compose_mounts
from inspect_ai.util._sandbox.docker.util import (
    ComposeProject,
    check_project_prefix,
    compose_project_prefix,
    is_inspect_project,
    task_project_name,
)


@pytest.mark.parametrize(
    ("task_name", "prefix"),
    [
        ("gpqa_diamond_long", "gpqa_diamond"),
        ("Mixed CASE / task", "mixed-case-t"),
        ("task________", "task"),
        ("", "task"),
    ],
)
def test_project_name_random_suffix(task_name: str, prefix: str) -> None:
    name = task_project_name(task_name)
    assert re.fullmatch(rf"inspect-{prefix}-i[0-9abcdefghjkmnpqrstvwxyz]{{16}}", name)
    assert is_inspect_project(name)


def test_project_name_changes_for_the_same_task() -> None:
    assert task_project_name("same-task") != task_project_name("same-task")


@pytest.mark.parametrize(
    "name", ["inspect-gpqa_diamond-im7d3n2", "inspect-task-ielnkhh"]
)
def test_project_recognition_accepts_legacy_names(name: str) -> None:
    assert is_inspect_project(name)


def test_project_name_with_prefix_omits_inspect_and_task() -> None:
    name = task_project_name("my_secret_task", "ws")
    assert re.fullmatch(r"ws-i[0-9abcdefghjkmnpqrstvwxyz]{16}", name)
    assert task_project_name("my_secret_task", "ws") != name


def _prefixed_compose(prefix: Any) -> dict[str, Any]:
    return {
        "x-inspect_docker_sandbox": {"project_prefix": prefix},
        "services": {"default": {"image": "python:3.12-bookworm"}},
    }


def test_project_prefix_from_compose_file(tmp_path: Path) -> None:
    compose_file = tmp_path / "compose.yaml"
    compose_file.write_text(yaml.safe_dump(_prefixed_compose("ws")))
    assert compose_project_prefix(compose_file.as_posix()) == "ws"


def test_project_prefix_from_compose_config() -> None:
    config = ComposeConfig.model_validate(_prefixed_compose("web_2-x"))
    assert compose_project_prefix(config) == "web_2-x"


def test_project_prefix_from_working_directory_compose_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "compose.yaml").write_text(yaml.safe_dump(_prefixed_compose("ws")))
    monkeypatch.chdir(tmp_path)
    assert compose_project_prefix(None) == "ws"


def test_project_prefix_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    compose_file = tmp_path / "compose.yaml"
    compose_file.write_text(
        yaml.safe_dump({"services": {"default": {"image": "python:3.12-bookworm"}}})
    )
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM scratch\n")
    assert compose_project_prefix(compose_file.as_posix()) is None
    assert compose_project_prefix(dockerfile.as_posix()) is None
    assert compose_project_prefix(ComposeConfig(services={})) is None
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.chdir(empty)
    assert compose_project_prefix(None) is None


def test_project_prefix_accepts_compose_yaml_tags(tmp_path: Path) -> None:
    """Compose's !reset and !override tags do not stop the prefix being read."""
    services = "services:\n  default:\n    image: python:3.12-bookworm\n"
    plain = tmp_path / "plain.yaml"
    plain.write_text(services + "    ports: !reset []\n")
    prefixed = tmp_path / "prefixed.yaml"
    prefixed.write_text(
        "x-inspect_docker_sandbox:\n  project_prefix: ws\n"
        + services
        + "    ports: !override ['8080:80']\n"
    )
    tagged = tmp_path / "tagged.yaml"
    tagged.write_text(
        "x-inspect_docker_sandbox:\n  project_prefix: !override ws\n" + services
    )
    reset = tmp_path / "reset.yaml"
    reset.write_text("x-inspect_docker_sandbox: !reset {}\n" + services)
    assert compose_project_prefix(plain.as_posix()) is None
    assert compose_project_prefix(prefixed.as_posix()) == "ws"
    assert compose_project_prefix(tagged.as_posix()) == "ws"
    assert compose_project_prefix(reset.as_posix()) is None


def test_project_prefix_leaves_unreadable_compose_files_to_compose(
    tmp_path: Path,
) -> None:
    """Compose reports its own error for a file that is not valid YAML."""
    malformed = tmp_path / "malformed.yaml"
    malformed.write_text("services: [unclosed\n")
    binary = tmp_path / "binary.yaml"
    binary.write_bytes(b"\xff\xfe\x00")
    assert compose_project_prefix(malformed.as_posix()) is None
    assert compose_project_prefix(binary.as_posix()) is None
    assert compose_project_prefix(tmp_path.as_posix()) is None
    # PyYAML raises ValueError, not YAMLError, for an impossible date
    bad_date = tmp_path / "bad_date.yaml"
    bad_date.write_text(
        "services:\n  default:\n    image: busybox\n"
        "    environment:\n      RELEASE: 2025-02-30\n"
    )
    assert compose_project_prefix(bad_date.as_posix()) is None


def test_project_prefix_without_value_is_rejected(tmp_path: Path) -> None:
    compose_file = tmp_path / "compose.yaml"
    compose_file.write_text(
        "x-inspect_docker_sandbox:\n  project_prefix:\n"
        "services:\n  default:\n    image: busybox\n"
    )
    with pytest.raises(PrerequisiteError, match="project_prefix None"):
        compose_project_prefix(compose_file.as_posix())


def test_resolved_project_prefix_must_match_project_name(tmp_path: Path) -> None:
    """A prefix only Compose reads (here, a multi-document file) fails the run."""
    multi = tmp_path / "compose.yaml"
    multi.write_text(
        "x-inspect_docker_sandbox:\n  project_prefix: ws\n"
        "services:\n  default:\n    image: busybox\n"
        "---\nservices:\n  default:\n    environment:\n      A: b\n"
    )
    assert compose_project_prefix(multi.as_posix()) is None
    resolved = _prefixed_compose("ws")
    with pytest.raises(PrerequisiteError, match="does not match"):
        check_project_prefix(resolved, task_project_name("my_secret_task"))
    with pytest.raises(PrerequisiteError, match="does not match"):
        check_project_prefix(resolved, task_project_name("task", "other"))
    with pytest.raises(PrerequisiteError, match="project_prefix None"):
        check_project_prefix(_prefixed_compose(None), task_project_name("task"))
    check_project_prefix(resolved, task_project_name("task", "ws"))
    # without a resolved prefix any name is accepted, as before
    check_project_prefix({"services": {}}, task_project_name("task"))
    check_project_prefix({"services": {}}, task_project_name("task", "ws"))


async def test_compose_services_checks_resolved_project_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def compose_config(*args: Any, **kwargs: Any) -> ExecResult[str]:
        assert args[0] == ["config"]
        return ExecResult(
            success=True,
            returncode=0,
            stdout=yaml.safe_dump(_prefixed_compose("ws")),
            stderr="",
        )

    monkeypatch.setattr(compose_module, "compose_command", compose_config)
    unprefixed = ComposeProject(
        task_project_name("task"), None, sample_id=None, epoch=None, env=None
    )
    with pytest.raises(PrerequisiteError, match="does not match"):
        await compose_services(unprefixed)
    prefixed = ComposeProject(
        task_project_name("task", "ws"), None, sample_id=None, epoch=None, env=None
    )
    assert "default" in await compose_services(prefixed)


@pytest.mark.parametrize("prefix", ["a", "ws", "web_2-x", "0", "a" * 20])
def test_project_prefix_accepts_compose_project_names(prefix: str) -> None:
    config = ComposeConfig.model_validate(_prefixed_compose(prefix))
    assert compose_project_prefix(config) == prefix


@pytest.mark.parametrize(
    "prefix",
    [
        "",
        "WS",
        "-ws",
        "_ws",
        "ws-",
        "ws_",
        "w.s",
        "w s",
        "a" * 21,
        "${PREFIX}",
        "ws\u0662",
        None,
        1,
        True,
    ],
)
def test_project_prefix_rejects_invalid_names(prefix: Any) -> None:
    config = ComposeConfig.model_validate(_prefixed_compose(prefix))
    with pytest.raises(PrerequisiteError, match="project_prefix"):
        compose_project_prefix(config)


def test_project_prefix_requires_settings_mapping() -> None:
    config = {"x-inspect_docker_sandbox": "ws", "services": {}}
    # left to the check of the configuration Compose resolves
    assert compose_project_prefix(ComposeConfig.model_validate(config)) is None
    with pytest.raises(PrerequisiteError, match="Put its options underneath"):
        check_project_prefix(config, task_project_name("task"))


def test_prefixed_project_recognized_from_its_compose_file(tmp_path: Path) -> None:
    declared = tmp_path / "declared.yaml"
    declared.write_text(yaml.safe_dump(_prefixed_compose("ws")))
    other = tmp_path / "other.yaml"
    other.write_text(yaml.safe_dump(_prefixed_compose("other")))
    invalid = tmp_path / "invalid.yaml"
    invalid.write_text(yaml.safe_dump(_prefixed_compose("WS")))
    missing = (tmp_path / "missing.yaml").as_posix()

    name = task_project_name("task", "ws")
    assert is_inspect_project(name, declared.as_posix())
    assert is_inspect_project(name, f"{missing},{declared.as_posix()}")
    # the name alone, or a compose file that does not declare the prefix, is
    # not enough to treat a project as Inspect's
    assert not is_inspect_project(name)
    assert not is_inspect_project(name, other.as_posix())
    assert not is_inspect_project(name, invalid.as_posix())
    assert not is_inspect_project(name, missing)
    assert not is_inspect_project("ws-web", declared.as_posix())
    assert not is_inspect_project(f"{name}-x", declared.as_posix())
    assert not is_inspect_project(f"x{name}", declared.as_posix())
    # the random id only uses the generator's alphabet
    assert not is_inspect_project("ws-integrationserver", declared.as_posix())


def test_prefixed_project_recognized_from_its_generated_compose_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inspect's generated file is recognized by path, even once it is removed."""
    monkeypatch.setattr(config_module, "inspect_data_dir", lambda _: tmp_path)
    name = task_project_name("task", "ws")
    generated = (auto_compose_dir() / f"{name}.yaml").as_posix()
    assert not os.path.exists(generated)
    assert is_inspect_project(name, generated)
    other = (auto_compose_dir() / f"{task_project_name('task', 'ws')}.yaml").as_posix()
    assert not is_inspect_project(name, other)


def test_prefixed_project_recognized_from_path_with_comma(tmp_path: Path) -> None:
    compose_file = tmp_path / "a,b" / "compose.yaml"
    compose_file.parent.mkdir()
    compose_file.write_text(yaml.safe_dump(_prefixed_compose("ws")))
    assert is_inspect_project(task_project_name("task", "ws"), compose_file.as_posix())


@skip_if_no_docker
async def test_compose_project_create_with_compose_config(request) -> None:
    """Test that ComposeProject.create() accepts ComposeConfig objects."""
    task_name = f"{__name__}_{request.node.name}"

    config = ComposeConfig(
        services={
            "default": ComposeService(
                image="python:3.12-bookworm",
                init=True,
                command="tail -f /dev/null",
                network_mode="none",
            )
        }
    )

    project = await ComposeProject.create(
        name=task_name,
        config=config,
    )

    try:
        # Verify the project was created with a valid config path
        assert project.config is not None
        # Auto-compose files are now stored in the central directory
        assert is_auto_compose_file(project.config)
        assert Path(project.config).parent == auto_compose_dir()
        assert project.config.endswith(".yaml")
        assert os.path.exists(project.config)

        # Verify the generated YAML contains expected content
        with open(project.config, "r") as f:
            content = f.read()
            assert "python:3.12-bookworm" in content
            assert "tail -f /dev/null" in content
    finally:
        # Clean up the auto-generated compose file
        if project.config and os.path.exists(project.config):
            os.unlink(project.config)


RELATIVE_MOUNTS = [
    "./data:/data",
    ".:/workspace",
    "../data:/data:ro",
    ComposeVolumeMount(type="bind", source="data", target="/data"),
    ComposeVolumeMount(type="bind", source="./data", target="/data", read_only=True),
]

ACCEPTED_MOUNTS = [
    "/host/data:/data:ro",
    "~/data:/data:ro",
    "named:/data",
    "/data",
    "${DATA_DIR}:/data:ro",
    "C:${HOMEPATH}:/data:ro",
    ComposeVolumeMount(
        type="bind", source="/host/data", target="/data", read_only=True
    ),
    ComposeVolumeMount(type="bind", source="${DATA_DIR}/data", target="/data"),
    ComposeVolumeMount(type="bind", source="C:${HOMEPATH}", target="/data"),
    ComposeVolumeMount(type="volume", source="named", target="/data"),
    ComposeVolumeMount(type="tmpfs", target="/scratch"),
]


def _compose_config(**service: Any) -> ComposeConfig:
    return ComposeConfig(
        services={"default": ComposeService(image="alpine", **service)}
    )


@pytest.mark.parametrize("mount", RELATIVE_MOUNTS, ids=repr)
async def test_compose_config_rejects_relative_bind_sources(
    mount: str | ComposeVolumeMount,
) -> None:
    name = task_project_name("test-relative-mount")
    with pytest.raises(PrerequisiteError, match="uses a relative host path") as ex:
        await ComposeProject.create(name=name, config=_compose_config(volumes=[mount]))
    assert "Docker service 'default' mount" in str(ex.value)
    assert 'Path(__file__).parent / "data"' in str(ex.value)
    assert not (auto_compose_dir() / f"{name}.yaml").exists()


@pytest.mark.parametrize("env_file", [".env", "task.env", ["/host/.env", "./task.env"]])
async def test_compose_config_rejects_relative_env_files(
    env_file: str | list[str],
) -> None:
    name = task_project_name("test-relative-env-file")
    with pytest.raises(PrerequisiteError, match="env_file '.*' uses a relative host"):
        await ComposeProject.create(
            name=name, config=_compose_config(env_file=env_file)
        )
    assert not (auto_compose_dir() / f"{name}.yaml").exists()


@pytest.mark.parametrize("mount", ACCEPTED_MOUNTS, ids=repr)
async def test_compose_config_accepts_absolute_and_managed_mounts(
    mount: str | ComposeVolumeMount,
) -> None:
    config = _compose_config(volumes=[mount], env_file="/host/.env")
    project = await ComposeProject.create(
        name=task_project_name("test-absolute-mount"), config=config
    )
    try:
        assert project.config and os.path.exists(project.config)
    finally:
        if project.config:
            os.unlink(project.config)


async def test_mount_validation_rejects_sources_in_auto_compose_dir(
    read_only_bind: dict[str, Any],
) -> None:
    source = (auto_compose_dir() / "data").as_posix()
    read_only_bind["services"]["default"]["volumes"][0]["source"] = source
    with pytest.raises(PrerequisiteError, match="resolves into Inspect's generated"):
        await validate_compose_mounts(read_only_bind, "inspect-test")


async def test_mount_validation_rejects_auto_compose_dir_despite_opt_in(
    read_only_bind: dict[str, Any],
) -> None:
    read_only_bind["x-inspect_docker_sandbox"] = {
        "unsafe_allow_writable_host_mounts": True
    }
    read_only_bind["services"]["default"]["volumes"][0]["source"] = (
        auto_compose_dir().as_posix()
    )
    with pytest.raises(PrerequisiteError, match="resolves into Inspect's generated"):
        await validate_compose_mounts(read_only_bind, "inspect-test")


@skip_if_no_docker
async def test_mount_validation_rejects_interpolated_relative_source() -> None:
    config = _compose_config(volumes=["${DATA_DIR}:/data:ro"])
    project = await ComposeProject.create(
        name=task_project_name("test-interpolated-mount"),
        config=config,
        env={"DATA_DIR": "./data"},
    )
    try:
        with pytest.raises(
            PrerequisiteError, match="resolves into Inspect's generated"
        ):
            await compose_services(project)
    finally:
        if project.config:
            os.unlink(project.config)


async def test_mount_validation_allows_binds_elsewhere_in_data_dir(
    read_only_bind: dict[str, Any], mount_daemon: dict[str, Any]
) -> None:
    source = (inspect_data_dir(None) / "traces").as_posix()
    read_only_bind["services"]["default"]["volumes"][0]["source"] = source
    await validate_compose_mounts(read_only_bind, "inspect-test")


@pytest.fixture
def mount_daemon(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    info: dict[str, Any] = {
        "ServerVersion": "25.0.0",
        "KernelVersion": "5.12.0-test",
        "DefaultRuntime": "runc",
        "Runtimes": {
            "runc": {
                "status": {
                    "org.opencontainers.runtime-spec.features": json.dumps(
                        {"mountOptions": ["rro"]}
                    )
                }
            }
        },
    }

    async def docker_info(args: list[str], **kwargs: Any) -> ExecResult[str]:
        stdout = (
            json.dumps({"version": info.get("ComposeVersion", "2.24.0")})
            if args[:3] == ["docker", "compose", "version"]
            else json.dumps(info)
        )
        return ExecResult(success=True, returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(mounts_module, "subprocess", docker_info)
    monkeypatch.setattr(prereqs_module, "subprocess", docker_info)
    return info


@pytest.mark.parametrize("settings", [None, True, "true", []])
async def test_invalid_host_mount_settings_explain_yaml(settings: Any) -> None:
    with pytest.raises(PrerequisiteError, match="Put its options underneath") as ex:
        await validate_compose_mounts(
            {"x-inspect_docker_sandbox": settings, "services": {"default": {}}},
            "inspect-test",
        )
    assert (
        "x-inspect_docker_sandbox:\n  unsafe_allow_writable_host_mounts: false"
        in str(ex.value)
    )


@pytest.mark.parametrize("allow", [None, "true", "false", 1, 0, "${ALLOW:-true}"])
async def test_host_mount_opt_in_requires_boolean(allow: Any) -> None:
    with pytest.raises(PrerequisiteError, match="literal boolean"):
        await validate_compose_mounts(
            {
                "x-inspect_docker_sandbox": {
                    "unsafe_allow_writable_host_mounts": allow
                },
                "services": {"default": {}},
            },
            "inspect-test",
        )


@pytest.mark.parametrize("opt_in", [False, True])
async def test_host_mount_opt_in_applies_to_every_service(opt_in: bool) -> None:
    config = {
        "x-inspect_docker_sandbox": {"unsafe_allow_writable_host_mounts": opt_in},
        "services": {
            "default": {},
            "writer": {
                "read_only": True,
                "volumes": [{"type": "bind", "source": "/host", "target": "/output"}],
            },
        },
    }
    if opt_in:
        await validate_compose_mounts(config, "inspect-test")
    else:
        with pytest.raises(
            PrerequisiteError, match="writer.*?/host -> /output.*?writable host bind"
        ):
            await validate_compose_mounts(config, "inspect-test")


@pytest.mark.parametrize(
    "volume",
    [
        {
            "driver": "local",
            "driver_opts": {"type": "none", "o": "bind", "device": "/host"},
        },
        {"external": True, "name": "existing"},
        {"name": "shared"},
        {"driver": "custom"},
    ],
)
@pytest.mark.parametrize("read_only", [False, True])
async def test_unverifiable_volumes_rejected(
    volume: dict[str, Any], read_only: bool
) -> None:
    with pytest.raises(
        PrerequisiteError, match="volume host access cannot be verified"
    ):
        await validate_compose_mounts(
            {
                "services": {
                    "default": {
                        "volumes": [
                            {
                                "type": "volume",
                                "source": "data",
                                "target": "/data",
                                "read_only": read_only,
                            }
                        ]
                    }
                },
                "volumes": {"data": volume},
            },
            "inspect-test",
        )


@pytest.mark.parametrize(
    "service",
    [
        {"volumes_from": ["container:existing:ro"]},
        {"volumes_from": ["writer"]},
        {"volume_driver": "custom"},
    ],
)
async def test_indirect_mounts_rejected(service: dict[str, Any]) -> None:
    with pytest.raises(PrerequisiteError, match="cannot be verified"):
        await validate_compose_mounts(
            {"services": {"default": service}}, "inspect-test"
        )


async def test_managed_volumes_supported_without_daemon() -> None:
    await validate_compose_mounts(
        {
            "services": {
                "default": {
                    "volumes": [
                        {"type": "volume", "source": "data", "target": "/data"},
                        {"type": "volume", "target": "/anonymous"},
                        {"type": "tmpfs", "target": "/tmp"},
                    ]
                }
            },
            "volumes": {"data": {"name": "inspect-test_data", "driver": "local"}},
        },
        "inspect-test",
    )


@pytest.fixture
def read_only_bind() -> dict[str, Any]:
    return {
        "services": {
            "default": {
                "volumes": [
                    {
                        "type": "bind",
                        "source": "/host",
                        "target": "/input",
                        "read_only": True,
                    }
                ]
            }
        }
    }


@pytest.mark.parametrize(
    "bind", [{}, {"recursive": "readonly"}, {"recursive": "disabled"}]
)
async def test_read_only_binds_supported(
    bind: dict[str, str], read_only_bind: dict[str, Any], mount_daemon: dict[str, Any]
) -> None:
    read_only_bind["services"]["default"]["volumes"][0]["bind"] = bind
    await validate_compose_mounts(read_only_bind, "inspect-test")


@pytest.mark.parametrize(
    "bind",
    [{"recursive": "writable"}, {"propagation": "rshared"}, {"propagation": "rslave"}],
)
async def test_read_only_binds_reject_writable_submounts(
    bind: dict[str, str], read_only_bind: dict[str, Any]
) -> None:
    read_only_bind["services"]["default"]["volumes"][0]["bind"] = bind
    with pytest.raises(PrerequisiteError, match="writable submounts"):
        await validate_compose_mounts(read_only_bind, "inspect-test")


@pytest.mark.parametrize(
    "unsupported, expected_diagnostic",
    [
        (
            {"ServerVersion": "24.0.6"},
            "Detected Docker Engine: 24.0.6 (unsupported)",
        ),
        (
            {"KernelVersion": "5.11.0"},
            "Detected Linux kernel: 5.11.0 (unsupported)",
        ),
        (
            {"KernelVersion": "unknown"},
            "Detected Linux kernel: unknown (unsupported)",
        ),
        ({"Runtimes": {}}, "runc (recursive read-only unsupported)"),
        ({"DefaultRuntime": "custom"}, "custom (recursive read-only unsupported)"),
    ],
)
async def test_read_only_binds_require_recursive_support(
    unsupported: dict[str, Any],
    expected_diagnostic: str,
    read_only_bind: dict[str, Any],
    mount_daemon: dict[str, Any],
) -> None:
    mount_daemon.update(unsupported)
    with pytest.raises(PrerequisiteError, match="supporting recursive read-only") as ex:
        await validate_compose_mounts(read_only_bind, "inspect-test")
    error = str(ex.value)
    assert expected_diagnostic in error
    assert f"Detected Docker Engine: {mount_daemon['ServerVersion']}" in error
    assert f"Detected Linux kernel: {mount_daemon['KernelVersion']}" in error
    assert f"Detected runtimes: {mount_daemon['DefaultRuntime']}" in error


async def test_read_only_binds_reject_legacy_compose_api(
    read_only_bind: dict[str, Any], mount_daemon: dict[str, Any]
) -> None:
    mount_daemon["ComposeVersion"] = "2.23.3"
    with pytest.raises(
        PrerequisiteError,
        match=r"Read-only host sharing requires Docker Compose >= 2\.24\.0",
    ):
        await validate_compose_mounts(read_only_bind, "inspect-test")


@pytest.mark.parametrize("api_version", ["1.43", "unknown"])
async def test_read_only_binds_reject_legacy_api_override(
    api_version: str,
    read_only_bind: dict[str, Any],
    mount_daemon: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DOCKER_API_VERSION", api_version)
    with pytest.raises(
        PrerequisiteError, match="DOCKER_API_VERSION must be 1.44 or newer"
    ):
        await validate_compose_mounts(read_only_bind, "inspect-test")


async def test_read_only_binds_accept_supported_api_override(
    read_only_bind: dict[str, Any],
    mount_daemon: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DOCKER_API_VERSION", "1.44")
    await validate_compose_mounts(read_only_bind, "inspect-test")


@pytest.mark.parametrize(
    "privileges",
    [
        {"privileged": True},
        {"cap_add": ["SYS_ADMIN"]},
        {"cap_add": ["CAP_SYS_ADMIN"]},
        {"cap_add": ["ALL"]},
    ],
)
@pytest.mark.parametrize("kind", ["bind", "configs", "secrets"])
async def test_read_only_host_binds_reject_remount_privileges(
    privileges: dict[str, Any], read_only_bind: dict[str, Any], kind: str
) -> None:
    if kind != "bind":
        read_only_bind["services"]["default"] = {kind: [{"source": "input"}]}
    read_only_bind["services"]["default"].update(privileges)
    with pytest.raises(PrerequisiteError, match="remounting host binds writable"):
        await validate_compose_mounts(read_only_bind, "inspect-test")
    read_only_bind["x-inspect_docker_sandbox"] = {
        "unsafe_allow_writable_host_mounts": True
    }
    await validate_compose_mounts(read_only_bind, "inspect-test")


@skip_if_no_docker
@pytest.mark.parametrize("allow", [True, False, "${ALLOW:-true}"])
async def test_compose_resolved_mount_opt_in(allow: bool | str, tmp_path: Path) -> None:
    config = ComposeConfig.model_validate(
        {
            "x-inspect_docker_sandbox": {"unsafe_allow_writable_host_mounts": allow},
            "services": {
                "default": {"image": "alpine", "volumes": [f"{tmp_path}:/host"]}
            },
        }
    )
    project = await ComposeProject.create(
        name=task_project_name("mount-opt-in"), config=config
    )
    try:
        if allow is True:
            assert "default" in await compose_services(project)
        else:
            with pytest.raises(PrerequisiteError):
                await compose_services(project)
    finally:
        assert project.config is not None
        Path(project.config).unlink()


@skip_if_no_docker
async def test_mount_policy_uses_resolved_sample_metadata(
    tmp_path: Path, mount_daemon: dict[str, Any]
) -> None:
    config = tmp_path / "compose.yaml"
    config.write_text(
        "services:\n  default:\n    image: alpine\n    volumes:\n      - ./data:/data:${SAMPLE_METADATA_MOUNT_MODE:-ro}\n"
    )
    for mode in ["ro", "rw"]:
        project = await ComposeProject.create(
            name="inspect-sample-mount",
            config=str(config),
            env={"SAMPLE_METADATA_MOUNT_MODE": mode},
        )
        if mode == "ro":
            assert "default" in await compose_services(project)
        else:
            with pytest.raises(PrerequisiteError, match="writable host bind"):
                await compose_services(project)


async def test_mount_validation_cancellation_cleans_up(
    tmp_path: Path, read_only_bind: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    ready = anyio.Event()
    cleaned: list[ComposeProject] = []

    async def compose_config(*args: Any, **kwargs: Any) -> ExecResult[str]:
        assert args[0] == ["config"]
        return ExecResult(
            success=True, returncode=0, stdout=yaml.safe_dump(read_only_bind), stderr=""
        )

    async def docker_info(*args: Any, **kwargs: Any) -> ExecResult[str]:
        ready.set()
        await anyio.sleep_forever()
        raise AssertionError("cancelled validation returned")

    async def cleanup(project: ComposeProject, quiet: bool) -> None:
        cleaned.append(project)

    monkeypatch.setattr(compose_module, "compose_command", compose_config)
    monkeypatch.setattr(mounts_module, "subprocess", docker_info)
    monkeypatch.setattr(docker_module, "project_cleanup", cleanup)
    monkeypatch.setattr(docker_module, "project_startup", lambda project: None)
    config = tmp_path / "compose.yaml"
    config.write_text(yaml.safe_dump(read_only_bind))

    with anyio.CancelScope() as scope:

        async def cancel_when_validating() -> None:
            await ready.wait()
            scope.cancel()

        async with anyio.create_task_group() as tg:
            tg.start_soon(cancel_when_validating)
            await DockerSandboxEnvironment.sample_init("cancel-mount", str(config), {})
    assert scope.cancel_called
    assert len(cleaned) == 1


@skip_if_no_docker
@pytest.mark.slow
@pytest.mark.parametrize("attack", ["compose", "symlink"])
async def test_host_mount_attacks_require_opt_in(attack: str, tmp_path: Path) -> None:
    """Reproduce both reports using only temporary host files and containers."""
    root = tmp_path.resolve()
    exposed = root / "exposed"
    exposed.mkdir()
    private = root / "private"
    private.mkdir()
    (private / "sentinel").write_text("private")
    (exposed / "data").mkdir()
    config_file = exposed / "compose.yaml"
    config: dict[str, Any] = {
        "services": {
            "default": {
                "image": "python:3.12-bookworm",
                "command": ["sleep", "infinity"],
                "network_mode": "none",
                "volumes": [f"{exposed}:/host", f"{exposed / 'data'}:/data:ro"],
            }
        }
    }
    config_file.write_text(yaml.safe_dump(config))
    rejected = await ComposeProject.create(
        name=task_project_name("blocked-mount"), config=str(config_file)
    )
    with pytest.raises(PrerequisiteError, match="writable host bind"):
        await compose_services(rejected)
    assert (private / "sentinel").read_text() == "private"

    config["x-inspect_docker_sandbox"] = {"unsafe_allow_writable_host_mounts": True}
    config_file.write_text(yaml.safe_dump(config))
    first = await ComposeProject.create(
        name=task_project_name("unsafe-mount"), config=str(config_file)
    )
    second = await ComposeProject.create(
        name=task_project_name("later-mount"), config=str(config_file)
    )
    try:
        await compose_up(first, await compose_services(first))
        if attack == "compose":
            modified = {
                **config,
                "services": {
                    "default": {
                        **config["services"]["default"],
                        "volumes": [f"{private}:/data:ro"],
                    }
                },
            }
            result = await compose_exec(
                ["-T", "default", "sh", "-c", "cat > /host/compose.yaml"],
                project=first,
                timeout=30,
                input=yaml.safe_dump(modified),
            )
        else:
            result = await compose_exec(
                [
                    "-T",
                    "default",
                    "sh",
                    "-c",
                    'rmdir /host/data && ln -s "$1" /host/data',
                    "sh",
                    str(private),
                ],
                project=first,
                timeout=30,
            )
        assert result.success, result.stderr
        await compose_up(second, await compose_services(second))
        result = await compose_exec(
            ["-T", "default", "cat", "/data/sentinel"], project=second, timeout=30
        )
        assert result.success, result.stderr
        assert result.stdout == "private"
    finally:
        await compose_down(second)
        await compose_down(first)


@pytest.fixture
def internet_warnings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Collect the warnings, starting with none shown yet."""
    warnings: list[str] = []
    monkeypatch.setattr(internet_module.logger, "warning", warnings.append)
    monkeypatch.setattr(internet_module, "_warned", set())
    return warnings


def _internet_config(
    service: dict[str, Any], networks: dict[str, Any] | None = None, **top: Any
) -> dict[str, Any]:
    """A resolved Compose config for project 'inspect-test' with one service."""
    return {"services": {"default": service}, "networks": networks or {}, **top}


def _internal(key: str = "default", **settings: Any) -> dict[str, Any]:
    return {key: {"name": f"inspect-test_{key}", "internal": True, **settings}}


_OPEN_NETWORK = {"default": {"name": "inspect-test_default"}}
_OFFLINE = [
    pytest.param({"network_mode": "none"}, None, id="mode-none"),
    pytest.param({"networks": {"default": None}}, _internal(), id="internal"),
    pytest.param(
        {"networks": {"default": None}}, _internal(driver="bridge"), id="bridge-driver"
    ),
    pytest.param(
        {"networks": ["a", "b"]}, _internal("a") | _internal("b"), id="two-internal"
    ),
]
_HAS_INTERNET = [
    pytest.param(
        {"networks": {"default": None}},
        _OPEN_NETWORK,
        "attached to network 'default', which is not internal",
        id="default-network",
    ),
    pytest.param(
        {"networks": {"default": None}},
        _internal(internal="true"),
        "attached to network 'default', which is not internal",
        id="internal-not-boolean",
    ),
    pytest.param(
        {"networks": {"sandbox": None, "egress": None}},
        _internal("sandbox") | {"egress": {"name": "inspect-test_egress"}},
        "attached to network 'egress', which is not internal",
        id="internal-and-open",
    ),
    pytest.param(
        {"networks": {"shared": None, "default": None}},
        {"shared": {"name": "shared", "external": True}} | _OPEN_NETWORK,
        "attached to network 'default', which is not internal",
        id="unverifiable-and-open",
    ),
    pytest.param(
        {"networks": {"default": {"driver_opts": {"opt": "1"}}}},
        _OPEN_NETWORK,
        "attached to network 'default', which is not internal",
        id="attachment-options-on-open-network",
    ),
    pytest.param({"network_mode": "host"}, None, "network_mode: host", id="host"),
    pytest.param(
        {"network_mode": "bridge"}, None, "shared bridge network", id="bridge"
    ),
    pytest.param(
        {"network_mode": "default"}, None, "shared bridge network", id="default-mode"
    ),
]
_UNVERIFIABLE = [
    pytest.param(
        {"network_mode": "container:other"},
        None,
        "shares another container's network, which Inspect can't check",
        id="container",
    ),
    pytest.param(
        {"network_mode": "my-network"},
        None,
        "network_mode: my-network joins a network by name, which Inspect can't",
        id="network-name",
    ),
    pytest.param(
        {"network_mode": "service:missing"}, None, "can't be resolved", id="no-service"
    ),
    pytest.param(
        {"network_mode": "service:default"}, None, "can't be resolved", id="cycle"
    ),
    pytest.param({}, None, "no network settings", id="no-settings"),
    pytest.param(
        {"networks": {"default": None}}, None, "is not defined", id="undefined"
    ),
    pytest.param(
        {"networks": {"default": None}},
        {"default": {"name": "shared", "external": True, "internal": True}},
        "network 'default' is external",
        id="external",
    ),
    pytest.param(
        {"networks": {"default": None}},
        {"default": {"name": "shared", "internal": True}},
        "network 'default' has a custom name",
        id="custom-name",
    ),
    pytest.param(
        {"networks": {"default": None}},
        _internal(driver="macvlan"),
        "network 'default' uses the 'macvlan' driver",
        id="driver",
    ),
    pytest.param(
        {"networks": {"default": None}},
        _internal(driver_opts={"com.docker.network.bridge.name": "br0"}),
        "network 'default' sets driver options",
        id="driver-options",
    ),
    pytest.param(
        {"networks": {"default": {"driver_opts": {"opt": "1"}}}},
        _internal(),
        "its attachment to network 'default' sets driver options",
        id="attachment-driver-options",
    ),
    # without a parent interface an ipvlan network is isolated
    pytest.param(
        {"networks": {"default": None}},
        {"default": {"name": "inspect-test_default", "driver": "ipvlan"}},
        "network 'default' is not internal and uses the 'ipvlan' driver",
        id="open-driver",
    ),
    pytest.param(
        {"networks": {"default": None}},
        {
            "default": {
                "name": "inspect-test_default",
                "driver_opts": {
                    "com.docker.network.bridge.enable_ip_masquerade": "false"
                },
            }
        },
        "network 'default' is not internal and sets driver options",
        id="open-driver-options",
    ),
    pytest.param(
        {"networks": {"default": None}},
        {"default": {"name": "shared"}},
        "network 'default' is not internal and has a custom name",
        id="open-custom-name",
    ),
]


@pytest.mark.parametrize(("service", "networks"), _OFFLINE)
@pytest.mark.parametrize("settings", [{}, {"allow_internet": False}])
def test_services_without_internet_need_no_opt_in(
    service: dict[str, Any],
    networks: dict[str, Any] | None,
    settings: dict[str, Any],
    internet_warnings: list[str],
) -> None:
    config = _internet_config(
        service, networks, **{"x-inspect_docker_sandbox": settings}
    )
    validate_compose_internet_access(config, "inspect-test", task_name="task")
    assert internet_warnings == []


@pytest.mark.parametrize(("service", "networks", "reason"), _HAS_INTERNET)
@pytest.mark.parametrize("settings", [{}, {"project_prefix": "ws"}])
def test_internet_access_without_opt_in_warns(
    service: dict[str, Any],
    networks: dict[str, Any] | None,
    reason: str,
    settings: dict[str, Any],
    internet_warnings: list[str],
) -> None:
    config = _internet_config(
        service, networks, **{"x-inspect_docker_sandbox": settings}
    )
    validate_compose_internet_access(config, "inspect-test", task_name="task")
    [warning] = internet_warnings
    assert "Docker service 'default' of task 'task' has internet access" in warning
    assert reason in warning
    assert "set network_mode: none on the service" in warning
    assert (
        "at the top level of the task's Compose configuration:\n\n"
        "    x-inspect_docker_sandbox:\n      allow_internet: true"
    ) in warning


@pytest.mark.parametrize(("service", "networks", "reason"), _UNVERIFIABLE)
def test_unverifiable_networking_without_opt_in_warns(
    service: dict[str, Any],
    networks: dict[str, Any] | None,
    reason: str,
    internet_warnings: list[str],
) -> None:
    validate_compose_internet_access(
        _internet_config(service, networks), "inspect-test", task_name="task"
    )
    [warning] = internet_warnings
    assert "Docker service 'default' of task 'task' may have internet access" in warning
    assert reason in warning


@pytest.mark.parametrize(
    ("service", "networks", "reason"), _HAS_INTERNET + _UNVERIFIABLE
)
def test_internet_opt_in_set_to_false_rejects_possible_internet_access(
    service: dict[str, Any],
    networks: dict[str, Any] | None,
    reason: str,
    internet_warnings: list[str],
) -> None:
    config = _internet_config(
        service, networks, **{"x-inspect_docker_sandbox": {"allow_internet": False}}
    )
    with pytest.raises(PrerequisiteError, match="sets allow_internet: false") as ex:
        validate_compose_internet_access(config, "inspect-test", task_name="task")
    assert reason in str(ex.value)
    assert "Docker service 'default' of task 'task'" in str(ex.value)
    assert internet_warnings == []


@pytest.mark.parametrize(
    ("service", "networks", "reason"), _HAS_INTERNET + _UNVERIFIABLE
)
def test_internet_opt_in_allows_any_networking(
    service: dict[str, Any],
    networks: dict[str, Any] | None,
    reason: str,
    internet_warnings: list[str],
) -> None:
    config = _internet_config(
        service, networks, **{"x-inspect_docker_sandbox": {"allow_internet": True}}
    )
    validate_compose_internet_access(config, "inspect-test", task_name="task")
    assert internet_warnings == []


@pytest.mark.parametrize("allow", [None, "true", "false", 1, 0, "${ALLOW:-true}"])
def test_internet_opt_in_requires_boolean(allow: Any) -> None:
    config = _internet_config(
        {"network_mode": "none"},
        **{"x-inspect_docker_sandbox": {"allow_internet": allow}},
    )
    with pytest.raises(
        PrerequisiteError,
        match="allow_internet of task 'task' must be a literal boolean",
    ):
        validate_compose_internet_access(config, "inspect-test", task_name="task")
    with pytest.raises(
        PrerequisiteError,
        match="allow_internet in /evals/compose.yaml must be a literal boolean",
    ):
        validate_compose_internet_access(config, "inspect-test", "/evals/compose.yaml")


def test_shared_service_network_follows_the_other_service(
    internet_warnings: list[str],
) -> None:
    config: dict[str, Any] = {
        "services": {
            "default": {"network_mode": "service:proxy"},
            "proxy": {"network_mode": "service:vpn"},
            "vpn": {"networks": {"default": None}},
        },
        "networks": _internal(),
    }
    validate_compose_internet_access(config, "inspect-test", task_name="task")
    assert internet_warnings == []

    config["services"]["vpn"] = {"network_mode": "host"}
    validate_compose_internet_access(config, "inspect-test", task_name="task")
    assert "Docker service 'default' of task 'task' has" in internet_warnings[0]
    assert "shares the network of service 'proxy'" in internet_warnings[0]
    assert "network_mode: host" in internet_warnings[0]

    config["services"]["vpn"] = {"network_mode": "container:other"}
    validate_compose_internet_access(config, "inspect-test", task_name="other")
    assert "Docker service 'default' of task 'other' may have" in internet_warnings[1]
    assert "shares the network of service 'proxy'" in internet_warnings[1]


def test_internet_access_report_names_file_and_every_service(
    internet_warnings: list[str],
) -> None:
    config = {
        "services": {
            "default": {"network_mode": "container:other"},
            "proxy": {"networks": {"default": None}},
            "offline": {"network_mode": "none"},
        },
        "networks": _OPEN_NETWORK,
    }
    validate_compose_internet_access(
        config, "inspect-test", "/evals/ctf/compose.yaml", "ctf"
    )
    [warning] = internet_warnings
    assert (
        "Docker service 'proxy' in /evals/ctf/compose.yaml has internet access"
        in warning
    )
    assert "Other services to check: 'default'." in warning
    assert "set network_mode: none on each of these services" in warning
    assert "at the top level of the Compose file:" in warning
    assert "'offline'" not in warning


def _sample_config(project: str, **service: Any) -> dict[str, Any]:
    """A service on its project's default network, or with other settings."""
    return _internet_config(
        service or {"networks": {"default": None}},
        {"default": {"name": f"{project}_default"}},
    )


def test_internet_access_warns_once_for_each_task(
    internet_warnings: list[str],
) -> None:
    # a task can write a Compose file per sample, and each sample has its own project
    for sample in ["1", "2"]:
        project = f"inspect-swe-i{sample}"
        validate_compose_internet_access(
            _sample_config(project), project, f"/cache/{sample}-compose.yaml", "swe"
        )
    [warning] = internet_warnings
    assert "in /cache/1-compose.yaml has internet access" in warning

    # another task with the same finding is reported too, with its own file
    validate_compose_internet_access(
        _sample_config("inspect-ctf-i3"), "inspect-ctf-i3", "/ctf/compose.yaml", "ctf"
    )
    assert len(internet_warnings) == 2
    assert "in /ctf/compose.yaml has internet access" in internet_warnings[1]

    # another finding in the first task is not, so the warnings stay bounded
    validate_compose_internet_access(
        _sample_config("inspect-swe-i4", network_mode="host"),
        "inspect-swe-i4",
        "/cache/4-compose.yaml",
        "swe",
    )
    assert len(internet_warnings) == 2


def test_internet_access_warning_waits_for_a_sample_with_a_finding(
    internet_warnings: list[str],
) -> None:
    validate_compose_internet_access(
        _sample_config("inspect-mix-i1", network_mode="none"),
        "inspect-mix-i1",
        "/mix/offline.yaml",
        "mix",
    )
    assert internet_warnings == []

    validate_compose_internet_access(
        _sample_config("inspect-mix-i2"), "inspect-mix-i2", "/mix/online.yaml", "mix"
    )
    [warning] = internet_warnings
    assert "in /mix/online.yaml has internet access" in warning


def test_internet_access_warning_names_the_task_without_a_compose_file(
    internet_warnings: list[str],
) -> None:
    validate_compose_internet_access(
        _sample_config("inspect-ctf-i1"), "inspect-ctf-i1", task_name="ctf"
    )
    [warning] = internet_warnings
    assert "Docker service 'default' of task 'ctf' has internet access" in warning


@pytest.mark.parametrize("allow", [None, False])
def test_internet_access_at_task_startup_only_raises(
    allow: bool | None, internet_warnings: list[str]
) -> None:
    # a run's tasks share their startup, which is not for any one task
    config = _sample_config("inspect-startup-i1")
    if allow is None:
        validate_compose_internet_access(config, "inspect-startup-i1", "/c.yaml")
    else:
        config["x-inspect_docker_sandbox"] = {"allow_internet": allow}
        with pytest.raises(PrerequisiteError, match="in /c.yaml has internet access"):
            validate_compose_internet_access(config, "inspect-startup-i1", "/c.yaml")
    assert internet_warnings == []


def test_generated_compose_file_recognized_through_linked_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "data", target_is_directory=True)
    monkeypatch.setattr(compose_module, "auto_compose_dir", lambda: tmp_path / "link")

    def compose_file(path: Path) -> str | None:
        project = ComposeProject("inspect-test", str(path), None, None, None)
        return compose_module._user_compose_file(project)

    # Inspect writes its generated files to the resolved directory
    assert compose_file(tmp_path / "data" / "inspect-test.yaml") is None
    assert compose_file(tmp_path / "compose.yaml") == str(tmp_path / "compose.yaml")


_COMPOSE_SERVICE = "services:\n  default:\n    image: alpine\n"


@skip_if_no_docker
@pytest.mark.parametrize(
    ("compose", "reason"),
    [
        pytest.param(_COMPOSE_SERVICE, "which is not internal", id="no-network-keys"),
        pytest.param(
            _COMPOSE_SERVICE + "    networks: [default]\n",
            "which is not internal",
            id="default-network-listed",
        ),
        pytest.param(
            _COMPOSE_SERVICE + "networks:\n  default:\n    internal: false\n",
            "which is not internal",
            id="internal-false",
        ),
        pytest.param(
            _COMPOSE_SERVICE + "    network_mode: bridge\n",
            "shared bridge network",
            id="bridge",
        ),
        pytest.param(
            _COMPOSE_SERVICE
            + "networks:\n  default:\n    external: true\n    name: shared\n",
            "is external",
            id="external",
        ),
        pytest.param(_COMPOSE_SERVICE + "    network_mode: none\n", None, id="none"),
        pytest.param(
            _COMPOSE_SERVICE + "networks:\n  default:\n    internal: true\n",
            None,
            id="internal",
        ),
        pytest.param(
            _COMPOSE_SERVICE
            + "    networks:\n      default:\n        driver_opts:\n"
            + "          com.docker.network.endpoint.sysctls: "
            + "net.ipv4.conf.IFNAME.log_martians=1\n"
            + "networks:\n  default:\n    internal: true\n",
            "its attachment to network 'default' sets driver options",
            id="attachment-driver-options",
        ),
        pytest.param(
            _COMPOSE_SERVICE + "networks:\n  default:\n    driver: ipvlan\n",
            "is not internal and uses the 'ipvlan' driver",
            id="ipvlan",
        ),
        pytest.param(
            "x-inspect_docker_sandbox:\n  allow_internet: true\n" + _COMPOSE_SERVICE,
            None,
            id="opt-in",
        ),
    ],
)
async def test_compose_resolved_internet_access(
    compose: str, reason: str | None, tmp_path: Path, internet_warnings: list[str]
) -> None:
    config = tmp_path / "compose.yaml"
    config.write_text(compose)
    project = await ComposeProject.create(
        name="inspect-internet", config=str(config), task_name="internet"
    )
    assert "default" in await compose_services(project)
    if reason is None:
        assert internet_warnings == []
    else:
        [warning] = internet_warnings
        assert reason in warning
        assert f"in {project.config}" in warning


@skip_if_no_docker
async def test_compose_config_internet_access_omits_generated_file(
    internet_warnings: list[str],
) -> None:
    project = await ComposeProject.create(
        name=task_project_name("internet"),
        config=ComposeConfig.model_validate(
            {"services": {"default": {"image": "alpine"}}}
        ),
        task_name="internet",
    )
    try:
        await compose_services(project)
    finally:
        assert project.config is not None
        Path(project.config).unlink()
    [warning] = internet_warnings
    assert "Docker service 'default' of task 'internet' has internet access" in warning


@skip_if_no_docker
@pytest.mark.parametrize(
    ("allow", "error"),
    [("false", "sets allow_internet: false"), ("${ALLOW:-true}", "literal boolean")],
)
async def test_compose_resolved_internet_opt_in_rejected(
    allow: str, error: str, tmp_path: Path
) -> None:
    config = tmp_path / "compose.yaml"
    config.write_text(
        f"x-inspect_docker_sandbox:\n  allow_internet: {allow}\n" + _COMPOSE_SERVICE
    )
    project = await ComposeProject.create(name="inspect-internet", config=str(config))
    with pytest.raises(PrerequisiteError, match=error):
        await compose_services(project)


@skip_if_no_docker
@pytest.mark.slow
async def test_docker_sandbox_warns_about_internet_access_when_a_sample_starts(
    request: pytest.FixtureRequest, tmp_path: Path, internet_warnings: list[str]
) -> None:
    task_name = f"{__name__}_{request.node.name}"
    config = (tmp_path / "compose.yaml").resolve().as_posix()
    Path(config).write_text(
        "services:\n  default:\n    image: python:3.12-bookworm\n"
        "    init: true\n    command: tail -f /dev/null\n"
    )

    await DockerSandboxEnvironment.task_init(task_name=task_name, config=config)
    assert internet_warnings == []
    environments = await DockerSandboxEnvironment.sample_init(
        task_name=task_name, config=config, metadata={}
    )
    try:
        [warning] = internet_warnings
        assert f"Docker service 'default' in {config} has internet access" in warning
    finally:
        await DockerSandboxEnvironment.sample_cleanup(
            task_name=task_name,
            config=config,
            environments=environments,
            interrupted=False,
        )
        await DockerSandboxEnvironment.task_cleanup(
            task_name=task_name, config=config, cleanup=True
        )


@skip_if_no_docker
@pytest.mark.slow
async def test_read_only_host_and_managed_volume_runtime(tmp_path: Path) -> None:
    (tmp_path / "sentinel").write_text("input")
    config = ComposeConfig.model_validate(
        {
            "services": {
                "default": {
                    "image": "python:3.12-bookworm",
                    "command": ["sleep", "infinity"],
                    "network_mode": "none",
                    "volumes": [f"{tmp_path.resolve()}:/input:ro", "output:/output"],
                }
            },
            "volumes": {"output": {}},
        }
    )
    project = await ComposeProject.create(
        name=task_project_name("safe-mounts"), config=config
    )
    try:
        await compose_up(project, await compose_services(project))
        result = await compose_exec(
            ["-T", "default", "cat", "/input/sentinel"], project=project, timeout=30
        )
        assert result.success and result.stdout == "input"
        result = await compose_exec(
            ["-T", "default", "touch", "/input/new"], project=project, timeout=30
        )
        assert not result.success
        assert not (tmp_path / "new").exists()
        result = await compose_exec(
            ["-T", "default", "touch", "/output/new"], project=project, timeout=30
        )
        assert result.success, result.stderr
    finally:
        await compose_down(project)
        assert project.config is not None
        Path(project.config).unlink()


@skip_if_no_docker
@pytest.mark.slow
async def test_docker_sandbox_with_compose_config(request) -> None:
    """Test that DockerSandboxEnvironment works with ComposeConfig objects."""
    task_name = f"{__name__}_{request.node.name}"

    config = ComposeConfig(
        services={
            "default": ComposeService(
                image="python:3.12-bookworm",
                init=True,
                command="tail -f /dev/null",
                network_mode="none",
            )
        }
    )

    await DockerSandboxEnvironment.task_init(task_name=task_name, config=config)
    envs_dict = await DockerSandboxEnvironment.sample_init(
        task_name=task_name, config=config, metadata={}
    )

    try:
        sandbox_env = envs_dict["default"]

        # Verify we can execute commands in the sandbox
        result = await sandbox_env.exec(["echo", "hello"])
        assert result.success
        assert result.stdout.strip() == "hello"
    finally:
        await DockerSandboxEnvironment.sample_cleanup(
            task_name=task_name,
            config=config,
            environments=envs_dict,
            interrupted=False,
        )
        await DockerSandboxEnvironment.task_cleanup(
            task_name=task_name, config=config, cleanup=True
        )


async def _project_containers(project_name: str) -> list[str]:
    """IDs of a Compose project's containers, found by label rather than name."""
    result = await anyio.run_process(
        [
            "docker",
            "ps",
            "--all",
            "--quiet",
            "--filter",
            f"label=com.docker.compose.project={project_name}",
        ]
    )
    return result.stdout.decode().split()


@skip_if_no_docker
@pytest.mark.slow
@pytest.mark.parametrize("kind", ["compose_file", "compose_config"])
async def test_docker_project_prefix_names_and_cleanup(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a prefix, the sandbox sees neither "inspect" nor the task name.

    After a failed ``compose down`` the project is still cleaned up by name.
    For a ``ComposeConfig`` Inspect has by then removed the generated file, so
    this relies on Docker still reporting that file's path.
    """

    def data_dir(subdir: str | None) -> Path:
        path = tmp_path / "data" / (subdir or "")
        path.mkdir(parents=True, exist_ok=True)
        return path

    # cli_cleanup sweeps the auto-compose directory and falls back to a config
    # in the working directory, so keep both to this test
    monkeypatch.setattr(config_module, "inspect_data_dir", data_dir)
    (tmp_path / "cwd").mkdir()
    monkeypatch.chdir(tmp_path / "cwd")

    compose = {
        "x-inspect_docker_sandbox": {"project_prefix": "ws"},
        "services": {
            "default": {
                "image": "python:3.12-bookworm",
                "init": True,
                "command": "tail -f /dev/null",
                "network_mode": "none",
                "volumes": ["data:/data"],
            }
        },
        "volumes": {"data": {}},
    }
    config: str | ComposeConfig
    if kind == "compose_file":
        compose_file = tmp_path / "compose.yaml"
        compose_file.write_text(yaml.safe_dump(compose))
        config = compose_file.as_posix()
    else:
        config = ComposeConfig.model_validate(compose)

    task_name = "secret_task"
    await DockerSandboxEnvironment.task_init(task_name=task_name, config=config)
    environments = await DockerSandboxEnvironment.sample_init(
        task_name=task_name, config=config, metadata={}
    )
    sandbox = environments["default"].as_type(DockerSandboxEnvironment)
    project = sandbox._project
    try:
        assert re.fullmatch(r"ws-i[0-9a-z]{16}", project.name)

        # the mount table shows the volume's host path, which has its name
        result = await sandbox.exec(["cat", "/proc/self/mountinfo"])
        assert result.success, result.stderr
        (data_mount,) = [
            line for line in result.stdout.splitlines() if " /data " in line
        ]
        assert f"{project.name}_data" in data_mount
        assert "inspect" not in data_mount
        assert "secret" not in data_mount

        compose_command = compose_module.compose_command

        async def failing_down(command: list[str], **kwargs: Any) -> ExecResult[str]:
            if command[0] == "down":
                raise TimeoutError()
            return await compose_command(command, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(compose_module, "compose_command", failing_down)
            await DockerSandboxEnvironment.sample_cleanup(
                task_name=task_name,
                config=config,
                environments=environments,
                interrupted=False,
            )
            await DockerSandboxEnvironment.task_cleanup(
                task_name=task_name, config=config, cleanup=True
            )
        assert await _project_containers(project.name)
        if kind == "compose_config":
            assert project.config is not None
            assert not Path(project.config).exists()

        await DockerSandboxEnvironment.cli_cleanup(project.name)
        assert not await _project_containers(project.name)
    finally:
        # by exact name, in case an assertion failed before the cleanup above
        await anyio.run_process(
            ["docker", "compose", "-p", project.name, "down", "--timeout", "0"],
            check=False,
        )
        await anyio.run_process(
            ["docker", "volume", "rm", "--force", f"{project.name}_data"],
            check=False,
        )


@skip_if_no_docker
@pytest.mark.slow
async def test_docker_fails_when_only_compose_reads_the_project_prefix(
    tmp_path: Path,
) -> None:
    """Compose merges the documents of a file that PyYAML cannot load as one."""
    compose_file = tmp_path / "compose.yaml"
    compose_file.write_text(
        "x-inspect_docker_sandbox:\n"
        "  project_prefix: ws\n"
        "services:\n"
        "  default:\n"
        "    image: python:3.12-bookworm\n"
        "    command: tail -f /dev/null\n"
        "    network_mode: none\n"
        "---\n"
        "services:\n"
        "  default:\n"
        "    environment:\n"
        "      A: b\n"
    )
    config = compose_file.as_posix()
    assert compose_project_prefix(config) is None
    try:
        with pytest.raises(PrerequisiteError, match="does not match"):
            await DockerSandboxEnvironment.task_init(
                task_name="secret_task", config=config
            )
    finally:
        await DockerSandboxEnvironment.task_cleanup(
            task_name="secret_task", config=config, cleanup=True
        )


@skip_if_no_docker
async def test_compose_config_hashable():
    """Test that ComposeConfig is hashable and can be used in sets."""
    config1 = ComposeConfig(
        services={
            "default": ComposeService(
                image="python:3.12-bookworm",
                init=True,
                command="tail -f /dev/null",
                network_mode="none",
            )
        }
    )

    config2 = ComposeConfig(
        services={
            "default": ComposeService(
                image="python:3.12-bookworm",
                init=True,
                command="tail -f /dev/null",
                network_mode="none",
            )
        }
    )

    config3 = ComposeConfig(
        services={
            "default": ComposeService(
                image="python:3.13-bookworm",  # Different image
                init=True,
                command="tail -f /dev/null",
                network_mode="none",
            )
        }
    )

    # Test hashability
    hash1 = hash(config1)
    hash2 = hash(config2)
    hash3 = hash(config3)

    # Same content should have same hash
    assert hash1 == hash2
    # Different content should have different hash
    assert hash1 != hash3

    # Test equality
    assert config1 == config2
    assert config1 != config3

    # Test use in set
    config_set = {config1, config2, config3}
    assert len(config_set) == 2  # config1 and config2 are equal


@skip_if_no_docker
async def test_compose_config_with_extensions(request) -> None:
    """Test that ComposeConfig preserves x- extension fields."""
    task_name = f"{__name__}_{request.node.name}"

    # Create a ComposeService with x-default extension
    service = ComposeService(
        image="python:3.12-bookworm",
        init=True,
        command="tail -f /dev/null",
        network_mode="none",
        **{"x-default": True},  # type: ignore
    )

    config = ComposeConfig(services={"myservice": service})
    project = await ComposeProject.create(name=task_name, config=config)

    try:
        # Verify the generated YAML contains the x-default extension
        # The field is serialized with its alias "x-default" due to by_alias=True
        with open(project.config, "r") as f:  # type: ignore
            content = f.read()
            # Check that x-default is present
            assert "x-default: true" in content
    finally:
        if project.config and os.path.exists(project.config):
            os.unlink(project.config)
