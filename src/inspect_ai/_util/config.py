import json
from typing import Any

import yaml

from inspect_ai.util._resource import resource

from .error import PrerequisiteError
from .file import filesystem


def resolve_args(args: dict[str, Any] | str) -> dict[str, Any]:
    # if its a file, read as JSON or YAML
    if isinstance(args, str):
        fs = filesystem(args)
        if not fs.exists(args):
            raise PrerequisiteError(f"The config file {args} does not exist.")
        args = read_config_object(resource(args, type="file"))

    return args


def _split_commas(value: str) -> str | list[str]:
    parts = value.split(",")
    return [part.strip() for part in parts] if len(parts) > 1 else value


def parse_cli_args(
    args: tuple[str, ...] | list[str] | None,
    force_str: bool = False,
    preserve_quoted_commas: bool = False,
) -> dict[str, Any]:
    params: dict[str, Any] = dict()
    if args:
        for arg in list(args):
            parts = arg.split("=")
            if len(parts) > 1:
                key = parts[0].replace("-", "_")
                raw = "=".join(parts[1:])
                value = yaml.safe_load(raw)
                if isinstance(value, str):
                    if preserve_quoted_commas:
                        node = yaml.compose(raw, Loader=yaml.SafeLoader)
                        # Only plain unquoted scalars use the comma-separated list shorthand.
                        # Quoted YAML/JSON strings and block scalars preserve commas literally.
                        if isinstance(node, yaml.ScalarNode) and node.style is None:
                            value = _split_commas(value)
                    else:
                        value = _split_commas(value)
                params[key] = str(value) if force_str else value
    return params


def read_config_object(obj: str) -> dict[str, Any]:
    # detect json vs. yaml
    is_json = obj.strip().startswith("{")
    config = json.loads(obj) if is_json else yaml.safe_load(obj)
    if not isinstance(config, dict):
        raise ValueError(f"The config is not a valid object: {obj}")
    else:
        return config
