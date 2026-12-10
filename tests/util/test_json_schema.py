"""Tests for json_schema_to_base_model and json_schema_dump functions."""

import json
from datetime import date
from enum import Enum
from typing import Any

import pytest
from pydantic import BaseModel, Field, ValidationError

from inspect_ai.tool import ToolInfo, ToolParam, ToolParams
from inspect_ai.util._json import (
    JSON_SCHEMA_EXTENDED_FIELDS,
    JSONSchema,
    json_schema,
    json_schema_dump,
    json_schema_to_base_model,
)


def test_basic_string_type():
    """Test basic string type conversion."""
    schema = {"type": "object", "properties": {"name": {"type": "string"}}}
    Model = json_schema_to_base_model(schema, "TestModel")

    instance = Model(name="test")
    assert instance.name == "test"


def test_basic_integer_type():
    """Test basic integer type conversion."""
    schema = {"type": "object", "properties": {"age": {"type": "integer"}}}
    Model = json_schema_to_base_model(schema, "TestModel")

    instance = Model(age=25)
    assert instance.age == 25


def test_basic_number_type():
    """Test basic number (float) type conversion."""
    schema = {"type": "object", "properties": {"score": {"type": "number"}}}
    Model = json_schema_to_base_model(schema, "TestModel")

    instance = Model(score=98.5)
    assert instance.score == 98.5


def test_basic_boolean_type():
    """Test basic boolean type conversion."""
    schema = {"type": "object", "properties": {"active": {"type": "boolean"}}}
    Model = json_schema_to_base_model(schema, "TestModel")

    instance = Model(active=True)
    assert instance.active is True


def test_multiple_basic_types():
    """Test schema with multiple basic types."""
    schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "age": {"type": "integer"},
            "score": {"type": "number"},
            "active": {"type": "boolean"},
        },
    }
    Model = json_schema_to_base_model(schema, "TestModel")

    instance = Model(name="Alice", age=30, score=95.5, active=True)
    assert instance.name == "Alice"
    assert instance.age == 30
    assert instance.score == 95.5
    assert instance.active is True


def test_required_fields():
    """Test that required fields are enforced."""
    schema = {
        "type": "object",
        "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
        "required": ["name"],
    }
    Model = json_schema_to_base_model(schema, "TestModel")

    # Should work with required field
    instance = Model(name="Bob")
    assert instance.name == "Bob"

    # Should fail without required field
    with pytest.raises(ValidationError):
        Model()


def test_optional_fields():
    """Test that optional fields work correctly."""
    schema = {
        "type": "object",
        "properties": {"name": {"type": "string"}, "nickname": {"type": "string"}},
        "required": ["name"],
    }
    Model = json_schema_to_base_model(schema, "TestModel")

    # Should work without optional field
    instance = Model(name="Bob")
    assert instance.name == "Bob"
    assert instance.nickname is None

    # Should work with optional field
    instance2 = Model(name="Bob", nickname="Bobby")
    assert instance2.nickname == "Bobby"


def test_default_values():
    """Test that default values are used."""
    schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "role": {"type": "string", "default": "user"},
        },
        "required": ["name"],
    }
    Model = json_schema_to_base_model(schema, "TestModel")

    instance = Model(name="Alice")
    assert instance.role == "user"

    instance2 = Model(name="Bob", role="admin")
    assert instance2.role == "admin"


def test_array_type():
    """Test array/list type conversion."""
    schema = {
        "type": "object",
        "properties": {"tags": {"type": "array", "items": {"type": "string"}}},
    }
    Model = json_schema_to_base_model(schema, "TestModel")

    instance = Model(tags=["python", "testing"])
    assert instance.tags == ["python", "testing"]


def test_array_of_integers():
    """Test array of integers."""
    schema = {
        "type": "object",
        "properties": {"scores": {"type": "array", "items": {"type": "integer"}}},
    }
    Model = json_schema_to_base_model(schema, "TestModel")

    instance = Model(scores=[1, 2, 3, 4, 5])
    assert instance.scores == [1, 2, 3, 4, 5]


def test_nested_object():
    """Test nested object type conversion."""
    schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "address": {
                "type": "object",
                "properties": {
                    "street": {"type": "string"},
                    "city": {"type": "string"},
                },
            },
        },
    }
    Model = json_schema_to_base_model(schema, "TestModel")

    instance = Model(name="Alice", address={"street": "123 Main St", "city": "NYC"})
    assert instance.name == "Alice"
    assert instance.address.street == "123 Main St"
    assert instance.address.city == "NYC"


def test_deeply_nested_object():
    """Test deeply nested object structures."""
    schema = {
        "type": "object",
        "properties": {
            "user": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "contact": {
                        "type": "object",
                        "properties": {
                            "email": {"type": "string"},
                            "phone": {"type": "string"},
                        },
                    },
                },
            }
        },
    }
    Model = json_schema_to_base_model(schema, "TestModel")

    instance = Model(
        user={
            "name": "Bob",
            "contact": {"email": "bob@example.com", "phone": "555-1234"},
        }
    )
    assert instance.user.name == "Bob"
    assert instance.user.contact.email == "bob@example.com"


def test_array_of_objects():
    """Test array containing nested objects."""
    schema = {
        "type": "object",
        "properties": {
            "users": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "age": {"type": "integer"},
                    },
                },
            }
        },
    }
    Model = json_schema_to_base_model(schema, "TestModel")

    instance = Model(users=[{"name": "Alice", "age": 30}, {"name": "Bob", "age": 25}])
    assert len(instance.users) == 2
    assert instance.users[0].name == "Alice"
    assert instance.users[1].age == 25


def test_enum_values():
    """Test enum type conversion using Literal."""
    schema = {
        "type": "object",
        "properties": {"status": {"type": "string", "enum": ["active", "inactive"]}},
    }
    Model = json_schema_to_base_model(schema, "TestModel")

    instance = Model(status="active")
    assert instance.status == "active"

    # Invalid enum value should fail validation
    with pytest.raises(ValidationError):
        Model(status="unknown")


def test_enum_with_integers():
    """Test enum with integer values."""
    schema = {
        "type": "object",
        "properties": {"priority": {"type": "integer", "enum": [1, 2, 3]}},
    }
    Model = json_schema_to_base_model(schema, "TestModel")

    instance = Model(priority=2)
    assert instance.priority == 2

    with pytest.raises(ValidationError):
        Model(priority=5)


def test_anyof_union_types():
    """Test anyOf for union types."""
    schema = {
        "type": "object",
        "properties": {"value": {"anyOf": [{"type": "string"}, {"type": "integer"}]}},
    }
    Model = json_schema_to_base_model(schema, "TestModel")

    instance1 = Model(value="text")
    assert instance1.value == "text"

    instance2 = Model(value=42)
    assert instance2.value == 42


def test_anyof_with_null():
    """Test anyOf including null type."""
    schema = {
        "type": "object",
        "properties": {
            "optional_value": {"anyOf": [{"type": "string"}, {"type": "null"}]}
        },
    }
    Model = json_schema_to_base_model(schema, "TestModel")

    instance1 = Model(optional_value="test")
    assert instance1.optional_value == "test"

    instance2 = Model(optional_value=None)
    assert instance2.optional_value is None


def test_anyof_complex_types():
    """Test anyOf with complex types like objects."""
    schema = {
        "type": "object",
        "properties": {
            "data": {
                "anyOf": [
                    {"type": "string"},
                    {
                        "type": "object",
                        "properties": {"value": {"type": "integer"}},
                    },
                ]
            }
        },
    }
    Model = json_schema_to_base_model(schema, "TestModel")

    instance1 = Model(data="simple string")
    assert instance1.data == "simple string"

    instance2 = Model(data={"value": 100})
    assert instance2.data.value == 100


def test_field_descriptions():
    """Test that field descriptions are preserved."""
    schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The user's full name"}
        },
    }
    Model = json_schema_to_base_model(schema, "TestModel")

    # Check that the field has a description in the model schema
    model_schema = Model.model_json_schema()
    assert "description" in model_schema["properties"]["name"]
    assert model_schema["properties"]["name"]["description"] == "The user's full name"


def test_field_constraints():
    """Test that field constraints are applied."""
    schema = {
        "type": "object",
        "properties": {
            "age": {"type": "integer", "minimum": 0, "maximum": 150},
            "username": {"type": "string", "minLength": 3, "maxLength": 20},
        },
    }
    Model = json_schema_to_base_model(schema, "TestModel")

    # Valid values should work
    instance = Model(age=25, username="alice")
    assert instance.age == 25

    # Values outside constraints should fail
    with pytest.raises(ValidationError):
        Model(age=-1, username="al")


def test_jsonschema_object_input():
    """Test using JSONSchema object as input."""
    # JSONSchema needs dict of JSONSchema objects for properties
    schema_dict = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "age": {"type": "integer"},
        },
        "required": ["name"],
    }
    # Convert to JSONSchema object
    schema = JSONSchema(**schema_dict)
    Model = json_schema_to_base_model(schema, "TestModel")

    instance = Model(name="Alice", age=30)
    assert instance.name == "Alice"
    assert instance.age == 30


def test_empty_schema():
    """Test schema with no properties."""
    schema = {"type": "object", "properties": {}}
    Model = json_schema_to_base_model(schema, "TestModel")

    instance = Model()
    assert isinstance(instance, BaseModel)


def test_schema_without_properties():
    """Test schema without properties field."""
    schema = {"type": "object"}
    Model = json_schema_to_base_model(schema, "TestModel")

    instance = Model()
    assert isinstance(instance, BaseModel)


def test_error_invalid_schema_type():
    """Test error handling for invalid schema type."""
    with pytest.raises(ValueError, match="Schema must be a dict"):
        json_schema_to_base_model("invalid", "TestModel")


def test_error_invalid_properties_type():
    """Test error handling for invalid properties type."""
    schema = {"type": "object", "properties": "invalid"}
    with pytest.raises(ValueError, match="'properties' must be a dict"):
        json_schema_to_base_model(schema, "TestModel")


def test_error_invalid_required_type():
    """Test error handling for invalid required field type."""
    schema = {"type": "object", "properties": {}, "required": "invalid"}
    with pytest.raises(ValueError, match="'required' must be a list"):
        json_schema_to_base_model(schema, "TestModel")


def test_error_invalid_anyof_type():
    """Test error handling for invalid anyOf type."""
    schema = {
        "type": "object",
        "properties": {"field": {"anyOf": "invalid"}},
    }
    with pytest.raises(ValueError, match="'anyOf' must be a list"):
        json_schema_to_base_model(schema, "TestModel")


def test_error_empty_anyof():
    """Test error handling for empty anyOf."""
    schema = {
        "type": "object",
        "properties": {"field": {"anyOf": []}},
    }
    with pytest.raises(ValueError, match="'anyOf' cannot be empty"):
        json_schema_to_base_model(schema, "TestModel")


def test_nested_model_naming():
    """Test that nested models have descriptive names."""
    schema = {
        "type": "object",
        "properties": {
            "billing_address": {
                "type": "object",
                "properties": {"street": {"type": "string"}},
            },
            "shipping_address": {
                "type": "object",
                "properties": {"street": {"type": "string"}},
            },
        },
    }
    Model = json_schema_to_base_model(schema, "OrderModel")

    instance = Model(
        billing_address={"street": "123 Bill St"},
        shipping_address={"street": "456 Ship Ave"},
    )
    assert instance.billing_address.street == "123 Bill St"
    assert instance.shipping_address.street == "456 Ship Ave"

    # Check that nested models have different names based on the field
    assert (
        type(instance.billing_address).__name__
        != type(instance.shipping_address).__name__
    )


def test_complex_real_world_schema():
    """Test a complex real-world-like schema."""
    schema = {
        "type": "object",
        "properties": {
            "id": {"type": "integer"},
            "username": {"type": "string", "minLength": 3},
            "email": {"type": "string"},
            "profile": {
                "type": "object",
                "properties": {
                    "first_name": {"type": "string"},
                    "last_name": {"type": "string"},
                    "age": {"type": "integer", "minimum": 0},
                    "bio": {"type": "string"},
                },
                "required": ["first_name", "last_name"],
            },
            "roles": {"type": "array", "items": {"type": "string"}},
            "status": {"type": "string", "enum": ["active", "inactive", "pending"]},
            "metadata": {
                "anyOf": [
                    {"type": "object"},
                    {"type": "null"},
                ]
            },
        },
        "required": ["id", "username", "email", "profile"],
    }
    Model = json_schema_to_base_model(schema, "UserModel")

    instance = Model(
        id=1,
        username="alice",
        email="alice@example.com",
        profile={"first_name": "Alice", "last_name": "Smith", "age": 30},
        roles=["admin", "user"],
        status="active",
        metadata={"key": "value"},
    )

    assert instance.id == 1
    assert instance.username == "alice"
    assert instance.profile.first_name == "Alice"
    assert instance.profile.age == 30
    assert instance.roles == ["admin", "user"]
    assert instance.status == "active"


def test_dict_type_without_properties():
    """Test object type without properties becomes Dict[str, Any]."""
    schema = {
        "type": "object",
        "properties": {"config": {"type": "object"}},
    }
    Model = json_schema_to_base_model(schema, "TestModel")

    instance = Model(config={"key1": "value1", "key2": 42})
    assert instance.config["key1"] == "value1"
    assert instance.config["key2"] == 42


# -- json_schema_dump tests ---------------------------------------------------


def test_json_schema_dump_excludes_none():
    """json_schema_dump should always exclude None values."""
    schema = JSONSchema(type="string", description="test", pattern=None)
    result = json_schema_dump(schema)
    assert "pattern" not in result
    assert result == {"type": "string", "description": "test"}


def test_json_schema_dump_includes_extended_fields():
    """Extended fields should appear when set and no exclude is given."""
    schema = JSONSchema(type="string", pattern=r"^[a-z]+$", minLength=1, maxLength=10)
    result = json_schema_dump(schema)
    assert result["pattern"] == r"^[a-z]+$"
    assert result["minLength"] == 1
    assert result["maxLength"] == 10


def test_json_schema_dump_excludes_extended_fields():
    """Extended fields should be stripped when exclude=JSON_SCHEMA_EXTENDED_FIELDS."""
    schema = JSONSchema(type="string", pattern=r"^[a-z]+$", minLength=1, maxLength=10)
    result = json_schema_dump(schema, exclude=JSON_SCHEMA_EXTENDED_FIELDS)
    assert "pattern" not in result
    assert "minLength" not in result
    assert "maxLength" not in result
    assert result["type"] == "string"


def test_json_schema_dump_recursive_exclude() -> None:
    """Extended fields in nested properties should also be stripped."""

    class UserProfile(BaseModel):
        username: str = Field(min_length=3, max_length=20, pattern=r"^[a-z]+$")
        age: int = Field(ge=0, le=150)

    schema = json_schema(UserProfile)
    result = json_schema_dump(schema, exclude=JSON_SCHEMA_EXTENDED_FIELDS)

    username_schema = result["properties"]["username"]
    age_schema = result["properties"]["age"]

    assert "pattern" not in username_schema
    assert "minLength" not in username_schema
    assert "maxLength" not in username_schema
    assert "minimum" not in age_schema
    assert "maximum" not in age_schema

    # Core fields should remain
    assert username_schema["type"] == "string"
    assert age_schema["type"] == "integer"


def test_json_schema_dump_preserves_property_names():
    """Property names matching excluded keywords must NOT be stripped."""
    params = ToolParams(
        properties={
            "pattern": ToolParam(type="string", description="A regex pattern"),
            "minimum": ToolParam(type="number", description="Min value"),
            "examples": ToolParam(type="string", description="Example text"),
            "name": ToolParam(type="string", description="Name", minLength=1),
        },
        required=["pattern", "minimum", "examples", "name"],
    )
    result = json_schema_dump(params, exclude=JSON_SCHEMA_EXTENDED_FIELDS)

    # Property names must be preserved even though they match excluded keywords
    assert "pattern" in result["properties"]
    assert "minimum" in result["properties"]
    assert "examples" in result["properties"]
    assert "name" in result["properties"]

    # But the minLength keyword inside "name" should be stripped
    assert "minLength" not in result["properties"]["name"]

    # Required list should be intact
    assert result["required"] == ["pattern", "minimum", "examples", "name"]


def test_json_schema_dump_tool_info():
    """json_schema_dump should work on ToolInfo objects."""
    tool = ToolInfo(
        name="test_tool",
        description="A test tool",
        parameters=ToolParams(
            properties={
                "query": ToolParam(type="string", description="Search query"),
            },
            required=["query"],
        ),
    )
    result = json_schema_dump(tool)
    assert result["name"] == "test_tool"
    assert result["description"] == "A test tool"
    assert "query" in result["parameters"]["properties"]


def test_json_schema_dump_python_defaults():
    """Defaults with no JSON form (an Enum member, a date) are dumped as JSON."""

    class Unit(Enum):
        CELSIUS = "celsius"
        FAHRENHEIT = "fahrenheit"

    params = ToolParams(
        properties={
            "unit": ToolParam(
                type="string", enum=["celsius", "fahrenheit"], default=Unit.CELSIUS
            ),
            "since": ToolParam(type="string", format="date", default=date(2026, 1, 1)),
        },
    )
    result = json_schema_dump(params)
    assert result["properties"]["unit"]["default"] == "celsius"
    assert result["properties"]["since"]["default"] == "2026-01-01"
    assert json.loads(json.dumps(result)) == result


def test_json_schema_dump_anyof_exclude():
    """Extended fields inside anyOf schemas should be stripped."""
    schema = JSONSchema(
        anyOf=[
            JSONSchema(type="string", minLength=1),
            JSONSchema(type="integer", minimum=0),
        ]
    )
    result = json_schema_dump(schema, exclude=JSON_SCHEMA_EXTENDED_FIELDS)

    assert "minLength" not in result["anyOf"][0]
    assert "minimum" not in result["anyOf"][1]
    assert result["anyOf"][0]["type"] == "string"
    assert result["anyOf"][1]["type"] == "integer"


# keywords JSONSchema has no field for, nested at each schema position it models
_UNMODELLED_SCHEMA: dict[str, Any] = {
    "type": "object",
    "$defs": {"Url": {"type": "string"}},
    "properties": {
        "sources": {
            "type": "array",
            "minItems": 1,
            "items": {"oneOf": [{"$ref": "#/$defs/Url"}]},
        },
        "mode": {"anyOf": [{"const": "fast"}, {"type": "null"}]},
    },
    "required": ["sources"],
    "additionalProperties": {"type": "string", "maxProperties": 2},
}


def test_json_schema_dump_include_extra_round_trips_unmodelled_keywords():
    """Keywords JSONSchema has no field for survive validation and dump."""
    params = ToolParams.model_validate(_UNMODELLED_SCHEMA)
    assert json_schema_dump(params, include_extra=True) == _UNMODELLED_SCHEMA


def test_json_schema_dump_leaves_out_unmodelled_keywords_by_default():
    """Without include_extra only the modelled keywords are dumped."""
    params = ToolParams.model_validate(_UNMODELLED_SCHEMA)
    assert json_schema_dump(params) == {
        "type": "object",
        "properties": {
            "sources": {"type": "array", "items": {}},
            "mode": {"anyOf": [{}, {"type": "null"}]},
        },
        "required": ["sources"],
        "additionalProperties": {"type": "string"},
    }
    tool = ToolInfo(name="t", description="d", parameters=params)
    assert json_schema_dump(tool)["parameters"] == json_schema_dump(params)


def test_json_schema_dump_include_extra_keeps_edits_to_modelled_keywords():
    """An edit to a modelled keyword is dumped with the unmodelled ones."""
    params = ToolParams.model_validate(_UNMODELLED_SCHEMA)
    params.properties["sources"].description = "where to look"
    dumped = json_schema_dump(params, include_extra=True)
    assert dumped["properties"]["sources"] == {
        "type": "array",
        "description": "where to look",
        "minItems": 1,
        "items": {"oneOf": [{"$ref": "#/$defs/Url"}]},
    }


def test_validate_tool_input_checks_only_modelled_keywords():
    """Tool input validation ignores kept keywords, so a dangling `$ref` can't raise."""
    from inspect_ai.model._call_tools import validate_tool_input

    params = ToolParams.model_validate(
        {
            "type": "object",
            "properties": {
                "sources": {"type": "array", "minItems": 1},
                "target": {"$ref": "#/$defs/missing"},
            },
            "required": ["sources"],
        }
    )
    assert validate_tool_input({"sources": [], "target": 1}, params) is None
    assert validate_tool_input({"sources": "x"}, params) is not None


def test_json_schema_dump_include_extra_keeps_null_values():
    """A null in a kept keyword is a value and is dumped, unlike an unset field."""
    schema = {
        "type": "object",
        "properties": {
            "a": {"const": None},
            "b": {"oneOf": [{"const": None}, {"type": "string"}]},
        },
        "required": ["a"],
    }
    params = ToolParams.model_validate(schema)
    dumped = json_schema_dump(params, include_extra=True)
    assert dumped["properties"] == schema["properties"]


def test_generated_schema_keeps_only_modelled_keywords():
    """Schemas Inspect generates from pydantic models carry no extra fields.

    Pydantic adds `title`, `const`, `minItems`, `oneOf` and a `discriminator`
    whose mapping points into `$defs`, which have already been inlined.
    """
    from typing import Literal, Union

    class Cat(BaseModel):
        kind: Literal["cat"] = "cat"

    class Dog(BaseModel):
        kind: Literal["dog"] = "dog"

    class Args(BaseModel):
        pet: Union[Cat, Dog] = Field(discriminator="kind")
        tags: list[str] = Field(min_length=1)

    schema = json_schema(Args)
    assert json_schema_dump(schema, include_extra=True) == json_schema_dump(schema)
    assert json_schema_dump(schema) == {
        "type": "object",
        "properties": {
            "pet": {},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["pet", "tags"],
        "additionalProperties": False,
    }


def test_json_schema_to_base_model_ignores_extra_fields():
    """Extra fields such as `title` don't change the generated model."""
    item = {"type": "object", "properties": {"n": {"type": "integer"}}}
    plain = JSONSchema.model_validate({"type": "object", "properties": {"item": item}})
    titled = JSONSchema.model_validate(
        {"type": "object", "properties": {"item": {**item, "title": "X"}}}
    )
    assert (
        json_schema_to_base_model(titled).model_json_schema()
        == json_schema_to_base_model(plain).model_json_schema()
    )


def test_log_schema_omits_additional_properties_for_extra_fields():
    """Allowing extra fields doesn't add `additionalProperties` to the log schema."""
    schema = JSONSchema.model_json_schema()["$defs"]["JSONSchema"]
    params = ToolParams.model_json_schema()
    assert "additionalProperties" not in schema
    assert "additionalProperties" not in params
    # the field of that name is still described
    assert "additionalProperties" in schema["properties"]
    assert params["properties"]["additionalProperties"]["default"] is False


def test_exclude_none_dump_keeps_null_extra_fields():
    """`exclude_none`, as the log writers use it, keeps a keyword set to null.

    A null modelled field (`default`) is still left out as unset, and
    `exclude` and `include` still apply to the extra fields.
    """
    from inspect_ai._util.json import to_json_safe

    schema: dict[str, Any] = {
        "type": "object",
        "$comment": None,
        "properties": {"a": {"const": None, "default": None, "title": "A"}},
    }
    params = ToolParams.model_validate(schema)
    dumped = params.model_dump(mode="json", exclude_none=True)
    assert dumped["$comment"] is None
    assert dumped["properties"]["a"] == {"const": None, "title": "A"}
    assert json.loads(to_json_safe(params)) == dumped
    assert (
        ToolParams.model_validate_json(params.model_dump_json(exclude_none=True))
        == params
    )

    tool = ToolInfo(name="t", description="d", parameters=params)
    excluded = tool.model_dump(
        exclude_none=True,
        exclude={"parameters": {"$comment": True, "properties": {"a": {"const"}}}},
    )
    assert "$comment" not in excluded["parameters"]
    assert excluded["parameters"]["properties"]["a"] == {"title": "A"}
    included = tool.model_dump(
        exclude_none=True, include={"parameters": {"properties": {"a": {"title"}}}}
    )
    assert included == {"parameters": {"properties": {"a": {"title": "A"}}}}

    # providers other than Anthropic still get only the modelled keywords
    assert json_schema_dump(params)["properties"]["a"] == {}


def test_log_schema_describes_serialized_schema_models_by_their_fields():
    """The null-keeping serializer doesn't change the generated log schema.

    A return annotation on it would make pydantic describe the dump as that
    type (e.g. `Any`), which would erase both models from the log schema.
    """
    from inspect_ai.event._model import ModelEvent

    for model in (ToolInfo, ModelEvent):
        validation = model.model_json_schema(mode="validation")["$defs"]
        serialization = model.model_json_schema(mode="serialization")["$defs"]
        for name in ("JSONSchema", "ToolParams"):
            assert "properties" in serialization[name]
            assert serialization[name] == validation[name]
