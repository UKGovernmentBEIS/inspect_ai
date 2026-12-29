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


def mcp_server_config_for_log(config: MCPServerConfigHTTP) -> MCPServerConfigHTTP:
    """Copy of `config` with credential-named headers and URL credentials redacted.

    Uses the same header-name and URL rules as model arguments. Subclasses
    retain their additional fields as given. The live config is unchanged.
    """
    from inspect_ai._util.redact import redact_credentials, redact_url

    return config.model_copy(
        update={
            "url": redact_url(config.url),
            "headers": redact_credentials(config.headers),
        }
    )


def redacted_mcp_server_names(value: Any) -> list[str]:
    """Names of saved HTTP MCP server configs whose credentials are redacted.

    Descends dicts, lists and tuples. Recognises `MCPServerConfigHTTP`
    instances and saved config dicts with type `http` or `sse` and string
    `name` and `url`; headers are optional. A header value or URL userinfo,
    query or fragment parameter equal to the marker counts, whatever its
    name: the credential-name rules can differ across Inspect versions.
    """
    from inspect_ai._util.redact import REDACTED, is_redacted_url

    if isinstance(value, MCPServerConfigHTTP):
        value = value.model_dump()
    if isinstance(value, dict):
        if (
            value.get("type") in ("http", "sse")
            and isinstance(value.get("name"), str)
            and isinstance(value.get("url"), str)
        ):
            headers = value.get("headers")
            if (
                isinstance(headers, dict) and REDACTED in headers.values()
            ) or is_redacted_url(value["url"]):
                return [value["name"]]
        return [name for v in value.values() for name in redacted_mcp_server_names(v)]
    elif isinstance(value, (list, tuple)):
        return [name for v in value for name in redacted_mcp_server_names(v)]
    else:
        return []
