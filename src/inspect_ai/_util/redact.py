"""Redaction of credentials in the model args, header maps and URLs that logs record."""

import re
from typing import Any, Collection, Mapping, NamedTuple
from urllib.parse import unquote

REDACTED = "<redacted>"
"""Logged in place of credentials.

Never change it: a value read from a log is known to be redacted only by being
this text, and a log with another marker would have it sent as a credential.
"""

_CREDENTIAL_SUFFIXES = (
    "key",
    "token",
    "secret",
    "password",
    "auth",
    "authorization",
    "cookie",
)
_NOT_CREDENTIAL_SUFFIXES = (
    # cache and idempotency keys
    "cachekey",
    "cacheisolationkey",
    "idempotencykey",
    # tokenizer special tokens
    "bostoken",
    "eostoken",
    "unktoken",
    "septoken",
    "padtoken",
    "clstoken",
    "masktoken",
    "stoptoken",
)


def is_credential_name(name: str) -> bool:
    """Whether a model arg or header name names a credential.

    Ignoring case and non-alphanumeric characters, the name ends with a
    credential word (`auth_token`, `X-Api-Key`, `HFToken`) and is not a cache
    or idempotency key (`prompt_cache_key`, `Idempotency-Key`) or a tokenizer
    special token (`pad_token`).
    """
    squashed = _squashed(name)
    return squashed.endswith(_CREDENTIAL_SUFFIXES) and not squashed.endswith(
        _NOT_CREDENTIAL_SUFFIXES
    )


def _squashed(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def redact_credentials(
    value: Any, skip: Collection[str] = (), _credential: bool = False
) -> Any:
    """Copy of `value` with the values under credential names redacted.

    Descends dicts, lists and tuples. Every value beneath a key that
    `is_credential_name()` is replaced with the redaction marker, except
    booleans, `None` and the empty string; keys and other values are kept.
    Matching is by name only, so a credential under another name is not
    redacted. Redacting twice gives the same result.

    Args:
        value: Model args or a header map.
        skip: Keys of `value` itself whose values are kept as they are.
    """
    if isinstance(value, dict):
        return {
            k: v
            if k in skip
            else redact_credentials(
                v,
                _credential=_credential
                or (isinstance(k, str) and is_credential_name(k)),
            )
            for k, v in value.items()
        }
    elif isinstance(value, (list, tuple)):
        items = [redact_credentials(v, _credential=_credential) for v in value]
        return tuple(items) if isinstance(value, tuple) else items
    elif (
        not _credential
        or isinstance(value, (bool, type(None)))
        or (isinstance(value, str) and not value)
    ):
        return value
    else:
        return REDACTED


def redacted_names(value: Any, _name: str = "") -> list[str]:
    """Dotted names of the redacted values in `value` (model args or a header map).

    A value is redacted when it is the marker itself, whatever its name: the
    names `is_credential_name()` matches can differ from the ones matched when
    the value was redacted. Other text that contains the marker is not.
    """
    if isinstance(value, dict):
        return [
            redacted
            for k, v in value.items()
            for redacted in redacted_names(v, _name=f"{_name}.{k}" if _name else str(k))
        ]
    elif isinstance(value, (list, tuple)):
        return [redacted for v in value for redacted in redacted_names(v, _name=_name)]
    elif isinstance(value, str) and value == REDACTED:
        return [_name]
    else:
        return []


def fill_redacted(
    logged: dict[str, Any], supplied: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Copy of `logged` with its redacted values taken from `supplied`.

    Values are matched by name (ignoring case) at the same place in nested
    dicts. Nothing else in `logged` changes, and a name that only `supplied`
    has is not added. A redacted value inside a list is not filled: its items
    have no names to match.
    """
    by_name = {
        name.lower(): value
        for name, value in (supplied or {}).items()
        if isinstance(name, str)
    }
    filled: dict[str, Any] = {}
    for name, value in logged.items():
        other = by_name.get(name.lower()) if isinstance(name, str) else None
        if isinstance(value, dict) and isinstance(other, Mapping):
            filled[name] = fill_redacted(value, other)
        elif other is not None and isinstance(value, str) and value == REDACTED:
            filled[name] = other
        else:
            filled[name] = value
    return filled


# a URL's userinfo is what precedes the last `@` of its authority, which
# follows `//` and ends at the first `/`, `?` or `#`
_URL_USERINFO = re.compile(r"^([^/?#]*//)([^/?#]*)@")
# a `name=value` parameter of a query or of a fragment (see `_url_parts()`). A
# name starts after the nearest `?`, `#` or `&`, which also matches the
# parameters of a route kept in a fragment (`#/callback?code=...`). A value
# ends at the next `&`, so it can hold a `?` or a `#`.
_URL_PARAMETER = re.compile(r"(?<=[?&#])([^=&#?]*)=([^&]+)")
# a signed link's signature (`X-Amz-Signature`, `sig`, `hmac`) is its
# credential, and so is a `jwt` parameter. In a model arg or header these
# words name other things, so only URLs match them. The short forms of
# `password` are matched here too, and not in `is_credential_name()`, so that
# the names matched in model args and headers stay as they are.
_URL_CREDENTIAL_SUFFIXES = ("sig", "signature", "hmac", "jwt", "passwd", "pwd")
# a `code` parameter is an access key (Azure Functions) or an OAuth
# authorization code, and a `sign` parameter is a signature. Only the whole
# name counts, compared as the other names are (`Code`, `_code`): `postcode`,
# `error_code` and `design` name other things.
_URL_CREDENTIAL_NAMES = ("code", "sign")


def redact_url(url: str) -> str:
    """`url` with the credentials it carries replaced by the redaction marker.

    `user:password@` becomes `<redacted>@`. A parameter of the query or
    fragment keeps its name and has the marker as its value when its name
    `is_credential_name()` or, compared in the same way, ends with `sig`,
    `signature`, `hmac`, `jwt`, `passwd` or `pwd`, or is `code` or `sign`.
    Nothing else changes, and nothing is parsed or encoded again, so any
    string is accepted: a URL with no scheme or host has its parameters
    redacted.
    Matching is by name only, so a credential under another name, in a
    parameter with no name or in the path is not redacted. Redacting twice
    gives the same result.
    """
    url = _URL_USERINFO.sub(lambda match: f"{match[1]}{REDACTED}@", url)
    parts = _url_parts(url)
    return parts.start + "".join(
        _URL_PARAMETER.sub(_redacted_parameter, part)
        for part in (parts.query, parts.fragment)
    )


def is_redacted_url(url: str | None) -> bool:
    """Whether `url` has the redaction marker in place of a credential.

    That is the marker as its `user:password@` or as the value of a query or
    fragment parameter, whatever the parameter's name (see `redacted_names()`).
    The marker counts when it is percent-encoded (`%3Credacted%3E`), as it is
    once a URL has been normalised. Other text that contains the marker is not.
    """
    if not url:
        return False
    userinfo = _URL_USERINFO.match(url)
    parts = _url_parts(url)
    return (userinfo is not None and unquote(userinfo[2]) == REDACTED) or any(
        unquote(parameter[2]) == REDACTED
        for part in (parts.query, parts.fragment)
        for parameter in _URL_PARAMETER.finditer(part)
    )


class _UrlParts(NamedTuple):
    start: str
    """The text before the query."""
    query: str
    """The query with its `?`, or empty when the URL has none."""
    fragment: str
    """The fragment with its `#`, or empty when the URL has none."""


def _url_parts(url: str) -> _UrlParts:
    """`url` split at its query and its fragment.

    The fragment starts at the first `#` and the query at the first `?` before
    it.
    """
    rest, hash, fragment = url.partition("#")
    start, mark, query = rest.partition("?")
    return _UrlParts(start=start, query=mark + query, fragment=hash + fragment)


def has_redacted_url_credentials(url: str | None) -> bool:
    """Whether `redact_url()` has put the redaction marker in `url`.

    That is the marker as its `user:password@` or as the value of a query or
    fragment parameter that `redact_url()` redacts, percent-encoded or not.
    Unlike `is_redacted_url()`, the marker as the value of another parameter
    (`?label=<redacted>`) is taken as given, since `redact_url()` leaves such
    a parameter as it is.
    """
    if not url:
        return False
    userinfo = _URL_USERINFO.match(url)
    parts = _url_parts(url)
    return (userinfo is not None and unquote(userinfo[2]) == REDACTED) or any(
        unquote(parameter[2]) == REDACTED and _is_url_credential_parameter(parameter[1])
        for part in (parts.query, parts.fragment)
        for parameter in _URL_PARAMETER.finditer(part)
    )


def _is_url_credential_parameter(raw_name: str) -> bool:
    # a name is matched as a server reads it, percent-decoded (`token%5B%5D`)
    name = unquote(raw_name)
    squashed = _squashed(name)
    return (
        is_credential_name(name)
        or squashed.endswith(_URL_CREDENTIAL_SUFFIXES)
        or squashed in _URL_CREDENTIAL_NAMES
    )


def _redacted_parameter(parameter: re.Match[str]) -> str:
    if _is_url_credential_parameter(parameter[1]):
        return f"{parameter[1]}={REDACTED}"
    return parameter[0]
