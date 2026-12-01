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

    @classmethod
    async def create(
        cls,
        name: str,
        config: SandboxEnvironmentConfigType | None,
        *,
        sample_id: int | str | None = None,
        epoch: int | None = None,
        env: dict[str, str] | None = None,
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
        return ComposeProject(name, config, sample_id=sample_id, epoch=epoch, env=env)

    def __init__(
        self,
        name: str,
        config: str | None,
        sample_id: int | str | None,
        epoch: int | None,
        env: dict[str, str] | None,
    ) -> None:
        self.name = name
        self.config = config
        self.sample_id = sample_id
        self.epoch = epoch
        self.env = env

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
_PROJECT_PREFIX_PATTERN = r"[a-z\d](?:[a-z\d_-]*[a-z\d])?"


def compose_project_prefix(config: SandboxEnvironmentConfigType | None) -> str | None:
    """Read ``x-inspect_docker_sandbox.project_prefix`` from a sandbox config.

    The prefix is read from the Compose file as written (or from a
    ``ComposeConfig``'s extensions), before Compose interpolation, so it must
    be a literal. A Dockerfile, or a config with no Compose file, has no prefix.
    Neither has a Compose file that cannot be read or parsed as YAML: Compose
    reports that error itself when it loads the file.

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

    if not isinstance(data, dict):
        return None
    prefix = docker_sandbox_settings(data).get("project_prefix")
    if prefix is None:
        return None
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
    """Safe loader that accepts Compose's custom tags (``!reset``, ``!override``)."""


_ComposeYamlLoader.add_multi_constructor("!", lambda loader, suffix, node: None)


def _read_compose_yaml(file: str) -> Any:
    try:
        with open(file, "r", encoding="utf-8") as f:
            return yaml.load(f, Loader=_ComposeYamlLoader)
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None


inspect_project_pattern = r"^inspect-[a-z\d\-_]*-i[a-z\d]{6,}$"
_prefixed_project_suffix = r"-i[a-z\d]{16}"


def is_inspect_project(name: str, config_files: str | None = None) -> bool:
    """Whether a Compose project was created by Inspect.

    A project named with a ``project_prefix`` is recognized only from its own
    Compose file (``config_files``, comma separated as ``docker compose ls``
    reports them), which must declare the prefix the name starts with. Without
    a readable Compose file (or for a path containing a comma) such a project
    is not recognized.
    """
    if re.match(inspect_project_pattern, name) is not None:
        return True
    if not config_files or re.search(_prefixed_project_suffix + r"\Z", name) is None:
        return False
    for file in config_files.split(","):
        try:
            prefix = compose_project_prefix(file)
        except Exception:
            continue
        if prefix is not None and re.fullmatch(
            re.escape(prefix) + _prefixed_project_suffix, name
        ):
            return True
    return False
