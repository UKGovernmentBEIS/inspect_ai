from types import UnionType
from typing import (
    Annotated,
    Any,
    Literal,
    Type,
    TypeVar,
    Union,
    get_args,
    get_origin,
)

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from ._store import Store, store

# validation context key marking the temporary model built by _validate_store()
_VALIDATING = "_inspect_store_model_validating"


class StoreModel(BaseModel):
    """Store backed Pydandic BaseModel.

    The model is initialised from a Store, so that Store should
    either already satisfy the validation constraints of the model
    OR you should provide Field(default=) annotations for all of
    your model fields (the latter approach is recommended).
    """

    store: Store = Field(exclude=True, default_factory=store)
    instance: str | None = Field(exclude=True, default=None)

    def model_post_init(self, __context: Any) -> None:
        # temporary model built by _validate_store(): take the model's
        # instance and a scratch store (so field reads see the values under
        # validation), and skip syncing with any real store
        if isinstance(__context, dict) and __context.get(_VALIDATING):
            self.__dict__["instance"] = __context["instance"]
            self.__dict__["store"] = Store()
            for name in self.__class__.model_fields.keys():
                self._validate_value(name, self.__dict__[name])
            return

        for name in self.__class__.model_fields.keys():
            if name == "store":
                continue
            # if its in the store, then have our dict reflect that
            ns_name = self._ns_name(name)
            if ns_name in self.store:
                self._get_and_coerce_field(name)
            # if its not in the store, then reflect dict into store
            elif name in self.__dict__.keys():
                self.store.set(ns_name, self.__dict__[name])

            # validate that we aren't using a nested StoreModel
            self._validate_value(name, self.__dict__[name])

    def __getattribute__(self, name: str) -> Any:
        # sidestep dunders and pydantic fields
        if name.startswith("__") or name.startswith("model_"):
            return object.__getattribute__(self, name)
        # handle model_fields (except 'store' and 'namespace') by reading the store
        elif name in self.__class__.model_fields and name not in [
            "store",
            "instance",
        ]:
            store_key = self._ns_name(name)
            if store_key in self.store:
                return self._get_and_coerce_field(name)
            else:
                return object.__getattribute__(self, name)
        # default to super
        else:
            return super().__getattribute__(name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in ["store", "instance"]:
            raise AttributeError(
                f"'{name}' can't be changed after a StoreModel is created "
                "(bind the model with store_as() or the constructor)."
            )
        self._validate_value(name, value)
        if name in self.__class__.model_fields:
            # validate with the new value (can throw ValidationError)
            temp_data = self.store._data.copy()
            temp_data[self._ns_name(name)] = value
            self._validate_store(temp_data)

            # update the store and sync the underlying __dict__
            self.store.set(self._ns_name(name), value)
            self.__dict__[name] = value
        else:
            super().__setattr__(name, value)

    def model_dump(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self._sync_model()  # in case store was updated behind our back
        return super().model_dump(*args, **kwargs)

    def model_dump_json(self, *args: Any, **kwargs: Any) -> str:
        self._sync_model()  # in case store was updated behind our back
        return super().model_dump_json(*args, **kwargs)

    def _sync_model(self) -> None:
        validated = self._validate_store()
        for field_name in self.__class__.model_fields.keys():
            if field_name == "store":
                continue
            # restore the default for a field deleted from the store
            ns_name = self._ns_name(field_name)
            if ns_name not in self.store:
                self.store.set(ns_name, validated.__dict__[field_name])
            self._get_and_coerce_field(field_name)

    def _validate_store(self, data: dict[str, Any] | None = None) -> "StoreModel":
        # validate store or custom dict
        data = data if data is not None else self.store._data

        # pick out this instance's fields to validate
        validate: dict[str, Any] = {}
        for name in self.__class__.model_fields.keys():
            if name in ["store", "instance"]:
                continue
            ns_name = self._ns_name(name)
            if ns_name in data:
                validate[name] = data[ns_name]

        # perform validation
        return self.__class__.model_validate(
            validate, context={_VALIDATING: True, "instance": self.instance}
        )

    def _validate_value(self, name: str, value: Any) -> None:
        # validate that we aren't using a nested StoreModel
        if isinstance(value, StoreModel):
            raise TypeError(
                f"{name} is a StoreModel and you may not embed a StoreModel "
                "inside another StoreModel (derive from BaseModel for fields in a StoreModel)."
            )

    def _ns_name(self, name: str) -> str:
        namespace = f"{self.instance}:" if self.instance is not None else ""
        return f"{self.__class__.__name__}:{namespace}{name}"

    def _get_and_coerce_field(self, field_name: str) -> Any:
        """Get a field value from the store, coerce it to the proper type, and update if needed.

        This method:
        1. Gets the raw value from the store
        2. Coerces it to the proper type if needed
        3. Updates both the store and __dict__ if coercion occurred
        4. Returns the coerced value
        """
        ns_name = self._ns_name(field_name)
        raw_value = self.store.get(ns_name)
        coerced_value = self._coerce_value(field_name, raw_value)

        # If we coerced the value (created a new object), update the store
        # so future reads are fast and mutations to mutable objects persist
        if coerced_value is not raw_value:
            self.store.set(ns_name, coerced_value)

        # Always update __dict__ to keep it in sync
        self.__dict__[field_name] = coerced_value

        return coerced_value

    def _coerce_value(self, field_name: str, value: Any) -> Any:
        """Coerce a raw value from the store to the proper field type.

        This handles nested Pydantic models, lists of models, dicts of models,
        TypedDicts, dataclasses, tuples, and other complex types.
        """
        if field_name not in self.__class__.model_fields or value is None:
            return value

        field_info = self.__class__.model_fields[field_name]  # pylint: disable=unsubscriptable-object
        field_type = field_info.annotation
        if field_type is None:
            return value

        # Skip coercion for scalars that already have the field's type. A
        # scalar of another type still needs it: e.g. an Enum or datetime
        # field holds its JSON form (int/str) when the store is read back
        # from a log.
        if self._is_scalar(value) and _scalar_has_type(value, field_type):
            return value

        # For everything else, attempt coercion with TypeAdapter
        # This handles BaseModels, TypedDicts, dataclasses, tuples, lists, dicts, etc.
        # Since we cache the result in the Store, this only happens once per field
        try:
            adapter: TypeAdapter[Any] = TypeAdapter(field_type)
            return adapter.validate_python(value)
        except Exception:
            # If coercion fails, return the raw value
            return value

    def _is_scalar(self, value: Any) -> bool:
        """Check if a value is a scalar type that doesn't need coercion.

        Scalars include: str, int, float, bool, None, bytes
        Everything else (lists, dicts, tuples, objects) might need coercion.
        """
        return isinstance(value, str | int | float | bool | type(None) | bytes)

    model_config = ConfigDict(arbitrary_types_allowed=True)


def _scalar_has_type(value: Any, field_type: Any) -> bool:
    """Whether a scalar `value` already satisfies `field_type` without coercion."""
    if field_type is Any:
        return True
    origin = get_origin(field_type)
    if origin is Annotated:
        return _scalar_has_type(value, get_args(field_type)[0])
    if origin is Literal:
        return value in get_args(field_type)
    if origin in (Union, UnionType):
        return any(_scalar_has_type(value, arg) for arg in get_args(field_type))
    supertype = getattr(field_type, "__supertype__", None)  # NewType
    if supertype is not None:
        return _scalar_has_type(value, supertype)
    return (
        isinstance(field_type, type)
        and origin is None
        and isinstance(value, field_type)
    )


SMT = TypeVar("SMT", bound=StoreModel)


def store_as(model_cls: Type[SMT], instance: str | None = None) -> SMT:
    """Get a Pydantic model interface to the store.

    Args:
      model_cls: Pydantic model type (must derive from StoreModel)
      instance: Optional instance name for store (enables multiple instances
        of a given StoreModel type within a single sample)


    Returns:
      StoreModel: model_cls bound to current Store.
    """
    return model_cls(store=store(), instance=instance)
