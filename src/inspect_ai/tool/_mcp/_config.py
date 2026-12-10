from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class MCPServerConfig(BaseModel):
    """Configuration for MCP server."""

    model_config = ConfigDict(frozen=True)

    type: Literal["stdio", "http", "sse"]
    """Server type."""

    name: str
    """Human readable server name."""

    tools: Literal["all"] | list[str] = Field(default="all")
    """Tools to make available from server ("all" for all tools)."""


class MCPServerConfigStdio(MCPServerConfig):
    """Configuration for MCP servers with stdio interface."""

    type: Literal["stdio"] = Field(default="stdio")
    """Server type."""

    command: str
    """The executable to run to start the server."""

    args: list[str] = Field(default_factory=list)
    """Command line arguments to pass to the executable."""

    cwd: str | Path | None = Field(default=None)
    """The working directory to use when spawning the process."""

    env: dict[str, str] | None = Field(default=None)
    """The environment to use when spawning the process in addition to the platform specific set of default environment variables (e.g. "HOME", "LOGNAME", "PATH","SHELL", "TERM", and "USER" for Posix-based systems)"""


class MCPServerConfigHTTP(MCPServerConfig):
    """Conifguration for MCP servers with HTTP interface."""

    type: Literal["http", "sse"]
    """Server type."""

    url: str
    """URL for remote server."""

    headers: dict[str, str] | None = Field(default=None)
    """Headers for remote server (type "http" or "sse")"""

    @property
    def authorization_token(self) -> str | None:
        """Bearer token from the `Authorization` header, without the prefix.

        Header names are case-insensitive. The exact name `Authorization`, which
        `mcp_server_http(authorization=...)` writes, takes precedence over other
        casings of it in `headers`.
        """
        values = authorization_header_values(self.headers)
        if not values:
            return None
        authorization = (self.headers or {}).get("Authorization", values[0])
        return strip_bearer(authorization)


def authorization_header_values(headers: dict[str, str] | None) -> list[str]:
    """Values of every header named `Authorization`, in any case."""
    return [
        str(value)
        for name, value in (headers or {}).items()
        if name.lower() == "authorization"
    ]


def strip_bearer(authorization: str) -> str:
    return (
        authorization[7:]
        if authorization.upper().startswith("BEARER ")
        else authorization
    )


_MCP_SERVER_CONFIG_HTTP_FIELDS = frozenset({"type", "name", "tools", "url", "headers"})


def mcp_server_config_for_log(config: MCPServerConfigHTTP) -> MCPServerConfigHTTP:
    """`config` as an eval log records it: header values and URL credentials redacted.

    An HTTP MCP server config passed to a solver or task (for example an
    agent's `mcp_servers`) is recorded with its parameters. Its `headers` are
    credentials sent to the server, so, as for a remote MCP server tool (see
    `redact_mcp_server_options()`), every header value is recorded as the
    redaction marker with the header names kept. Credentials in its `url` are
    redacted as they are in a model base URL. The live config is unchanged.
    """
    from inspect_ai._util.redact import REDACTED, redact_url

    update: dict[str, object] = {"url": redact_url(config.url)}
    if config.headers:
        update["headers"] = {key: REDACTED for key in config.headers}
    return config.model_copy(update=update)


def is_mcp_server_config_http_dict(o: object) -> bool:
    """Whether `o` is an `MCPServerConfigHTTP` as a log records it (a dict).

    Only the exact shape `MCPServerConfigHTTP.model_dump()` gives counts: all of
    its keys and no others, with values of the config's types. Other dicts
    that happen to have a `type`, a `name` and a `url` are left alone.
    """
    if not (isinstance(o, dict) and set(o) == _MCP_SERVER_CONFIG_HTTP_FIELDS):
        return False
    tools, headers = o["tools"], o["headers"]
    return (
        o["type"] in ("http", "sse")
        and isinstance(o["name"], str)
        and isinstance(o["url"], str)
        and (
            tools == "all"
            or (isinstance(tools, list) and all(isinstance(t, str) for t in tools))
        )
        and (
            headers is None
            or (
                isinstance(headers, dict)
                and all(
                    isinstance(k, str) and isinstance(v, str)
                    for k, v in headers.items()
                )
            )
        )
    )


def mcp_server_config_dict_for_log(config: dict[str, Any]) -> dict[str, Any]:
    """A recorded `MCPServerConfigHTTP` dict redacted as `mcp_server_config_for_log()` does.

    Used for configs recorded before they were redacted, so that such a log
    reads, and is identified, as one written now. Redacting twice gives the
    same result.
    """
    from inspect_ai._util.redact import REDACTED, redact_url

    redacted = config | {"url": redact_url(config["url"])}
    if config.get("headers"):
        redacted["headers"] = {key: REDACTED for key in config["headers"]}
    return redacted


def redacted_mcp_server_names(value: Any) -> list[str]:
    """Names of the HTTP MCP server configs in `value` whose credentials are redacted.

    Descends dicts, lists and tuples. A config counts when a header value is
    the redaction marker or its URL has the marker where `redact_url()` puts
    it (a config read back from an eval log), whether it is an
    `MCPServerConfigHTTP` or the dict a log records. As with model arguments,
    a header value that is the marker itself can't be told apart from one an
    eval log redacted.
    """
    from inspect_ai._util.redact import REDACTED, has_redacted_url_credentials

    if type(value) is MCPServerConfigHTTP:
        value = value.model_dump()
    if is_mcp_server_config_http_dict(value):
        headers = value.get("headers") or {}
        if REDACTED in headers.values() or has_redacted_url_credentials(value["url"]):
            return [value["name"]]
        return []
    elif isinstance(value, dict):
        return [name for v in value.values() for name in redacted_mcp_server_names(v)]
    elif isinstance(value, (list, tuple)):
        return [name for v in value for name in redacted_mcp_server_names(v)]
    else:
        return []
