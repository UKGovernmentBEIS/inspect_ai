import importlib
import sys
from pathlib import Path

import pytest
from test_helpers.tasks import empty_task

from inspect_ai._eval.loader import resolve_task_sandbox
from inspect_ai._eval.registry import task_create
from inspect_ai._eval.task.constants import (
    TASK_FILE_ATTR,
    TASK_MODULE_DIR_ATTR,
    TASK_RUN_DIR_ATTR,
)
from inspect_ai._eval.task.task import task_with
from inspect_ai._eval.task.util import task_run_dir, task_sandbox_dir
from inspect_ai.util._sandbox.environment import SandboxEnvironmentSpec


def test_local_module_attr():
    task = empty_task()
    assert getattr(task, TASK_FILE_ATTR, None)
    assert getattr(task, TASK_RUN_DIR_ATTR, None)


def _installed_package_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    package: str,
    sandbox: str,
    returns: str | None = None,
):
    """Register a task from a package imported by name, as an installed package is."""
    package_dir = tmp_path / "site" / package
    package_dir.mkdir(parents=True)
    (package_dir / "__init__.py").write_text(
        "\n".join(
            [
                "from inspect_ai import Task, task, task_with",
                "from inspect_ai.dataset import Sample",
                "from inspect_ai.util import SandboxEnvironmentSpec",
                "",
                "@task",
                "def registry_sandbox_task():",
                "    return "
                + (returns or f"Task(dataset=[Sample(input='x')], sandbox={sandbox})"),
                "",
            ]
        )
    )
    monkeypatch.syspath_prepend(str(package_dir.parent))

    # treat modules of this package as coming from an installed package
    import inspect_ai._eval.registry as eval_registry
    import inspect_ai._util.registry as util_registry

    for module in (eval_registry, util_registry):
        original = module.get_installed_package_name

        def fake(obj, original=original):
            mod = getattr(obj, "__module__", "") or ""
            return package if mod.split(".")[0] == package else original(obj)

        monkeypatch.setattr(module, "get_installed_package_name", fake)

    importlib.import_module(package)

    caller_dir = tmp_path / "caller"
    caller_dir.mkdir()
    monkeypatch.chdir(caller_dir)
    return package_dir, caller_dir, task_create(f"{package}/registry_sandbox_task")


@pytest.fixture(autouse=True)
def _cleanup_modules():
    before = set(sys.modules)
    yield
    for name in set(sys.modules) - before:
        if name.startswith("sandboxpkg"):
            del sys.modules[name]


def test_installed_package_task_implicit_sandbox_resolves_to_module_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package_dir, caller_dir, task = _installed_package_task(
        tmp_path, monkeypatch, "sandboxpkg_implicit", "'docker'"
    )
    dockerfile = package_dir / "Dockerfile"
    dockerfile.write_text("FROM python:3.11\n")

    # the task still runs in the launch directory ...
    assert getattr(task, TASK_FILE_ATTR, None) is None
    assert getattr(task, TASK_RUN_DIR_ATTR, None) is None
    assert task_run_dir(task) == caller_dir.as_posix()
    # ... but its implicit sandbox config is found next to its module
    assert getattr(task, TASK_MODULE_DIR_ATTR) == package_dir.as_posix()
    assert task_sandbox_dir(task) == package_dir.as_posix()
    sandbox = resolve_task_sandbox(task, None)
    assert sandbox is not None
    assert sandbox.config == dockerfile.as_posix()


def test_installed_package_task_relative_sandbox_config_resolves_to_module_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package_dir, _, task = _installed_package_task(
        tmp_path,
        monkeypatch,
        "sandboxpkg_relative",
        "SandboxEnvironmentSpec('docker', 'sandbox/compose.yaml')",
    )
    (package_dir / "sandbox").mkdir()
    compose = package_dir / "sandbox" / "compose.yaml"
    compose.write_text("services: {}\n")

    assert task.sandbox == SandboxEnvironmentSpec("docker", "sandbox/compose.yaml")
    sandbox = resolve_task_sandbox(task, None)
    assert sandbox is not None
    assert sandbox.config == compose.as_posix()


def _compose_in_both(package_dir: Path, caller_dir: Path) -> tuple[Path, Path]:
    """A different compose.yaml at the same relative path in both directories."""
    package_compose = package_dir / "compose.yaml"
    package_compose.write_text("name: package\n")
    caller_compose = caller_dir / "compose.yaml"
    caller_compose.write_text("name: caller\n")
    return package_compose, caller_compose


@pytest.mark.parametrize(
    "override",
    [("docker", "compose.yaml"), SandboxEnvironmentSpec("docker", "compose.yaml")],
)
def test_installed_package_task_eval_sandbox_override_resolves_to_launch_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    override: tuple[str, str] | SandboxEnvironmentSpec,
) -> None:
    """An eval-level override (CLI --sandbox, eval(sandbox=...)) names the caller's file."""
    package_dir, caller_dir, task = _installed_package_task(
        tmp_path,
        monkeypatch,
        "sandboxpkg_eval_override",
        "SandboxEnvironmentSpec('docker', 'compose.yaml')",
    )
    package_compose, caller_compose = _compose_in_both(package_dir, caller_dir)

    sandbox = resolve_task_sandbox(task, override)
    assert sandbox == SandboxEnvironmentSpec("docker", caller_compose.as_posix())
    # without the override the task keeps its own (bundled) config
    sandbox = resolve_task_sandbox(task, None)
    assert sandbox == SandboxEnvironmentSpec("docker", package_compose.as_posix())


def test_installed_package_task_task_with_sandbox_resolves_to_launch_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sandbox set with task_with() on the registered task names the caller's file."""
    package_dir, caller_dir, task = _installed_package_task(
        tmp_path,
        monkeypatch,
        "sandboxpkg_task_with",
        "SandboxEnvironmentSpec('docker', 'compose.yaml')",
    )
    _, caller_compose = _compose_in_both(package_dir, caller_dir)

    task = task_with(task, sandbox=("docker", "compose.yaml"))
    sandbox = resolve_task_sandbox(task, None)
    assert sandbox == SandboxEnvironmentSpec("docker", caller_compose.as_posix())


def test_installed_package_task_with_inside_task_body_resolves_to_module_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task_with() sandbox inside the @task body is the package's own config."""
    package_dir, caller_dir, task = _installed_package_task(
        tmp_path,
        monkeypatch,
        "sandboxpkg_task_with_body",
        "None",
        returns=(
            "task_with(Task(dataset=[Sample(input='x')]), "
            "sandbox=('docker', 'compose.yaml'))"
        ),
    )
    package_compose, _ = _compose_in_both(package_dir, caller_dir)

    sandbox = resolve_task_sandbox(task, None)
    assert sandbox == SandboxEnvironmentSpec("docker", package_compose.as_posix())


def test_installed_package_task_bare_override_of_own_type_keeps_module_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bare override of the task's own type keeps the task's config discovery."""
    package_dir, caller_dir, task = _installed_package_task(
        tmp_path, monkeypatch, "sandboxpkg_bare_override", "'docker'"
    )
    dockerfile = package_dir / "Dockerfile"
    dockerfile.write_text("FROM python:3.11\n")

    sandbox = resolve_task_sandbox(task, "docker")
    assert sandbox == SandboxEnvironmentSpec("docker", dockerfile.as_posix())
