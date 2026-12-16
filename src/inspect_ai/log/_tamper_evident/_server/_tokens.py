"""The server's token file: which token may append to or read which store."""

from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from .._http import STORE_NAME, TOKEN_CHARS


class Token(BaseModel):
    """One entry of the token file. A token may have more than one entry."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    """Who holds the token; for the operator only."""
    token: str = Field(pattern=f"^{TOKEN_CHARS.pattern}$")
    """A bearer token: letters, digits and ``._~+/=-`` (no trailing newline)."""
    role: Literal["append", "read"]
    """``append``: create records (the eval host). ``read``: list and read them (the checker)."""
    store: str = Field(pattern=f"^{STORE_NAME.pattern}$")
    """The one store the entry covers."""


_TOKENS = TypeAdapter(list[Token])


def read_tokens(path: Path) -> list[Token]:
    """The token file: one JSON list of ``Token``.

    Raises:
       ValueError: The file is not a valid token file. The message names
          each bad field or entry, never a value, which may be a token.
    """
    try:
        tokens = _TOKENS.validate_json(path.read_bytes())
    except ValidationError as ex:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in e['loc']) or 'file'}: {e['msg']}"
            for e in ex.errors(include_input=False, include_url=False)
        )
        raise ValueError(problems) from None
    check_one_store_per_token(tokens)
    return tokens


def check_one_store_per_token(tokens: Sequence[Token]) -> None:
    """A token value may have entries for one store only.

    A token shared across stores would let one store's holder write or
    read another.

    Raises:
       ValueError: A token has entries for more than one store. The message
          names the entries and stores, never the token.
    """
    entries: dict[str, list[int]] = {}
    for index, token in enumerate(tokens):
        entries.setdefault(token.token, []).append(index)
    shared = [
        ", ".join(f"entry {i} (store {tokens[i].store})" for i in indexes)
        for indexes in entries.values()
        if len({tokens[i].store for i in indexes}) > 1
    ]
    if shared:
        raise ValueError(
            f"a token has entries for more than one store: {'; '.join(shared)}"
        )
