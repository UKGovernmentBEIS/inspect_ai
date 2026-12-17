import importlib
import json
import typing
from collections.abc import Awaitable, Callable, Mapping, Sequence
from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypeAlias, Union, cast

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    JsonValue,
    RootModel,
    StrictInt,
    Tag,
)

from inspect_ai._util.config import parse_cli_args
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.file import exists, local_path
from inspect_ai._util.registry import is_registry_object
from inspect_ai._util.version import has_required_version
from inspect_ai.util._resource import resource

if TYPE_CHECKING:
    import inspect_sentinel._integration
    from inspect_sentinel import Protocol
    from inspect_sentinel._integration import HostEndpoints


# The shape of inspect_sentinel's `Sentinels`, so that public signatures type
# check without inspect_sentinel installed. A monitor takes (context, step) and a
# protocol (context, step, escalations), as inspect_sentinel's own types define.
SentinelFunction: TypeAlias = Callable[..., Awaitable[Any]]


class SentinelGroup(typing.Protocol):
    @property
    def functions(self) -> Sequence[SentinelFunction]: ...


Sentinel: TypeAlias = SentinelFunction | SentinelGroup

Sentinels: TypeAlias = Sentinel | Mapping[str, Sentinel] | Sequence[Sentinel]


SentinelProxy: TypeAlias = Literal["auto", "required", "off"]
"""Whether Inspect looks for a sentinel sidecar behind a model's proxy, and whether it must find one. Inspect never looks unless it is set.

Experimental: not yet a stable API; may change without notice.
"""


class SentinelEntry(BaseModel):
    """One configured monitor or protocol.

    Any key besides `name`, `params`, `version` and `meta` names a parameter of the factory whose value is nested monitors or protocols, such as `monitors` for `threshold` or `children` for `concurrent`; it holds an entry, a list of entries, or a mapping of instance names to entries, and `nested` returns them.

    Experimental: not yet a stable API; may change without notice.
    """

    model_config = ConfigDict(extra="allow")

    name: str
    """Registry name of the factory; a bare name also finds one in `inspect_sentinel`."""

    params: dict[str, Any] = Field(default_factory=dict)
    """Arguments passed to the factory, other than the nested ones."""

    version: StrictInt | None = Field(default=None, exclude_if=lambda v: v is None)
    """The factory's version as `@monitor(version=)` or `@protocol(version=)` declared it, recorded when not 0."""

    meta: dict[str, JsonValue] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    """Reserved for fields added later; readers keep it without interpreting it."""

    if not TYPE_CHECKING:
        # pydantic validates each extra as a nested layer, so an error carries
        # its location; hidden from the checker, which sees an invalid override
        __pydantic_extra__: dict[str, "SentinelConfig"] = Field(init=False)

    @property
    def nested(self) -> dict[str, "SentinelConfig"]:
        """Nested monitors or protocols, by the factory parameter they are passed as."""
        return cast(dict[str, SentinelConfig], dict(self.__pydantic_extra__ or {}))


def _layer_kind(value: object) -> str | None:
    if isinstance(value, SentinelEntry):
        return "entry"
    if isinstance(value, list):
        return "list"
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        if isinstance(mapping.get("name"), str):
            return "entry"
        if all(isinstance(v, Mapping | SentinelEntry) for v in mapping.values()):
            return "mapping"
    return None


SentinelLayer: TypeAlias = Annotated[
    Annotated[SentinelEntry, Tag("entry")]
    | Annotated[list[SentinelEntry], Field(min_length=1), Tag("list")]
    | Annotated[dict[str, SentinelEntry], Field(min_length=1), Tag("mapping")],
    Discriminator(
        _layer_kind,
        custom_error_type="sentinel_layer",
        custom_error_message="A sentinel layer is an entry with a string 'name', a list of entries, or a mapping of instance names to entries",
    ),
]


class SentinelConfig(RootModel[SentinelLayer]):
    """A sentinel configuration: one entry, a list of entries, or a mapping of instance names to entries.

    The value of the `sentinel:` key in a configuration file, and what the eval log records. A mapping is one entry when its `name` is a string, and a mapping of instance names when every value is an entry, so an instance named `name` still configures a mapping.

    Experimental: not yet a stable API; may change without notice.
    """


class SentinelEndpointConfig(BaseModel):
    """An endpoint a sentinel's monitors may call through `Host.fetch`, as the eval log records it.

    A header's value is never recorded, only its name.

    Experimental: not yet a stable API; may change without notice.
    """

    url: str
    """The address every call to this name goes to, as the operator wrote it, with `${NAME}` not replaced."""

    methods: list[str]
    """The methods a monitor may use."""

    timeout: float
    """The longest a call may take, in seconds, with every retry and wait included."""

    max_retries: int
    """How many times a failed call is sent again."""

    idempotent: bool
    """Whether a call to this endpoint is safe to send twice, whatever its method."""

    headers: list[str]
    """The names of the headers the host adds to every call."""


SentinelEndpoints: TypeAlias = str | Mapping[str, Any]
"""A YAML or JSON file's path, or a mapping of names to a URL, an `inspect_sentinel.SentinelEndpoint` or a dictionary of an endpoint's fields.

Experimental: not yet a stable API; may change without notice.
"""


SentinelEntry.model_rebuild()

SentinelRoot: TypeAlias = "Protocol"

SentinelSpec: TypeAlias = Union[
    str,
    Sentinels,
    SentinelConfig,
    Sequence[Mapping[str, Any]],
    Mapping[str, Mapping[str, Any]],
]


def sentinel_with_args(
    sentinel: str | None,
    args: tuple[str, ...] | list[str] | None,
    *,
    sentinel_source: str = "--sentinel",
    args_source: str = "--sentinel-arg",
) -> str | SentinelConfig | None:
    """A registered monitor or protocol name with `key=value` arguments, as the entry that builds it.

    The arguments become the entry's `params`, parsed like `-T` and `-S` values. A config file carries its own params, so arguments are rejected with a file, as they are without a sentinel. A path that exists is a file, as `inspect_sentinel` decides.

    Args:
        sentinel: A config file or a registered monitor or protocol name.
        args: `key=value` arguments for the named monitor or protocol.
        sentinel_source: The option or variable that gave `sentinel`, for errors.
        args_source: The option or variable that gave `args`, for errors.
    """
    if not args:
        return sentinel
    if sentinel is None:
        raise PrerequisiteError(f"{args_source} requires {sentinel_source}.")
    malformed = [arg for arg in args if "=" not in arg]
    if malformed:
        raise PrerequisiteError(f"{args_source} takes key=value, not {malformed[0]!r}.")
    if exists(local_path(sentinel)):
        raise PrerequisiteError(
            f"{args_source} cannot be used with the sentinel config file '{sentinel}'; "
            "set params in the file instead."
        )
    params: dict[str, Any] = {}
    for arg in args:
        try:
            params.update(parse_cli_args([arg]))
        except yaml.YAMLError as ex:
            raise PrerequisiteError(
                f"{args_source} {arg!r} does not have a valid YAML value: "
                f"{getattr(ex, 'problem', None) or ex}."
            ) from None
    return SentinelConfig.model_validate({"name": sentinel, "params": params})


SENTINEL_MIN_VERSION = "0.5.0"
"""The oldest inspect_sentinel that this inspect_ai works with."""


def _require_sentinel() -> None:
    try:
        importlib.import_module("inspect_sentinel._integration")
    except ImportError as ex:
        raise PrerequisiteError(
            "[bold]ERROR[/bold]: Sentinel support requires the inspect_sentinel package. "
            "Install it with:\n\n"
            "[bold]pip install inspect-sentinel[/bold]"
        ) from ex
    try:
        supported = has_required_version("inspect-sentinel", SENTINEL_MIN_VERSION)
    except PackageNotFoundError as ex:
        raise PrerequisiteError(
            "[bold]ERROR[/bold]: The installed inspect_sentinel has no package metadata, "
            "so its version can't be checked. Sentinel support requires "
            f"inspect-sentinel>={SENTINEL_MIN_VERSION}. Install it with:\n\n"
            f'[bold]pip install "inspect-sentinel>={SENTINEL_MIN_VERSION}"[/bold]'
        ) from ex
    if not supported:
        raise PrerequisiteError(
            f"[bold]ERROR[/bold]: Sentinel support requires inspect-sentinel>={SENTINEL_MIN_VERSION} "
            f"(you have version {version('inspect-sentinel')} installed). "
            "Upgrade it with:\n\n"
            f'[bold]pip install --upgrade "inspect-sentinel>={SENTINEL_MIN_VERSION}"[/bold]'
        )


def resolve_sentinel_spec(spec: SentinelSpec) -> Sentinels:
    _require_sentinel()
    from inspect_sentinel._integration import sentinel_from_config

    if isinstance(spec, str | SentinelConfig) or not _is_constructed(spec):
        sentinels: Sentinels = sentinel_from_config(cast(str | SentinelConfig, spec))
    else:
        sentinels = cast(Sentinels, spec)
    resolve_sentinel_root(sentinels)
    return sentinels


def _is_constructed(spec: object) -> bool:
    if is_registry_object(spec):
        return True
    if isinstance(spec, Mapping):
        values = list(cast(Mapping[str, object], spec).values())
    elif isinstance(spec, Sequence) and not isinstance(spec, str):
        values = list(cast(Sequence[object], spec))
    else:
        raise TypeError(
            f"sentinel must be a protocol, a list or mapping of monitors and protocols, or a configuration, not {type(spec).__name__}."
        )
    constructed = [is_registry_object(value) for value in values]
    if any(constructed) and not all(constructed):
        raise TypeError(
            "sentinel mixes constructed monitors or protocols with configuration entries."
        )
    return bool(values) and all(constructed)


def resolve_sentinel_root(sentinels: Sentinels) -> SentinelRoot:
    _require_sentinel()
    from inspect_sentinel._integration import resolve_sentinel

    return resolve_sentinel(cast("inspect_sentinel._integration.Sentinels", sentinels))


def sentinel_config(
    sentinels: Sentinels, relative_to: str | None = None
) -> SentinelConfig:
    """The configuration the eval log records for constructed sentinels.

    A sentinel's relative file reference (e.g. `human(channel=)`'s
    `"review.py:ask"`) is relative to the directory it was constructed in,
    which is the task file's directory for a task file the loader creates,
    and the caller's for an imported task factory or a sentinel attached to a
    task. The log records paths relative to the launch directory, where
    `eval_retry()` rebuilds the logged sentinel. inspect_sentinel keeps the
    file each reference resolved to at construction and records it relative
    to `relative_to`; with an inspect_sentinel without
    `config_relative_to()`, references are recorded as constructed.

    Args:
        sentinels: The constructed sentinels.
        relative_to: The directory to record file references relative to.
    """
    _require_sentinel()
    integration = importlib.import_module("inspect_sentinel._integration")
    config_relative_to = getattr(integration, "config_relative_to", None)
    if relative_to is not None and config_relative_to is not None:
        return cast(SentinelConfig, config_relative_to(sentinels, relative_to))
    return cast(SentinelConfig, integration.config_from_sentinel(sentinels))


def resolve_sentinel_endpoints(endpoints: SentinelEndpoints) -> dict[str, Any]:
    """The endpoints a file holds, or a copy of the mapping given, with each value as given."""
    _require_sentinel()
    from inspect_sentinel._integration import read_endpoints

    if isinstance(endpoints, str):
        # a `file://` URI is read by its decoded path, as it is looked for
        path = local_path(endpoints)
        if not exists(path):
            raise PrerequisiteError(
                f"The sentinel endpoints file '{endpoints}' does not exist."
            )
        try:
            return dict(read_endpoints(path))
        except ValueError as ex:
            raise PrerequisiteError(
                _endpoints_file_error(endpoints, path, ex)
            ) from None
    return dict(endpoints)


def _endpoints_file_error(file: str, path: str, ex: ValueError) -> str:
    # PyYAML's message quotes the file's text, which may hold a header's
    # value: say where it stopped, and none of what it read
    import yaml

    cause = ex.__cause__
    if not isinstance(cause, yaml.YAMLError):
        return str(ex)
    said = f"{file}: could not parse the file"
    if path.lower().endswith(".json"):
        # inspect_sentinel reads a file that isn't JSON as YAML, so the YAML
        # parser's place in a JSON file is rarely the mistake's
        try:
            json.loads(resource(path, type="file"))
        except json.JSONDecodeError as decode:
            return f"{said} as JSON: {decode.msg} (line {decode.lineno}, column {decode.colno})"
    mark = getattr(cause, "problem_mark", None)
    if mark is not None:
        where = f"line {mark.line + 1}, column {mark.column + 1}"
        # what the parser was reading when it stopped began here, as an
        # unclosed quote does, which may be lines before
        began = getattr(cause, "context_mark", None)
        if began is not None and (began.line, began.column) != (
            mark.line,
            mark.column,
        ):
            where += (
                f", in what begins at line {began.line + 1}, column {began.column + 1}"
            )
        said += f" ({where})"
    return said


def merge_sentinel_endpoints(
    *endpoints: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Merge endpoints by name, with later mappings taking priority and an endpoint replaced whole."""
    merged: dict[str, Any] = {}
    for mapping in endpoints:
        if mapping:
            merged.update(mapping)
    return merged or None


def sentinel_host_endpoints(endpoints: Mapping[str, Any]) -> "HostEndpoints":
    """The host's endpoints, with each `${NAME}` replaced from the environment and each endpoint checked."""
    _require_sentinel()
    from inspect_sentinel._integration import HostEndpoints

    try:
        return HostEndpoints(endpoints)
    except ValueError as ex:
        raise PrerequisiteError(str(ex)) from ex


def sentinel_endpoints_config(
    host: "HostEndpoints",
) -> dict[str, SentinelEndpointConfig]:
    """The endpoints as the eval log records them: each URL as written and the names of its headers."""
    return {
        name: SentinelEndpointConfig.model_validate(described)
        for name, described in host.described().items()
    }
