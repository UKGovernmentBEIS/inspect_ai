from typing import (
    Literal,
    Optional,
    TypeAlias,
)

from pydantic import BaseModel, ConfigDict, Field

from inspect_ai.util._json import JSONSchema, omit_additional_properties

ToolParam: TypeAlias = JSONSchema
"""Description of tool parameter in JSON Schema format."""


class ToolParams(BaseModel):
    """Description of tool parameters object in JSON Schema format.

    Like `JSONSchema`, keywords without a field here (e.g. `$defs`) are kept as
    extra fields.
    """

    model_config = ConfigDict(
        extra="allow", json_schema_extra=omit_additional_properties
    )

    type: Literal["object"] = Field(default="object")
    """Params type (always 'object')"""

    properties: dict[str, ToolParam] = Field(default_factory=dict)
    """Tool function parameters."""

    required: list[str] = Field(default_factory=list)
    """List of required fields."""

    additionalProperties: Optional[JSONSchema] | bool = Field(default=False)
    """Are additional object properties allowed?"""
