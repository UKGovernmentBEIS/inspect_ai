from inspect import isgenerator
from typing import Annotated, Any, Callable, Iterator

from pydantic import BaseModel, Field, WrapSerializer, field_serializer

from inspect_ai._util.json import jsonable_python
from inspect_ai._util.redact import redact_credentials, redact_url
from inspect_ai.model._generate_config import GenerateConfig, GenerateConfigForLog
from inspect_ai.model._model import Model, get_model

ModelArgsForLog = Annotated[
    dict[str, Any],
    # a lambda has no return annotation, which keeps the field's schema
    WrapSerializer(lambda model_args, handler: handler(model_args_for_log(model_args))),
]
"""The model args field of a type that logs record (see `model_args_for_log()`)."""


class ModelConfig(BaseModel):
    """Model config.

    Serialized forms (eval logs, `model_dump()`) have credentials in `config`,
    `base_url` and `args` redacted; the object itself keeps them.
    """

    model: str
    """Model name."""

    config: GenerateConfigForLog = Field(default_factory=GenerateConfig)
    """Generate config"""

    base_url: str | None = Field(default=None)
    """Model base url."""

    args: ModelArgsForLog = Field(default_factory=dict)
    """Model specific arguments."""

    @field_serializer("base_url")
    def _serialize_base_url(self, base_url: str | None) -> str | None:
        return base_url_for_log(base_url)


def model_roles_to_model_roles_config(
    model_roles: dict[str, Model | list[Model]] | None,
) -> dict[str, ModelConfig | list[ModelConfig]] | None:
    if model_roles is not None:
        return {
            k: [model_to_model_config(m) for m in v]
            if isinstance(v, list)
            else model_to_model_config(v)
            for k, v in model_roles.items()
        }
    else:
        return None


def model_roles_config_to_model_roles(
    model_config: dict[str, ModelConfig | list[ModelConfig]] | None,
) -> dict[str, Model | list[Model]] | None:
    if model_config is not None:
        model_roles = {
            k: [model_config_to_model(mc) for mc in v]
            if isinstance(v, list)
            else model_config_to_model(v)
            for k, v in model_config.items()
        }
        for role, models in model_roles.items():
            for model in models if isinstance(models, list) else [models]:
                model._set_role(role)
        return model_roles
    else:
        return None


def model_to_model_config(model: Model) -> ModelConfig:
    return ModelConfig(
        model=str(model),
        config=model.config,
        base_url=model.api.base_url,
        args=model_args_without_auth(model.model_args),
    )


def model_config_to_model(model_config: ModelConfig) -> Model:
    return get_model(
        model=model_config.model,
        config=model_config.config,
        base_url=model_config.base_url,
        memoize=False,
        **model_config.args,
    )


def base_url_for_log(base_url: str | None) -> str | None:
    """Base URL as logs record it, with its credentials redacted (see `redact_url()`)."""
    return redact_url(base_url) if base_url else base_url


def model_args_for_log(
    model_args: dict[str, Any], as_plain: Callable[[Any], Any] = jsonable_python
) -> dict[str, Any]:
    """Model args as logs record them.

    `api_key` and `aws_*` are left out, and other credentials are redacted
    (`extra_body` is request data, so it is not looked at).
    `azure_ad_token_provider` is always recorded as `None`: a function has no
    plain form, but another callable (e.g. a dataclass) can, and holds the token.

    Args:
        model_args: Model args, live or read from a log.
        as_plain: Gives the args as plain data, which is what a log holds when
            it is read again. It has to be the conversion the args get when
            they are written, so that args without credentials are recorded
            (and identify an eval set task) as they were before redaction.
    """
    model_args = model_args_without_auth(model_args)
    if "azure_ad_token_provider" in model_args:
        model_args["azure_ad_token_provider"] = None
    redacted: dict[str, Any] = redact_credentials(
        as_plain(model_args), skip=("extra_body",)
    )
    return redacted


def model_args_without_auth(model_args: dict[str, Any]) -> dict[str, Any]:
    # redact authentication oriented model_args
    model_args = model_args.copy()
    if "api_key" in model_args:
        del model_args["api_key"]
    model_args = {k: v for k, v in model_args.items() if not k.startswith("aws_")}

    # don't try to serialise generators
    model_args = {
        k: v
        for k, v in model_args.items()
        if not isgenerator(v) and not isinstance(v, Iterator)
    }
    return model_args
