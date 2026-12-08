import sys
from collections.abc import Callable, Iterator
from importlib.metadata import version
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest
from pytest_mock import MockerFixture
from test_helpers.utils import skip_if_no_transformer_lens

from inspect_ai._util.content import ContentText
from inspect_ai._util.error import PrerequisiteError
from inspect_ai.model import (
    ChatMessage,
    ChatMessageSystem,
    ChatMessageUser,
    GenerateConfig,
    get_model,
)


class FakeTransformerBridge:
    def generate(self, input: str, **kwargs: object) -> str:
        return f"{input}world"


class FakeTransformerLens4(ModuleType):
    """Mirrors transformer_lens >= 4.0, where HookedTransformer is removed."""

    def __getattr__(self, name: str) -> object:
        if name == "HookedTransformer":
            raise ImportError("'HookedTransformer' was removed in TransformerLens 4.0.")
        raise AttributeError(name)


PROVIDER_MODULE = "inspect_ai.model._providers.transformer_lens"
_MISSING: Any = object()


@pytest.fixture
def fake_transformer_lens(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[..., None]]:
    """Install a fake `transformer_lens` and isolate the provider module import.

    The provider module binds `TransformerBridge` at import time, so a copy
    imported against the fake must not outlive the test. Any previously
    imported provider module (and package attribute) is restored on teardown.
    """
    import inspect_ai.model._providers as providers_pkg

    prev_module = sys.modules.pop(PROVIDER_MODULE, _MISSING)
    prev_attr = providers_pkg.__dict__.pop("transformer_lens", _MISSING)

    def install(installed_version: str, *, include_bridge: bool = True) -> None:
        fake = FakeTransformerLens4("transformer_lens")
        if include_bridge:
            setattr(fake, "TransformerBridge", FakeTransformerBridge)
        monkeypatch.setitem(sys.modules, "transformer_lens", fake)

        # the version check reads package metadata, not sys.modules
        def fake_version(package: str) -> str:
            if package == "transformer_lens":
                return installed_version
            return version(package)

        monkeypatch.setattr("inspect_ai._util.version.version", fake_version)
        monkeypatch.setattr("inspect_ai._util.error.version", fake_version)

    try:
        yield install
    finally:
        sys.modules.pop(PROVIDER_MODULE, None)
        providers_pkg.__dict__.pop("transformer_lens", None)
        if prev_module is not _MISSING:
            sys.modules[PROVIDER_MODULE] = prev_module
        if prev_attr is not _MISSING:
            setattr(providers_pkg, "transformer_lens", prev_attr)


@pytest.mark.anyio
async def test_transformer_lens_transformer_bridge(
    fake_transformer_lens: Callable[..., None],
) -> None:
    """transformer_lens 4.x has no HookedTransformer; the provider takes a TransformerBridge."""
    fake_transformer_lens("4.0.0")

    model = get_model(
        "transformer_lens/test-model",
        memoize=False,
        tl_model=FakeTransformerBridge(),
        tl_generate_args={"max_new_tokens": 5},
    )
    response = await model.generate(input=[ChatMessageUser(content="Hello")])
    assert response.completion == "world"

    with pytest.raises(
        AssertionError, match="tl_model must be a transformer_lens.TransformerBridge"
    ):
        get_model(
            "transformer_lens/test-model",
            memoize=False,
            tl_model="not-a-transformer-bridge",
            tl_generate_args={"max_new_tokens": 5},
        )


def test_transformer_lens_requires_version_4(
    fake_transformer_lens: Callable[..., None],
) -> None:
    # no TransformerBridge: the version check must run before the provider import
    fake_transformer_lens("3.0.0", include_bridge=False)

    with pytest.raises(PrerequisiteError) as raised:
        get_model(
            "transformer_lens/test-model",
            memoize=False,
            tl_model=FakeTransformerBridge(),
            tl_generate_args={"max_new_tokens": 5},
        )
    message = str(raised.value.message)
    assert "requires at least version 4.0.0 of package transformer_lens" in message
    assert "you have version 3.0.0 installed" in message


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("chat_template", "prepend_bos", "is_encoder_decoder", "padding_side"),
    [
        ("model chat template", False, False, None),
        ("model chat template", False, False, "left"),
        ("model chat template", True, False, "left"),
        ("model chat template", False, True, None),
        (None, False, False, None),
        ("", False, False, "left"),
    ],
)
async def test_transformer_lens_chat_template(
    chat_template: str | None,
    prepend_bos: bool,
    is_encoder_decoder: bool,
    padding_side: str | None,
    fake_transformer_lens: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_transformer_lens("4.0.0")
    tokenizer = Mock(chat_template=chat_template, bos_token_id=42)
    input_tokens = MagicMock(shape=(1, 8))
    input_tokens[0, 0].item.return_value = tokenizer.bos_token_id
    tokenizer.apply_chat_template.return_value = input_tokens
    output_tokens = MagicMock()
    tokenizer.decode.return_value = "Hi"
    generate = Mock(
        side_effect=lambda input, **kwargs: (
            input + "Hi" if isinstance(input, str) else output_tokens
        )
    )
    bridge = FakeTransformerBridge()
    monkeypatch.setattr(bridge, "tokenizer", tokenizer, raising=False)
    monkeypatch.setattr(bridge, "generate", generate)
    monkeypatch.setattr(
        bridge,
        "original_model",
        SimpleNamespace(config=SimpleNamespace(is_encoder_decoder=is_encoder_decoder)),
        raising=False,
    )
    generate_args: dict[str, Any] = {"max_new_tokens": 1}
    if prepend_bos:
        generate_args["prepend_bos"] = True
    if padding_side is not None:
        generate_args["padding_side"] = padding_side
    model = get_model(
        "transformer_lens/test-model",
        memoize=False,
        tl_model=bridge,
        tl_generate_args=generate_args,
    )
    messages: list[ChatMessage] = [
        ChatMessageSystem(content="Be brief."),
        ChatMessageUser(content=[ContentText(text="Hello")]),
    ]

    response = await model.generate(input=messages)

    if chat_template:
        tokenizer.apply_chat_template.assert_called_once_with(
            [
                {"role": "system", "content": "Be brief."},
                {"role": "user", "content": "Hello"},
            ],
            add_generation_prompt=True,
            tokenize=True,
            return_tensors="pt",
            return_dict=False,
        )
        generate.assert_called_once_with(
            input=input_tokens,
            prepend_bos=prepend_bos,
            max_new_tokens=1,
            return_type="tokens",
        )
        output_tokens.__getitem__.assert_called_once_with(
            (0, slice(0 if is_encoder_decoder else 8, None))
        )
        tokenizer.decode.assert_called_once_with(
            output_tokens.__getitem__.return_value, skip_special_tokens=True
        )
    else:
        tokenizer.apply_chat_template.assert_not_called()
        tokenizer.assert_not_called()
        generate.assert_called_once_with(
            input="system: Be brief.\nuser: Hello\n", **generate_args
        )
    assert response.completion == "Hi"


def test_fake_transformer_lens_does_not_leak() -> None:
    """Runs after the fake-based tests; the provider module must not stay bound to the fake."""
    import inspect_ai.model._providers as providers_pkg

    for module in (
        sys.modules.get(PROVIDER_MODULE),
        providers_pkg.__dict__.get("transformer_lens"),
    ):
        assert getattr(module, "TransformerBridge", None) is not FakeTransformerBridge


@pytest.mark.anyio
@skip_if_no_transformer_lens
async def test_transformer_lens_api() -> None:
    """Test basic TransformerLens provider functionality."""
    # Import here to avoid import errors if transformer_lens is not installed
    from transformer_lens import TransformerBridge  # type: ignore

    # Create a small TransformerBridge model for testing
    tl_model = TransformerBridge.boot_transformers(
        "gpt2",  # Using small GPT-2 for testing
        device="cpu",  # Use CPU for testing to avoid GPU requirements
    )

    # Set up model args for the TransformerLens provider
    model_args = {
        "tl_model": tl_model,
        "tl_generate_args": {
            "max_new_tokens": 10,
            "temperature": 0.0,  # Deterministic for testing
            "do_sample": False,  # Greedy decoding for deterministic output
        },
    }

    # Create the model using Inspect
    model = get_model(
        "transformer_lens/test-model",  # Model name (not used by TransformerLens)
        config=GenerateConfig(max_tokens=10),
        **model_args,
    )

    # Test basic generation
    message = ChatMessageUser(content="Hello")
    response = await model.generate(input=[message])

    # Verify basic response structure
    assert len(response.completion) >= 1
    assert response.model == "test-model"  # Model name without provider prefix
    assert response.choices[0].message.content is not None
    assert len(response.choices[0].message.content) > 0


@pytest.mark.anyio
@skip_if_no_transformer_lens
@pytest.mark.parametrize(
    ("generate_args", "template_has_bos"),
    [
        pytest.param({}, True, id="template-bos"),
        pytest.param({"prepend_bos": True}, True, id="explicit-bos"),
        pytest.param({"prepend_bos": None}, True, id="bridge-default-bos"),
        pytest.param({"prepend_bos": None}, False, id="bridge-default-adds-bos"),
        pytest.param({"prepend_bos": True}, False, id="add-bos"),
        pytest.param({"output_logits": True}, True, id="structured-output"),
    ],
)
async def test_transformer_lens_real_chat_template(
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    generate_args: dict[str, bool | None],
    template_has_bos: bool,
) -> None:
    from transformer_lens import TransformerBridge

    bridge = TransformerBridge.boot_transformers("gpt2", device="cpu")
    tokenizer = bridge.tokenizer
    monkeypatch.setattr(
        tokenizer,
        "chat_template",
        ("{{ bos_token }}" if template_has_bos else "")
        + "{% for message in messages %}"
        "{{ message.role }}: {{ message.content }}\n{% endfor %}"
        "{% if add_generation_prompt %}assistant:{% endif %}",
    )
    expected_prompt = tokenizer(
        f"{tokenizer.bos_token}system: Be brief.\nuser: Hello\nassistant:",
        add_special_tokens=False,
        return_tensors="pt",
    )["input_ids"]
    generate = mocker.spy(bridge, "generate")
    model = get_model(
        "transformer_lens/test-model",
        memoize=False,
        tl_model=bridge,
        tl_generate_args={"max_new_tokens": 5, "do_sample": False, **generate_args},
    )

    response = await model.generate(
        input=[
            ChatMessageSystem(content="Be brief."),
            ChatMessageUser(content="Hello"),
        ]
    )

    prompt = generate.call_args.kwargs["input"]
    assert not isinstance(prompt, str)
    assert prompt.tolist() == expected_prompt.tolist()
    generated = generate.spy_return
    if generate_args.get("output_logits"):
        generated = generated.sequences
    prompt_length = expected_prompt.shape[-1]
    assert generated[0, :prompt_length].tolist() == expected_prompt[0].tolist()
    completion = tokenizer.decode(
        generated[0, prompt_length:], skip_special_tokens=True
    )
    assert completion
    assert response.completion == completion


@pytest.mark.anyio
@skip_if_no_transformer_lens
async def test_transformer_lens_chat_template_sanitizes_control_tokens(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    from transformer_lens import TransformerBridge

    bridge = TransformerBridge.boot_transformers("gpt2", device="cpu")
    tokenizer = bridge.tokenizer
    if not hasattr(tokenizer, "sanitize_control_tokens"):
        pytest.skip("Tokenizer does not support control-token sanitization")
    monkeypatch.setattr(tokenizer, "sanitize_control_tokens", True)
    monkeypatch.setattr(
        tokenizer, "chat_template", "{{ bos_token }} {{ messages[0].content }}"
    )
    generate = mocker.spy(bridge, "generate")
    model = get_model(
        "transformer_lens/test-model",
        memoize=False,
        tl_model=bridge,
        tl_generate_args={"max_new_tokens": 1, "do_sample": False},
    )

    await model.generate(
        input=[ChatMessageUser(content=f"Literal text {tokenizer.bos_token}")]
    )

    prompt = generate.call_args.kwargs["input"][0].tolist()
    assert prompt[0] == tokenizer.bos_token_id
    assert prompt.count(tokenizer.bos_token_id) == 1


@pytest.mark.anyio
@skip_if_no_transformer_lens
async def test_transformer_lens_missing_tl_model() -> None:
    """Test that TransformerLens provider raises error when tl_model is missing."""
    model_args = {
        "tl_generate_args": {
            "max_new_tokens": 10,
        },
    }

    with pytest.raises(AssertionError, match="tl_model is required in model_args"):
        get_model("transformer_lens/test-model", **model_args)  # type: ignore


@pytest.mark.anyio
@skip_if_no_transformer_lens
async def test_transformer_lens_missing_tl_generate_args() -> None:
    """Test that TransformerLens provider raises error when tl_generate_args is missing."""
    from transformer_lens import TransformerBridge

    tl_model = TransformerBridge.boot_transformers("gpt2", device="cpu")
    model_args = {
        "tl_model": tl_model,
    }

    with pytest.raises(
        AssertionError, match="tl_generate_args is required in model_args"
    ):
        get_model("transformer_lens/test-model", **model_args)


@pytest.mark.anyio
@skip_if_no_transformer_lens
async def test_transformer_lens_invalid_tl_model_type() -> None:
    """Test that TransformerLens provider raises error when tl_model is not a TransformerBridge."""
    model_args = {
        "tl_model": "not-a-transformer-bridge",
        "tl_generate_args": {
            "max_new_tokens": 10,
        },
    }

    with pytest.raises(
        AssertionError, match="tl_model must be a transformer_lens.TransformerBridge"
    ):
        get_model("transformer_lens/test-model", **model_args)  # type: ignore


@pytest.mark.anyio
@skip_if_no_transformer_lens
async def test_transformer_lens_multiple_messages() -> None:
    """Test TransformerLens provider with multiple chat messages."""
    from transformer_lens import TransformerBridge

    tl_model = TransformerBridge.boot_transformers("gpt2", device="cpu")
    model_args = {
        "tl_model": tl_model,
        "tl_generate_args": {
            "max_new_tokens": 5,
            "temperature": 0.0,
            "do_sample": False,
        },
    }

    model = get_model("transformer_lens/test-model", **model_args)

    # Test with multiple messages
    from inspect_ai.model import ChatMessageSystem

    messages = [
        ChatMessageSystem(content="You are a helpful assistant."),
        ChatMessageUser(content="Hello"),
    ]

    response = await model.generate(input=messages)  # type: ignore
    assert len(response.completion) >= 1
    assert response.choices[0].message.content is not None


@pytest.mark.anyio
@skip_if_no_transformer_lens
async def test_transformer_lens_with_eval_model_args_parameter() -> None:
    """Test TransformerLens provider using eval() with model_args parameter instead of keyword expansion."""
    # Import here to avoid import errors if transformer_lens is not installed
    from transformer_lens import TransformerBridge

    from inspect_ai import Task, eval_async
    from inspect_ai.dataset import Sample
    from inspect_ai.scorer import includes
    from inspect_ai.solver import generate

    # Create a small TransformerBridge model for testing
    tl_model = TransformerBridge.boot_transformers(
        "gpt2",  # Using small GPT-2 for testing
        device="cpu",  # Use CPU for testing to avoid GPU requirements
    )

    # Set up model args for the TransformerLens provider
    model_args = {
        "tl_model": tl_model,
        "tl_generate_args": {
            "max_new_tokens": 5,
            "temperature": 0.0,  # Deterministic for testing
            "do_sample": False,  # Greedy decoding for deterministic output
        },
    }

    # Create a simple task for testing
    task = Task(
        dataset=[Sample(input="Say hello", target="hello")],
        solver=generate(),
        scorer=includes(),
    )

    # Test eval() with model_args parameter instead of keyword expansion
    logs = await eval_async(
        tasks=task,
        model="transformer_lens/test-model",  # Model name (not used by TransformerLens)
        model_args=model_args,  # Using model_args parameter instead of keyword expansion
        limit=1,
    )

    # Verify the evaluation completed successfully
    assert len(logs) == 1
    log = logs[0]
    assert log.status == "success"
    assert log.samples is not None
    assert len(log.samples) == 1

    # Verify the sample was processed
    sample = log.samples[0]
    assert sample.output is not None
    assert sample.output.completion is not None
    assert len(sample.output.completion) > 0
