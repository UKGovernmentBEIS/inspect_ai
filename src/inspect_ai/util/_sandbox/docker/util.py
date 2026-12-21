import os
import re
import secrets
from dataclasses import dataclass
from logging import getLogger
from pathlib import Path
from typing import Any

import yaml

from inspect_ai._util.error import PrerequisiteError

from ..compose import ComposeConfig, is_dockerfile
from ..environment import SandboxEnvironmentConfigType
from .config import (
    COMPOSE_DOCKERFILE_YAML,
    auto_compose_dir,
    auto_compose_file,
    docker_sandbox_settings,
    ensure_auto_compose_file,
    find_compose_file,
    resolve_compose_file,
)
from .mounts import validate_generated_host_paths

logger = getLogger(__name__)

TRACE_DOCKER = "Docker"

# Lowercase Crockford base32 avoids ambiguous letters in user-facing names.
_PROJECT_ID_ALPHABET = "0123456789abcdefghjkmnpqrstvwxyz"


@dataclass
class ComposeProject:
    name: str
    config: str | None
    sample_id: int | str | None
    epoch: int | None
    env: dict[str, str] | None
    task_name: str | None
    """The task whose sample the project runs, or None for a task's startup."""

    @classmethod
    async def create(
        cls,
        name: str,
        config: SandboxEnvironmentConfigType | None,
        *,
        sample_id: int | str | None = None,
        epoch: int | None = None,
        env: dict[str, str] | None = None,
        task_name: str | None = None,
    ) -> "ComposeProject":
        # resolve config to full path if we have one
        config_path = None
        if isinstance(config, str):
            config_path = Path(config).resolve()
        elif isinstance(config, ComposeConfig):
            data = config.model_dump(mode="json", by_alias=True, exclude_none=True)
            validate_generated_host_paths(data)
            # serialize ComposeConfig to YAML and write to auto-compose file
            config_yaml = yaml.dump(data, default_flow_style=False, sort_keys=False)
            # Use project name for unique file, resolve paths against CWD
            config = auto_compose_file(config_yaml, name, base_dir=os.getcwd())
        elif config is not None:
            raise ValueError(
                f"Unsupported config type: {type(config)}. Expected str or ComposeConfig."
            )

        # if its a Dockerfile, then config is the auto-generated .compose.yaml
        if config_path and is_dockerfile(config_path.name):
            config = auto_compose_file(
                COMPOSE_DOCKERFILE_YAML.format(dockerfile=config_path.name),
                name,
                base_dir=config_path.parent.resolve().as_posix(),
            )

        # if its another config file, just take its path
        elif config_path:
            config = config_path.as_posix()

        # no config passed, look for 'auto-config' (compose.yaml, Dockerfile, etc.)
        elif config is None:
            config = resolve_compose_file(project_name=name)

        # this could be a cleanup where docker has tracked a .compose.yaml file
        # as part of its ConfigFiles and passed it back to us -- we in the
        # meantime have cleaned it up so we re-create it here as required
        ensure_auto_compose_file(config, name)

        # return project
        return ComposeProject(
            name,
            config,
            sample_id=sample_id,
            epoch=epoch,
            env=env,
            task_name=task_name,
        )

    def __init__(
        self,
        name: str,
        config: str | None,
        sample_id: int | str | None,
        epoch: int | None,
        env: dict[str, str] | None,
        task_name: str | None = None,
    ) -> None:
        self.name = name
        self.config = config
        self.sample_id = sample_id
        self.epoch = epoch
        self.env = env
        self.task_name = task_name

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ComposeProject):
            return NotImplemented
        else:
            return self.name == other.name


def task_project_name(task: str, prefix: str | None = None) -> str:
    """Name a Compose project with 80 random bits to avoid sandbox collisions.

    Args:
        task: Task name, included in the default name.
        prefix: Validated project prefix (see ``compose_project_prefix``). When
            set, the name is ``<prefix>-i<id>`` and omits "inspect" and the task.
    """
    suffix = "".join(secrets.choice(_PROJECT_ID_ALPHABET) for _ in range(16))
    if prefix is not None:
        return f"{prefix}-i{suffix}"

    # ensure that task conforms to docker project name constraints
    task = task.lower()
    task = re.sub(r"[^a-z\d\-_]", "-", task)
    task = re.sub(r"-+", "-", task)
    if len(task) == 0:
        task = "task"

    # _- breaks docker project name constraints so we strip trailing underscores.
    return f"inspect-{task[:12].rstrip('_')}-i{suffix}"


# Keeps prefixed names no longer than default "inspect-<task>" names.
PROJECT_PREFIX_MAX_LENGTH = 20
# Compose project name characters. Ending with a letter or digit is stricter
# than Compose, for the same reason task_project_name strips trailing "_".
_PROJECT_PREFIX_PATTERN = r"[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?"
_PROJECT_PREFIX_KEY = "project_prefix"


def compose_project_prefix(config: SandboxEnvironmentConfigType | None) -> str | None:
    """Read ``x-inspect_docker_sandbox.project_prefix`` from a sandbox config.

    The prefix is read from the Compose file as written (or from a
    ``ComposeConfig``'s extensions), before Compose interpolation, so it must
    be a literal. A Dockerfile, or a config with no Compose file, has no prefix.
    A file this cannot read is treated as having no prefix: ``compose_services``
    then checks the project name against the configuration Compose resolves
    (``check_project_prefix``), before any container starts.

    Raises:
        PrerequisiteError: The prefix is not a valid Compose project name part.
    """
    if isinstance(config, ComposeConfig):
        data: Any = config.extensions
    else:
        if config is None:
            config = find_compose_file()
        if not isinstance(config, str) or is_dockerfile(Path(config).name):
            return None
        data = _read_compose_yaml(config)

    settings = data.get("x-inspect_docker_sandbox") if isinstance(data, dict) else None
    if not isinstance(settings, dict) or _PROJECT_PREFIX_KEY not in settings:
        return None
    return _validate_project_prefix(settings[_PROJECT_PREFIX_KEY])


def check_project_prefix(config: dict[str, Any], project_name: str) -> None:
    """Check a project's name against the prefix Compose resolved for it.

    ``compose_project_prefix`` names the project from the file as PyYAML reads
    it, which can differ from Compose's reading (for example, a file with
    several YAML documents). A declared prefix must be applied, so a mismatch
    fails before any container starts. A config without a prefix is not
    checked: a name with a prefix Compose does not see exposes nothing.

    Raises:
        PrerequisiteError: The prefix is invalid or does not match the name.
    """
    settings = docker_sandbox_settings(config)
    if _PROJECT_PREFIX_KEY not in settings:
        return
    prefix = _validate_project_prefix(settings[_PROJECT_PREFIX_KEY])
    if _is_prefixed_name(project_name, prefix):
        return
    raise PrerequisiteError(
        f"Docker project '{project_name}' does not match "
        "x-inspect_docker_sandbox.project_prefix as Docker Compose resolves it "
        f"({prefix!r}). Inspect reads the prefix from "
        "the Compose file before Compose loads it: set project_prefix as a "
        "literal in a single-document Compose file."
    )


def _validate_project_prefix(prefix: Any) -> str:
    if (
        not isinstance(prefix, str)
        or len(prefix) > PROJECT_PREFIX_MAX_LENGTH
        or re.fullmatch(_PROJECT_PREFIX_PATTERN, prefix) is None
    ):
        raise PrerequisiteError(
            f"Invalid x-inspect_docker_sandbox.project_prefix {prefix!r}: it must "
            f"be a literal string of 1 to {PROJECT_PREFIX_MAX_LENGTH} lowercase "
            "letters, digits, dashes and underscores that starts and ends with "
            "a letter or digit, without environment or sample metadata "
            "interpolation."
        )
    return prefix


class _ComposeYamlLoader(yaml.SafeLoader):
    """Safe loader that reads Compose's tags (``!reset``, ``!override``) as untagged."""


def _construct_untagged(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> Any:
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    return None


_ComposeYamlLoader.add_multi_constructor("!", _construct_untagged)


def _read_compose_yaml(file: str) -> Any:
    # any failure means "no prefix"; check_project_prefix catches a prefix
    # that Compose reads from the file
    try:
        with open(file, "r", encoding="utf-8") as f:
            return yaml.load(f, Loader=_ComposeYamlLoader)
    except Exception:
        return None


inspect_project_pattern = r"^inspect-[a-z\d\-_]*-i[a-z\d]{6,}$"
_prefixed_project_suffix = rf"-i[{_PROJECT_ID_ALPHABET}]{{16}}"


def _is_prefixed_name(name: str, prefix: str) -> bool:
    return re.fullmatch(re.escape(prefix) + _prefixed_project_suffix, name) is not None


def is_inspect_project(name: str, config_files: str | None = None) -> bool:
    """Whether a Compose project was created by Inspect.

    A project named with a ``project_prefix`` is recognized from the Compose
    files ``docker compose ls`` reports for it (``config_files``, comma
    separated): either Inspect's generated file for the project, which need not
    still exist, or a readable file that declares the prefix the name starts
    with.
    """
    if re.match(inspect_project_pattern, name) is not None:
        return True
    if not config_files or re.search(_prefixed_project_suffix + r"\Z", name) is None:
        return False
    generated = auto_compose_dir() / f"{name}.yaml"
    for file in dict.fromkeys([config_files, *config_files.split(",")]):
        if Path(file) == generated:
            return True
        try:
            prefix = compose_project_prefix(file)
        except PrerequisiteError:
            continue
        if prefix is not None and _is_prefixed_name(name, prefix):
            return True
    return False
