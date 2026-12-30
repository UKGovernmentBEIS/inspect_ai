import dataclasses
import types
import typing
from copy import deepcopy
from dataclasses import MISSING, is_dataclass
from datetime import date, datetime, time
from enum import EnumMeta
from typing import (
    Any,
    Dict,
    List,
    Literal,
    NamedTuple,
    Optional,
    Set,
    Tuple,
    Type,
    TypeVar,
    Union,
    cast,
    get_args,
    get_origin,
    get_type_hints,
)

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    create_model,
    model_serializer,
)
from typing_extensions import is_typeddict

T = TypeVar("T")

JSONType = Literal["string", "integer", "number", "boolean", "array", "object", "null"]
"""Valid types within JSON schema."""


def omit_additional_properties(schema: dict[str, Any]) -> None:
    """Remove `additionalProperties` from a schema model's own JSON Schema.

    Pydantic states `extra="allow"` as `additionalProperties: true`. JSON
    Schema already allows unknown keys when `additionalProperties` is absent,
    so leaving it out means the same thing and keeps an index signature out of
    the TypeScript types generated from the log schema.
    """
    schema.pop("additionalProperties", None)


def dump_with_null_extra_fields(
    model: BaseModel, handler: SerializerFunctionWrapHandler, info: SerializationInfo
) -> Any:
    """Serialize a schema model, keeping extra fields whose value is null.

    Extra fields hold schema keywords as their author wrote them, so a null
    there is a value (e.g. `const: null`), not an unset keyword. Without this,
    `exclude_none`, which the log writers use, drops them and a schema read
    back from a log differs from the one that was sent. Only the model's own
    extra fields are put back; a null modelled field such as `default` is
    still treated as unset.
    """
    result = handler(model)
    if not (
        info.exclude_none and model.__pydantic_extra__ and isinstance(result, dict)
    ):
        return result
    include, exclude = info.include, info.exclude
    for key, value in model.__pydantic_extra__.items():
        if (
            value is None
            and key not in result
            and (include is None or key in include)
            and (exclude is None or key not in exclude)
        ):
            result[key] = None
    return result


class JSONSchema(BaseModel):
    """JSON Schema for type.

    Keywords without a field here (e.g. `oneOf`, `const`, `minItems`, `$ref`)
    are kept as extra fields, so a schema validated from a dict keeps them.
    `json_schema_dump()` leaves them out unless asked to include them.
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

    type: JSONType | list[JSONType] | None = Field(default=None)
    """JSON type of tool parameter."""

    format: str | None = Field(default=None)
    """Format of the parameter (e.g. date-time)."""

    description: str | None = Field(default=None)
    """Parameter description."""

    default: Any = Field(default=None)
    """Default value for parameter."""

    enum: list[Any] | None = Field(default=None)
    """Valid values for enum parameters."""

    items: Optional["JSONSchema"] = Field(default=None)
    """Valid type for array parameters."""

    properties: dict[str, "JSONSchema"] | None = Field(default=None)
    """Valid fields for object parametrs."""

    additionalProperties: Optional["JSONSchema"] | bool | None = Field(default=None)
    """Are additional properties allowed?"""

    anyOf: list["JSONSchema"] | None = Field(default=None)
    """Valid types for union parameters."""

    required: list[str] | None = Field(default=None)
    """Required fields for object parameters."""

    pattern: str | None = Field(default=None)
    """Regex pattern for string parameters."""

    minLength: int | None = Field(default=None)
    """Minimum length for string parameters."""

    maxLength: int | None = Field(default=None)
    """Maximum length for string parameters."""

    minimum: int | float | None = Field(default=None)
    """Minimum value for numeric parameters."""

    maximum: int | float | None = Field(default=None)
    """Maximum value for numeric parameters."""

    examples: list[Any] | None = Field(default=None)
    """Example values for the parameter."""


JSON_SCHEMA_EXTENDED_FIELDS = {
    "pattern",
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "examples",
}
"""Extended JSON Schema validation fields that some providers may not support."""


def json_schema_dump(
    schema: BaseModel,
    exclude: set[str] | None = None,
    include_extra: bool = False,
) -> dict[str, Any]:
    """Dump a JSON Schema model to a dict, excluding None values.

    Centralises the `model_dump(mode="json", exclude_none=True)` pattern used
    wherever a tool parameter or response schema is sent as JSON, and adds an
    optional *exclude* set for provider-specific field filtering. JSON mode
    converts Python values a schema can hold, such as an `Enum` or `date`
    default, to their JSON form.

    The *exclude* set is applied recursively to all nested dicts (e.g. inside
    ``properties``, ``items``, ``anyOf``), not just the top-level schema.

    Args:
        schema: A JSONSchema, ToolParams, ToolInfo, or similar Pydantic model.
        exclude: Optional set of field names to strip from the output
            (e.g. ``{"additionalProperties"}`` for providers that reject it).
        include_extra: Include schema keywords kept as extra fields because
            `JSONSchema` has no field for them (e.g. `oneOf`, `minItems`).
            Only the modelled keywords are dumped by default.

    Returns:
        Dict representation of the schema with unset (None) fields removed.
    """
    if not include_extra:
        schema = without_extra_fields(schema)
    result = schema.model_dump(mode="json", exclude_none=True)
    if exclude:
        _strip_keys_recursive(result, exclude)
    return result


def without_extra_fields(value: T) -> T:
    """Copy *value* with the extra fields of every nested model removed.

    For a schema model this leaves only the keywords `JSONSchema` has a field
    for. Lists and dicts are copied so their models can be replaced; other
    values are shared.
    """
    if isinstance(value, BaseModel):
        copy = value.model_copy()
        for name in type(value).model_fields:
            copy.__dict__[name] = without_extra_fields(getattr(value, name))
        if copy.__pydantic_extra__:
            object.__setattr__(copy, "__pydantic_extra__", {})
        return cast(T, copy)
    if isinstance(value, list):
        return cast(T, [without_extra_fields(item) for item in value])
    if isinstance(value, dict):
        return cast(T, {key: without_extra_fields(item) for key, item in value.items()})
    return value


def _strip_keys_recursive(d: dict[str, Any], keys: set[str]) -> None:
    """Remove schema *keys* from *d* and nested schema dicts recursively.

    Schema-aware: only strips keys that are JSON Schema keywords, not property
    names. The ``properties`` dict maps user-defined names to schema objects —
    its keys are never stripped, but each value (a nested schema) is recursed
    into.
    """
    for key in keys:
        d.pop(key, None)

    # Recurse into nested schema dicts (values of "properties", not its keys)
    props = d.get("properties")
    if isinstance(props, dict):
        for prop_schema in props.values():
            if isinstance(prop_schema, dict):
                _strip_keys_recursive(prop_schema, keys)

    items = d.get("items")
    if isinstance(items, dict):
        _strip_keys_recursive(items, keys)

    any_of = d.get("anyOf")
    if isinstance(any_of, list):
        for item in any_of:
            if isinstance(item, dict):
                _strip_keys_recursive(item, keys)

    additional = d.get("additionalProperties")
    if isinstance(additional, dict):
        _strip_keys_recursive(additional, keys)


def json_schema(t: Type[Any]) -> JSONSchema:
    """Provide a JSON Schema for the specified type.

    Schemas can be automatically inferred for a wide variety of
    Python class types including Pydantic BaseModel, dataclasses,
    and typed dicts.

    Args:
        t: Python type

    Returns:
        JSON Schema for type.
    """
    return _json_schema(t, frozenset())


def _json_schema(t: Type[Any], expanding: frozenset[Any]) -> JSONSchema:
    # `expanding` holds the classes whose schema is being built further up the
    # stack, so a recursive dataclass or TypedDict does not recurse forever
    origin = get_origin(t)
    args = get_args(t)

    if origin is None:
        if t is int:
            return JSONSchema(type="integer")
        elif t is float:
            return JSONSchema(type="number")
        elif t is str:
            return JSONSchema(type="string")
        elif t is bool:
            return JSONSchema(type="boolean")
        elif t is datetime:
            return JSONSchema(type="string", format="date-time")
        elif t is date:
            return JSONSchema(type="string", format="date")
        elif t is time:
            return JSONSchema(type="string", format="time")
        elif t is list or t is set:
            return JSONSchema(type="array", items=JSONSchema())
        elif t is dict:
            return JSONSchema(type="object", additionalProperties=JSONSchema())
        elif (
            is_dataclass(t)
            or is_typeddict(t)
            or (isinstance(t, type) and issubclass(t, BaseModel))
        ):
            if t in expanding:
                return JSONSchema()
            return cls_json_schema(t, expanding)
        elif isinstance(t, EnumMeta):
            enum_values = [item.value for item in t]
            # Determine the type from the enum values
            if enum_values:
                first_val = enum_values[0]
                if isinstance(first_val, str):
                    enum_type: JSONType = "string"
                elif isinstance(first_val, bool):
                    enum_type = "boolean"
                elif isinstance(first_val, int):
                    enum_type = "integer"
                elif isinstance(first_val, float):
                    enum_type = "number"
                else:
                    enum_type = "string"
                return JSONSchema(type=enum_type, enum=enum_values)
            return JSONSchema(enum=enum_values)
        elif t is type(None):
            return JSONSchema(type="null")
        else:
            return JSONSchema()
    elif (
        origin is list
        or origin is List
        or origin is tuple
        or origin is Tuple
        or origin is set
        or origin is Set
    ):
        return JSONSchema(
            type="array",
            items=_json_schema(args[0], expanding) if args else JSONSchema(),
        )
    elif origin is dict or origin is Dict:
        return JSONSchema(
            type="object",
            additionalProperties=_json_schema(args[1], expanding)
            if len(args) > 1
            else JSONSchema(),
        )
    elif origin is Union or origin is types.UnionType:
        return JSONSchema(anyOf=[_json_schema(arg, expanding) for arg in args])
    elif origin is Optional:
        return JSONSchema(
            anyOf=[_json_schema(arg, expanding) for arg in args]
            + [JSONSchema(type="null")]
        )
    elif origin is typing.Literal:
        # Determine the type from the literal values
        # All values in a Literal should be the same type
        if args:
            first_val = args[0]
            if isinstance(first_val, str):
                literal_type: JSONType = "string"
            elif isinstance(first_val, bool):
                # Note: bool must be checked before int since bool is a subclass of int
                literal_type = "boolean"
            elif isinstance(first_val, int):
                literal_type = "integer"
            elif isinstance(first_val, float):
                literal_type = "number"
            else:
                literal_type = "string"  # Default to string
            return JSONSchema(type=literal_type, enum=list(args))
        return JSONSchema(enum=list(args))

    return JSONSchema()  # Default case if we can't determine the type


def cls_json_schema(
    cls: Type[Any], expanding: frozenset[Any] = frozenset()
) -> JSONSchema:
    properties: Dict[str, JSONSchema] = {}
    required: List[str] = []
    expanding = expanding | {cls}

    if is_dataclass(cls):
        for name, (field, field_type) in dataclass_fields(cls).items():
            if not field.init:
                continue
            properties[name] = _json_schema(field_type, expanding)
            if field.default is MISSING and field.default_factory is MISSING:
                required.append(name)
    elif isinstance(cls, type) and issubclass(cls, BaseModel):
        schema = cls.model_json_schema()
        schema = resolve_schema_references(schema)
        for name, prop in schema.get("properties", {}).items():
            # Inspect generates this schema, so keep only the keywords it models
            properties[name] = without_extra_fields(JSONSchema(**prop))
        required = schema.get("required", [])
    elif is_typeddict(cls):
        annotations = get_type_hints(cls)
        for name, type_hint in annotations.items():
            properties[name] = _json_schema(type_hint, expanding)
            if name in cls.__required_keys__:
                required.append(name)

    return JSONSchema(
        type="object",
        properties=properties,
        required=required if required else None,
        additionalProperties=False,
    )


class DataclassField(NamedTuple):
    field: dataclasses.Field[Any]
    type: Any
    """The field's annotation, resolved where possible (see `dataclass_fields`)."""


def dataclass_fields(cls: Type[Any]) -> dict[str, DataclassField]:
    """Every entry in ``cls.__dataclass_fields__`` with its resolved annotation.

    ``field.type`` is the unevaluated string under PEP 563 (``from __future__
    import annotations``), so annotations are resolved with ``get_type_hints``
    as the TypedDict code paths already do. If they cannot be resolved (e.g. a
    forward reference to a name only imported under ``TYPE_CHECKING``) the raw
    ``field.type`` values are used so the dataclass is handled as before.
    """
    fields: dict[str, dataclasses.Field[Any]] = cls.__dataclass_fields__  # type: ignore
    try:
        type_hints = get_type_hints(cls)
    except (NameError, TypeError):
        type_hints = {}
    return {
        name: DataclassField(field, type_hints.get(name, field.type))
        for name, field in fields.items()
    }


def python_type_to_json_type(python_type: str | None) -> JSONType:
    match python_type:
        case "str":
            return "string"
        case "int":
            return "integer"
        case "float":
            return "number"
        case "bool":
            return "boolean"
        case "list":
            return "array"
        case "dict":
            return "object"
        case "None":
            return "null"
        # treat 'unknown' as string as anything can be converted to string
        case None:
            return "string"
        case _:
            raise ValueError(
                f"Unsupported type: {python_type} for Python to JSON conversion."
            )


def resolve_schema_references(schema: dict[str, Any]) -> dict[str, Any]:
    """Resolve all $ref references in a JSON schema by inlining the definitions.

    Returns a new schema with every ``#/$defs/`` reference replaced by the
    corresponding definition.  When a recursive definition is encountered the
    cycle guard leaves the ``$ref`` in place; use
    :func:`resolve_schema_references_safe` at call sites that must subsequently
    validate against the result.

    Per-definition memoisation prevents the exponential work that would
    otherwise occur when multiple properties reference the same definition.
    """
    schema = deepcopy(schema)
    definitions = schema.pop("$defs", {})
    # Cache resolved definitions to avoid repeated deep-copies (and exponential
    # blowup when several properties reference the same definition).
    cache: dict[str, Any] = {}

    def _resolve_refs(obj: Any, expanding: frozenset[str] = frozenset()) -> Any:
        if isinstance(obj, dict):
            # "$ref" can also be a property name, whose value is a schema
            ref = obj.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                ref_key = ref.split("/")[-1]
                if ref_key in definitions:
                    if ref_key not in expanding:
                        # Resolve at most once per definition (empty expanding
                        # set means we are at the top-level call path).
                        if ref_key not in cache:
                            cache[ref_key] = _resolve_refs(
                                deepcopy(definitions[ref_key]),
                                expanding | {ref_key},
                            )
                        resolved = deepcopy(cache[ref_key])
                    else:
                        # Self-referential: return a shallow copy of the
                        # original definition so the caller can detect the
                        # remaining $ref and fall back if needed.
                        resolved = deepcopy(definitions[ref_key])

                    # Merge in the current object fields (they take priority)
                    # e.g. {"$ref": "#/$defs/T", "description": "override"}
                    # keeps the override description from the ref site.
                    return resolved | {k: o for k, o in obj.items() if k != "$ref"}

            # Process all entries in the dictionary
            return {k: _resolve_refs(v, expanding) for k, v in obj.items()}
        elif isinstance(obj, list):
            return [_resolve_refs(item, expanding) for item in obj]
        else:
            return obj

    return cast(dict[str, Any], _resolve_refs(schema))


def _has_unresolved_defs_ref(obj: Any) -> bool:
    """Return True if *obj* still contains any ``#/$defs/`` reference."""
    if isinstance(obj, dict):
        ref = obj.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            return True
        return any(_has_unresolved_defs_ref(v) for v in obj.values())
    elif isinstance(obj, list):
        return any(_has_unresolved_defs_ref(item) for item in obj)
    return False


def resolve_schema_references_safe(schema: dict[str, Any]) -> dict[str, Any]:
    """Resolve ``$ref`` references, falling back to the original schema for recursive models.

    When any reference cannot be fully inlined (e.g. for recursive Pydantic
    models), returns the original schema so that
    :class:`ToolParams.model_validate` can still validate against the intact
    ``$defs`` rather than a schema with dangling references.
    """
    resolved = resolve_schema_references(schema)
    if _has_unresolved_defs_ref(resolved):
        return schema
    return resolved


def set_additional_properties_false(schema: JSONSchema) -> None:
    # Set on top level
    schema.additionalProperties = False

    # Recursively process nested schemas
    if schema.items:
        set_additional_properties_false(schema.items)

    if schema.properties:
        for prop_schema in schema.properties.values():
            set_additional_properties_false(prop_schema)

    if schema.anyOf:
        for any_schema in schema.anyOf:
            set_additional_properties_false(any_schema)


def json_schema_to_base_model(
    schema: JSONSchema | dict[str, Any], model_name: str = "DynamicModel"
) -> type[BaseModel]:
    """Convert JSON schema to Pydantic BaseModel.

    Handles nested objects, arrays, and basic validations.

    Args:
        schema: JSON schema to convert (either JSONSchema object or dict)
        model_name: Name for the generated Pydantic model

    Returns:
        A Pydantic BaseModel class

    Raises:
        ValueError: If the schema is malformed or invalid
    """
    type_map = {
        "string": str,
        "integer": int,
        "number": float,
        "boolean": bool,
        "null": type(None),
    }

    if isinstance(schema, JSONSchema):
        schema = without_extra_fields(schema).model_dump(exclude_none=True)

    # Validate schema structure
    if not isinstance(schema, dict):
        raise ValueError(
            f"Schema must be a dict or JSONSchema object, got {type(schema)}"
        )

    properties = schema.get("properties")
    if properties is None:
        properties = {}
    elif not isinstance(properties, dict):
        raise ValueError(f"Schema 'properties' must be a dict, got {type(properties)}")

    required_fields_list = schema.get("required", [])
    if not isinstance(required_fields_list, list):
        raise ValueError(
            f"Schema 'required' must be a list, got {type(required_fields_list)}"
        )

    required_fields = set(required_fields_list)

    fields: dict[str, Any] = {}

    for prop_name, prop_schema in properties.items():
        field_type = get_type_from_schema(prop_schema, type_map, prop_name, model_name)

        # Determine if required or optional
        is_required = prop_name in required_fields

        # Get default value
        if is_required:
            default = ...
        elif "default" in prop_schema:
            default = prop_schema["default"]
        else:
            # No default specified - make the field Optional
            # Check if it's already Optional/Union with None
            origin = get_origin(field_type)
            if origin is Union:
                args = get_args(field_type)
                if type(None) not in args:
                    field_type = Optional[field_type]
            else:
                field_type = Optional[field_type]
            default = None

        # Create Field with additional validation
        field_kwargs = {}

        # Add constraints from JSON schema
        if "minimum" in prop_schema:
            field_kwargs["ge"] = prop_schema["minimum"]
        if "maximum" in prop_schema:
            field_kwargs["le"] = prop_schema["maximum"]
        if "minLength" in prop_schema:
            field_kwargs["min_length"] = prop_schema["minLength"]
        if "maxLength" in prop_schema:
            field_kwargs["max_length"] = prop_schema["maxLength"]
        if "pattern" in prop_schema:
            field_kwargs["pattern"] = prop_schema["pattern"]
        if "description" in prop_schema:
            field_kwargs["description"] = prop_schema["description"]

        if field_kwargs:
            field_value = (field_type, Field(default, **field_kwargs))
        else:
            field_value = (field_type, default)

        fields[prop_name] = field_value

    return cast(type[BaseModel], create_model(model_name, **fields))


def get_type_from_schema(
    prop_schema: dict[str, Any],
    type_map: dict[str, Any],
    field_name: str | None = None,
    parent_name: str = "Model",
) -> Any:
    """Extract Python type from JSON schema property.

    Returns a type suitable for Pydantic model fields, which can be
    a basic type, generic alias (List[T], Dict[K,V]), or Union type.

    Args:
        prop_schema: JSON schema for the property
        type_map: Mapping from JSON types to Python types
        field_name: Name of the field (for nested model naming)
        parent_name: Name of the parent model (for nested model naming)

    Raises:
        ValueError: If the schema is malformed
    """
    if not isinstance(prop_schema, dict):
        raise ValueError(f"Property schema must be a dict, got {type(prop_schema)}")

    prop_type = prop_schema.get("type")

    # Handle anyOf (union types)
    if "anyOf" in prop_schema:
        any_of_schemas = prop_schema["anyOf"]
        if not isinstance(any_of_schemas, list):
            raise ValueError(f"'anyOf' must be a list, got {type(any_of_schemas)}")
        if not any_of_schemas:
            raise ValueError("'anyOf' cannot be empty")
        any_of_types = [
            get_type_from_schema(schema, type_map, field_name, parent_name)
            for schema in any_of_schemas
        ]
        # Remove duplicates while preserving order
        unique_types = []
        for t in any_of_types:
            if t not in unique_types:
                unique_types.append(t)
        return Union[tuple(unique_types)] if len(unique_types) > 1 else unique_types[0]

    # Handle arrays
    if prop_type == "array":
        items_schema = prop_schema.get("items", {})
        item_type = get_type_from_schema(
            items_schema, type_map, field_name, parent_name
        )
        # Using List with runtime type parameter - mypy doesn't like this but it works at runtime
        return List[item_type]  # type: ignore[valid-type]

    # Handle nested objects
    elif prop_type == "object":
        if "properties" in prop_schema:
            # Create nested model recursively with descriptive name
            if "title" in prop_schema:
                nested_name = prop_schema["title"]
            elif field_name:
                # Use parent name + field name for clarity
                nested_name = f"{parent_name}_{field_name.title().replace('_', '')}"
            else:
                nested_name = f"{parent_name}_NestedObject"
            return json_schema_to_base_model(prop_schema, nested_name)
        return Dict[str, Any]

    # Handle multiple types (JSON schema "type" can be an array)
    elif isinstance(prop_type, list):
        types = [type_map.get(t, Any) for t in prop_type if t != "null"]
        if "null" in prop_type:
            return (
                Optional[Union[tuple(types)]] if len(types) > 1 else Optional[types[0]]
            )
        return Union[tuple(types)] if len(types) > 1 else types[0]

    # Handle enums - use Literal types for better type safety
    elif "enum" in prop_schema:
        enum_values = prop_schema["enum"]
        if enum_values:
            # Use Literal type for enums
            return Literal[tuple(enum_values)]  # type: ignore[valid-type]
        # Fallback to string if empty enum
        return str if prop_type is None else type_map.get(prop_type, str)

    # Standard type
    if prop_type is not None:
        return type_map.get(prop_type, Any)

    # No type specified
    return Any
