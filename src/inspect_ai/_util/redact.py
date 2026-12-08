"""Redaction of credentials in model args and header maps recorded in logs."""

import re
from typing import Any, Collection, Mapping

from inspect_ai.tool._tool_info import REDACTED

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
    squashed = re.sub(r"[^a-z0-9]", "", name.lower())
    return squashed.endswith(_CREDENTIAL_SUFFIXES) and not squashed.endswith(
        _NOT_CREDENTIAL_SUFFIXES
    )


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


# the userinfo of a URL is what precedes the last `@` of its authority, which
# ends at the first `/`, `?` or `#` after `//`
_URL_USERINFO = re.compile(r"^([^/?#]*//)([^/?#]*)@")


def redact_url_userinfo(url: str) -> str:
    """`url` with its `user:password@` replaced by the redaction marker."""
    return _URL_USERINFO.sub(lambda match: f"{match[1]}{REDACTED}@", url)


def is_redacted_url(url: str | None) -> bool:
    """Whether `url` has the redaction marker in place of `user:password@`."""
    match = _URL_USERINFO.match(url) if url else None
    return match is not None and match[2] == REDACTED
