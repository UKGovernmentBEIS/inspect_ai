from typing import (
    Literal,
    Optional,
    TypeAlias,
)

from pydantic import BaseModel, ConfigDict, Field, model_serializer

from inspect_ai.util._json import (
    JSONSchema,
    dump_with_null_extra_fields,
    omit_additional_properties,
)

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

    # A lambda, because pydantic takes a return annotation as the JSON Schema
    # of the dump (`Any` would erase this model from the log schema). With
    # none, the schema still comes from the fields.
    _keep_null_extra_fields = model_serializer(mode="wrap")(
        lambda self, handler, info: dump_with_null_extra_fields(self, handler, info)
    )

    type: Literal["object"] = Field(default="object")
    """Params type (always 'object')"""

    properties: dict[str, ToolParam] = Field(default_factory=dict)
    """Tool function parameters."""

    required: list[str] = Field(default_factory=list)
    """List of required fields."""

    additionalProperties: Optional[JSONSchema] | bool = Field(default=False)
    """Are additional object properties allowed?"""
