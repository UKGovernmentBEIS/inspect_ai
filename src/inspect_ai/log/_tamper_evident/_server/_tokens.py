"""The server's token file: which token may append to or read which store."""

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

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


_TOKENS = TypeAdapter(list[Token], config=ConfigDict(hide_input_in_errors=True))


def read_tokens(path: Path) -> list[Token]:
    """The token file: one JSON list of ``Token``.

    Raises:
       ValueError: The file is not a valid token file. The message names
          each bad field or entry, never a value, which may be a token.
    """
    return _TOKENS.validate_json(path.read_bytes())
