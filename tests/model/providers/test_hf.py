import contextlib
import importlib
import json
import sys
from collections.abc import Callable
from concurrent.futures import Future
from importlib.metadata import version
from threading import Thread
from types import ModuleType, SimpleNamespace
from typing import Any, Iterator, cast
from unittest.mock import MagicMock

import anyio
import numpy as np
import pytest
from test_helpers.utils import (
    skip_if_github_action,
    skip_if_no_accelerate,
    skip_if_no_torch,
    skip_if_no_transformers,
)

from inspect_ai._util._async import tg_collect
from inspect_ai._util.error import PrerequisiteError
from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageTool,
    ChatMessageUser,
    GenerateConfig,
    get_model,
)
from inspect_ai.model._model_info import MODEL_INFO_LOOKUP_API_KEY
from inspect_ai.tool import ToolDef, ToolInfo, ToolParam, ToolParams


@pytest.fixture
def model():
    return get_model(
        "hf/EleutherAI/pythia-70m",
        config=GenerateConfig(
            max_tokens=1,
            seed=42,
            temperature=0.01,
        ),
        # this allows us to run base models with the chat message scaffolding:
        chat_template="{% for message in messages %}{{ message.content }}{% endfor %}",
        tokenizer_call_args={"truncation": True, "max_length": 2},
    )


@pytest.fixture
def greedy_model():
    return get_model(
        "hf/EleutherAI/pythia-70m",
        config=GenerateConfig(max_tokens=5),
        # this allows us to run base models with the chat message scaffolding:
        chat_template="{% for message in messages %}{{ message.content }}{% endfor %}",
        tokenizer_call_args={"truncation": True, "max_length": 10},
        # greedy decoding, so that two calls generate the same tokens
        do_sample=False,
    )


@pytest.mark.anyio
@skip_if_github_action
@skip_if_no_transformers
@skip_if_no_accelerate
async def test_hf_api(model) -> None:
    message = ChatMessageUser(content="Lorem ipsum dolor")
    response = await model.generate(input=[message])
    assert response.usage.input_tokens == 2
    assert len(response.completion) >= 1


@skip_if_github_action
@skip_if_no_transformers
@skip_if_no_accelerate
async def test_hf_sampled_logprobs(model) -> None:
    response = await model.generate(
        "Once upon a time",
        config=GenerateConfig(
            max_tokens=16, temperature=1.0, logprobs=True, top_logprobs=1
        ),
    )
    logprobs = response.choices[0].logprobs
    assert logprobs is not None
    tokens = [lp.token for lp in logprobs.content]
    tokenizer = model.api.tokenizer
    ids = tokenizer.convert_tokens_to_ids(tokens)
    assert (
        tokenizer.decode(
            ids, skip_special_tokens=True, clean_up_tokenization_spaces=False
        )
        == response.completion
    )


@pytest.mark.anyio
@skip_if_github_action
@skip_if_no_transformers
@skip_if_no_accelerate
async def test_hf_api_with_stop_seqs(greedy_model) -> None:
    """Generation ends on the token that completes a stop sequence.

    The stop sequence is taken from what the model generates without one,
    because that text differs between transformers versions.
    """
    message = ChatMessageUser(content="https://")
    full = await greedy_model.generate(
        input=[message], config=GenerateConfig(logprobs=True)
    )
    assert full.choices[0].logprobs is not None
    # logprob tokens are raw tokenizer pieces (e.g. "Ġ" for a leading space),
    # so turn each one into the text it stands for
    from inspect_ai.model._providers.hf import HuggingFaceAPI

    tokenizer = cast(HuggingFaceAPI, greedy_model.api).tokenizer
    tokens = [
        tokenizer.convert_tokens_to_string([logprob.token])
        for logprob in full.choices[0].logprobs.content
    ]
    assert "".join(tokens) == full.completion

    # completed by the third token at the latest, which leaves tokens to cut
    assert len(tokens) > 3
    stop_seq = "".join(tokens[1:3])
    if not stop_seq.strip():
        pytest.skip(f"generated tokens 2-3 are whitespace only: {stop_seq!r}")
    expected_tokens = next(
        n for n in range(1, len(tokens) + 1) if stop_seq in "".join(tokens[:n])
    )

    response = await greedy_model.generate(
        input=[message], config=GenerateConfig(stop_seqs=[stop_seq])
    )
    assert response.completion == "".join(tokens[:expected_tokens])
    assert response.usage.output_tokens == expected_tokens
    assert len(response.completion) < len(full.completion)


@pytest.mark.anyio
@skip_if_github_action
@skip_if_no_transformers
@skip_if_no_accelerate
async def test_hf_api_fails(model) -> None:
    temp_before = model.config.temperature
    try:
        model.config.temperature = 0.0

        message = ChatMessageUser(content="Lorem ipsum dolor")
        with pytest.raises(Exception):
            await model.generate(input=[message])
    finally:
        model.config.temperature = temp_before


@skip_if_no_transformers
@skip_if_no_accelerate
def test_hf_trust_remote_code_default_false(monkeypatch) -> None:
    """trust_remote_code must default to False on both model and tokenizer calls."""
    from inspect_ai.model._providers.hf import HuggingFaceAPI

    calls: list[dict] = []

    def fake_from_pretrained(*args, **kwargs):
        calls.append({"args": args, "kwargs": kwargs})
        return MagicMock()

    monkeypatch.setattr(
        "transformers.AutoModelForCausalLM.from_pretrained", fake_from_pretrained
    )
    monkeypatch.setattr(
        "transformers.AutoTokenizer.from_pretrained", fake_from_pretrained
    )

    HuggingFaceAPI(model_name="EleutherAI/pythia-70m")

    assert len(calls) == 2
    for call in calls:
        assert call["kwargs"].get("trust_remote_code") is False


@skip_if_no_transformers
@skip_if_no_accelerate
def test_hf_trust_remote_code_explicit_true(monkeypatch) -> None:
    """An explicit trust_remote_code=True must reach both from_pretrained calls."""
    from inspect_ai.model._providers.hf import HuggingFaceAPI

    calls: list[dict] = []

    def fake_from_pretrained(*args, **kwargs):
        calls.append({"args": args, "kwargs": kwargs})
        return MagicMock()

    monkeypatch.setattr(
        "transformers.AutoModelForCausalLM.from_pretrained", fake_from_pretrained
    )
    monkeypatch.setattr(
        "transformers.AutoTokenizer.from_pretrained", fake_from_pretrained
    )

    HuggingFaceAPI(model_name="EleutherAI/pythia-70m", trust_remote_code=True)

    assert len(calls) == 2
    for call in calls:
        assert call["kwargs"].get("trust_remote_code") is True
    # trust_remote_code must be consumed, not also smuggled through **model_args
    # (it must appear exactly once per call, not duplicated as a positional/extra kwarg)
    for call in calls:
        kwargs = call["kwargs"]
        # only the explicit kwarg we passed; no duplicate via passthrough
        assert sum(1 for k in kwargs if k == "trust_remote_code") == 1


def _fake_module(name: str, **attrs: Any) -> ModuleType:
    module = ModuleType(name)
    for attr, value in attrs.items():
        setattr(module, attr, value)
    return module


@contextlib.contextmanager
def _hf_provider_with_fake_deps(
    monkeypatch: pytest.MonkeyPatch, **transformers_attrs: Any
) -> Iterator[ModuleType]:
    """Import the HF provider against stub `torch` and `transformers` modules."""
    fake_generation = _fake_module(
        "transformers.generation", StopStringCriteria=_FakeStopStringCriteria
    )
    monkeypatch.setitem(sys.modules, "transformers.generation", fake_generation)
    fake_transformers = _fake_module(
        "transformers",
        **{
            "AutoModelForCausalLM": object,
            "AutoTokenizer": object,
            "GenerationConfig": object,
            "PreTrainedTokenizerBase": object,
            "set_seed": lambda seed: None,
            "generation": fake_generation,
            **transformers_attrs,
        },
    )
    monkeypatch.setitem(sys.modules, "transformers", fake_transformers)
    fake_torch = _fake_module(
        "torch",
        Tensor=object,
        backends=SimpleNamespace(mps=SimpleNamespace(is_available=lambda: False)),
        cuda=SimpleNamespace(is_available=lambda: False),
        inference_mode=contextlib.nullcontext,
    )
    monkeypatch.setitem(sys.modules, "torch", fake_torch)

    module_name = "inspect_ai.model._providers.hf"
    previous_module = sys.modules.pop(module_name, None)
    try:
        yield importlib.import_module(module_name)
    finally:
        sys.modules.pop(module_name, None)
        if previous_module is not None:
            sys.modules[module_name] = previous_module


@pytest.mark.parametrize(
    "model_args",
    [
        {},
        {"tokenizer": "custom-tokenizer"},
        {"model_path": "local-model"},
        {"model_path": "local-model", "tokenizer_path": "custom-tokenizer"},
    ],
)
@pytest.mark.parametrize(
    ("api_key", "expected_token"),
    [
        ("hf-test-token", "hf-test-token"),
        # the model info lookup placeholder is not a credential and must not be
        # sent to the Hub: passing it makes the request unauthenticated and
        # stops huggingface_hub falling back to HF_TOKEN or the cached login
        (MODEL_INFO_LOOKUP_API_KEY, None),
    ],
)
def test_hf_api_key_reaches_model_and_tokenizer(
    monkeypatch: pytest.MonkeyPatch,
    model_args: dict[str, str],
    api_key: str,
    expected_token: str | None,
) -> None:
    model_calls: list[dict] = []
    tokenizer_calls: list[dict] = []

    class FakeAutoModelForCausalLM:
        @staticmethod
        def from_pretrained(*args, **kwargs):
            model_calls.append({"args": args, "kwargs": kwargs})
            return MagicMock()

    class FakeAutoTokenizer:
        @staticmethod
        def from_pretrained(*args, **kwargs):
            tokenizer_calls.append({"args": args, "kwargs": kwargs})
            return MagicMock()

    with _hf_provider_with_fake_deps(
        monkeypatch,
        AutoModelForCausalLM=FakeAutoModelForCausalLM,
        AutoTokenizer=FakeAutoTokenizer,
    ) as provider_module:
        provider_module.HuggingFaceAPI(
            model_name="private/model",
            api_key=api_key,
            **model_args,
        )

    assert model_calls[0]["kwargs"]["token"] == expected_token
    assert tokenizer_calls[0]["kwargs"]["token"] == expected_token


@skip_if_no_transformers
@skip_if_no_accelerate
def test_hf_trust_remote_code_rejects_non_bool(monkeypatch) -> None:
    """Non-bool trust_remote_code (e.g. a string from a malformed config) must be rejected."""
    from inspect_ai.model._providers.hf import HuggingFaceAPI

    monkeypatch.setattr(
        "transformers.AutoModelForCausalLM.from_pretrained",
        lambda *a, **k: MagicMock(),
    )
    monkeypatch.setattr(
        "transformers.AutoTokenizer.from_pretrained", lambda *a, **k: MagicMock()
    )

    with pytest.raises(ValueError, match="trust_remote_code must be a bool"):
        HuggingFaceAPI(model_name="EleutherAI/pythia-70m", trust_remote_code="true")


@skip_if_no_transformers
@skip_if_no_accelerate
def test_hf_disable_chat_template() -> None:
    model = get_model(
        "hf/EleutherAI/pythia-70m",
        config=GenerateConfig(
            max_tokens=1,
            seed=42,
            temperature=0.01,
        ),
        chat_template="{% for message in messages %}[{{ message.role }}] {{ message.content }}{% endfor %}",
        use_chat_template=False,
    )
    message = ChatMessageUser(content="Lorem ipsum dolor")
    chat = model.api.hf_chat([message], [])  # type: ignore[attr-defined]
    assert chat == "user: Lorem ipsum dolor\n"


@skip_if_no_transformers
@skip_if_no_accelerate
def test_hf_auto_model_class_selects_alternate_loader(monkeypatch) -> None:
    """auto_model_class must load the model via the named transformers class.

    Architectures such as the Mistral 3 series are not registered with
    AutoModelForCausalLM and must be loaded with e.g.
    AutoModelForImageTextToText.
    """
    from inspect_ai.model._providers.hf import HuggingFaceAPI

    causal_calls: list[dict] = []
    alternate_calls: list[dict] = []

    def fake_causal(*args, **kwargs):
        causal_calls.append({"args": args, "kwargs": kwargs})
        return MagicMock()

    class FakeAltModel:
        @staticmethod
        def from_pretrained(*args, **kwargs):
            alternate_calls.append({"args": args, "kwargs": kwargs})
            return MagicMock()

    # The provider uses the names and the module object it imported. After a
    # real model load, sys.modules["transformers"] can be a different object,
    # so patch everything through the provider module.
    provider = importlib.import_module(HuggingFaceAPI.__module__)
    monkeypatch.setattr(provider.AutoModelForCausalLM, "from_pretrained", fake_causal)
    monkeypatch.setattr(
        provider.AutoTokenizer, "from_pretrained", lambda *a, **k: MagicMock()
    )
    monkeypatch.setattr(
        provider.transformers, "FakeAltModel", FakeAltModel, raising=False
    )

    HuggingFaceAPI(model_name="EleutherAI/pythia-70m", auto_model_class="FakeAltModel")

    # the alternate class loads the model; the default is not used
    assert len(alternate_calls) == 1
    assert len(causal_calls) == 0


@skip_if_no_transformers
@skip_if_no_accelerate
def test_hf_auto_model_class_rejects_unknown(monkeypatch) -> None:
    """An auto_model_class that is not a transformers attribute must be rejected."""
    from inspect_ai.model._providers.hf import HuggingFaceAPI

    monkeypatch.setattr(
        "transformers.AutoModelForCausalLM.from_pretrained",
        lambda *a, **k: MagicMock(),
    )
    monkeypatch.setattr(
        "transformers.AutoTokenizer.from_pretrained", lambda *a, **k: MagicMock()
    )

    with pytest.raises(ValueError, match="not a valid"):
        HuggingFaceAPI(
            model_name="EleutherAI/pythia-70m",
            auto_model_class="NoSuchAutoModelClass",
        )


@skip_if_no_transformers
@skip_if_no_accelerate
def test_hf_chat_template_dict_methods() -> None:
    """Templates that call dict methods (e.g. Gemma's `message.get()`) must render."""
    model = get_model(
        "hf/EleutherAI/pythia-70m",
        config=GenerateConfig(
            max_tokens=1,
            seed=42,
            temperature=0.01,
        ),
        chat_template="{% for message in messages %}{{ message.get('reasoning', '') }}[{{ message['role'] }}] {{ message['content'] }}{% endfor %}",
    )
    message = ChatMessageUser(content="Lorem ipsum dolor")
    chat = model.api.hf_chat([message], [])  # type: ignore[attr-defined]
    assert chat == "[user] Lorem ipsum dolor"


async def test_hf_chat_template_does_not_double_bos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chat template that writes BOS must not get a second BOS at tokenize time.

    Regression test for #6350: the provider renders the chat template with
    tokenize=False and then tokenizes the rendered string, so the default
    add_special_tokens=True adds a second BOS for models whose template
    already writes one (e.g. Gemma, Llama 3).
    """
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        model = _FakeModel(101)
        tokenizer = _FakeBosTokenizer("gemma")
        api = _fake_hf_api_with_tokenizer(
            provider,
            "fake-gemma",
            model,
            tokenizer,
            chat_template="{% for message in messages %}{{ message['content'] }}{% endfor %}",
        )
        await _generate_drained_together(
            provider, [(api, GenerateConfig(max_tokens=1), "hi")]
        )

    assert tokenizer.calls[0].get("add_special_tokens") is False
    assert tokenizer.tokenized[0][0] == 2
    assert tokenizer.tokenized[0][1] != 2


async def test_hf_explicit_add_special_tokens_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit tokenizer_call_args add_special_tokens=True must be honoured."""
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        model = _FakeModel(101)
        tokenizer = _FakeBosTokenizer("gemma")
        api = _fake_hf_api_with_tokenizer(
            provider,
            "fake-gemma",
            model,
            tokenizer,
            chat_template="{% for message in messages %}{{ message['content'] }}{% endfor %}",
            tokenizer_call_args={"add_special_tokens": True},
        )
        await _generate_drained_together(
            provider, [(api, GenerateConfig(max_tokens=1), "hi")]
        )

    assert tokenizer.calls[0].get("add_special_tokens") is True
    assert tokenizer.tokenized[0][:2] == [2, 2]


async def test_hf_no_chat_template_keeps_default_special_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a chat template the prompt has no BOS, so tokenization is unchanged."""
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        model = _FakeModel(101)
        tokenizer = _FakeBosTokenizer("gemma")
        api = _fake_hf_api_with_tokenizer(
            provider, "fake-gemma", model, tokenizer, use_chat_template=False
        )
        await _generate_drained_together(
            provider, [(api, GenerateConfig(max_tokens=1), "hi")]
        )

    assert "add_special_tokens" not in tokenizer.calls[0]
    assert tokenizer.tokenized[0][0] == 2


@pytest.mark.parametrize(
    ("messages", "expected_chat"),
    [
        (
            [
                ChatMessageUser(content="What is 1+1?"),
                ChatMessageAssistant(content="1+1="),
            ],
            "<user>What is 1+1?</>\n<assistant>1+1=",
        ),
        (
            [ChatMessageUser(content="What is 1+1?")],
            "<user>What is 1+1?</>\n<assistant>",
        ),
    ],
    ids=["prefilled", "not_prefilled"],
)
def test_hf_chat_continues_prefilled_assistant_message(
    monkeypatch: pytest.MonkeyPatch,
    messages: list[ChatMessage],
    expected_chat: str,
) -> None:
    """A trailing assistant message is continued, not closed."""
    monkeypatch.setattr("inspect_ai._util.version.version", lambda package: "4.46.0")
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        api = _fake_hf_api_with_tokenizer(
            provider, "fake-chat", _FakeModel(101), _FakeChatTokenizer()
        )
        chat = api.hf_chat(messages, [])

    assert chat == expected_chat


@pytest.mark.parametrize(
    ("transformers_version", "expect_error"),
    [
        ("4.44.2", True),
        ("4.45.1", True),
        ("4.46.0", False),
    ],
    ids=["4.44.2", "4.45.1", "4.46.0"],
)
def test_hf_chat_prefill_transformers_version(
    monkeypatch: pytest.MonkeyPatch,
    transformers_version: str,
    expect_error: bool,
) -> None:
    """Templated prefills raise an upgrade error only for unsupported versions."""

    def fake_version(package: str) -> str:
        return transformers_version if package == "transformers" else version(package)

    # Version validation and error reporting each import their own metadata lookup.
    monkeypatch.setattr("inspect_ai._util.version.version", fake_version)
    monkeypatch.setattr("inspect_ai._util.error.version", fake_version)

    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        api = _fake_hf_api_with_tokenizer(
            provider, "fake-chat", _FakeModel(101), _FakeChatTokenizer()
        )
        messages = [
            ChatMessageUser(content="What is 1+1?"),
            ChatMessageAssistant(content="1+1="),
        ]

        if expect_error:
            with pytest.raises(PrerequisiteError, match="transformers") as exc_info:
                api.hf_chat(messages, [])

            error_message = str(exc_info.value.message)
            assert transformers_version in error_message
            assert "4.46.0" in error_message
        else:
            api.hf_chat(messages, [])


class _FakeStopStringCriteria:
    def __init__(self, tokenizer: Any, stop_strings: list[str]) -> None:
        self.stop_strings = tuple(stop_strings)


class _FakeTensor:
    def __init__(self, rows: list[list[int]]) -> None:
        self.rows = rows

    def to(self, device: str) -> "_FakeTensor":
        return self

    def size(self, dim: int) -> int:
        return len(self.rows[0]) if dim == 1 else len(self.rows)

    def __getitem__(self, index: tuple[slice, slice]) -> "_FakeTensor":
        rows, cols = index
        return _FakeTensor([row[cols] for row in self.rows[rows]])

    def sum(self, dim: int) -> SimpleNamespace:
        assert dim == 1
        sums = [sum(row) for row in self.rows]
        return SimpleNamespace(tolist=lambda: sums)

    def tolist(self) -> list[list[int]]:
        return self.rows

    @property
    def shape(self) -> tuple[int, int]:
        return (len(self.rows), len(self.rows[0]))


class _FakeTokenizer:
    chat_template = None
    eos_token = "<eos>"
    pad_token_id: int | None = 2

    def __init__(self, name: str) -> None:
        self.name = name

    def __call__(self, input: list[str], **kwargs: Any) -> dict[str, _FakeTensor]:
        # without a chat template each prompt is "user: <token id>\n"
        ids = [[int(text.split(":")[1])] for text in input]
        return {
            "input_ids": _FakeTensor(ids),
            "attention_mask": _FakeTensor([[1] for _ in ids]),
        }

    def batch_decode(self, sequences: _FakeTensor, **kwargs: Any) -> list[str]:
        return [f"{self.name}:{row}" for row in sequences.rows]


class _FakeGenerationConfig:
    def __init__(self, pad_token_id: int = 0) -> None:
        self.pad_token_id = pad_token_id

    def to_json_string(self, use_diff: bool = True) -> str:
        return '{"transformers_version": "0.0.0"}'


class _FakeModel:
    device = "cpu"
    generation_config = _FakeGenerationConfig()

    def __init__(
        self,
        token: int,
        error: Exception | None = None,
        hidden_states: Any = None,
    ) -> None:
        self.token = token
        self.error = error
        self.hidden_states = hidden_states
        self.calls: list[tuple[list[int], dict[str, Any]]] = []

    def generate(
        self, input_ids: _FakeTensor, attention_mask: _FakeTensor, **kwargs: Any
    ) -> SimpleNamespace:
        self.calls.append(([row[0] for row in input_ids.rows], kwargs))
        if self.error is not None:
            raise self.error
        return SimpleNamespace(
            sequences=_FakeTensor([row + [self.token] for row in input_ids.rows]),
            logits=None,
            hidden_states=self.hidden_states,
        )


class _FakeBosTokenizer:
    """Mimics a Gemma/Llama 3 tokenizer: the chat template writes the BOS.

    `apply_chat_template` renders a string starting with a BOS token id, and
    `__call__` prepends a second BOS id unless `add_special_tokens=False`,
    matching `transformers` behaviour for a rendered template string.
    """

    chat_template = "fake-gemma-template"
    eos_token = "<eos>"
    bos_token_id = 2
    pad_token_id = 1

    def __init__(self, name: str) -> None:
        self.name = name
        self.calls: list[dict[str, Any]] = []
        self.tokenized: list[list[int]] = []

    def apply_chat_template(self, messages: list[dict[str, Any]], **kwargs: Any) -> str:
        turns = "".join(
            f"<start_of_turn>{message['role']}\n{message['content']}<end_of_turn>\n"
            for message in messages
        )
        return f"<bos>{turns}<start_of_turn>model\n"

    def __call__(self, input: list[str], **kwargs: Any) -> dict[str, _FakeTensor]:
        self.calls.append(dict(kwargs))
        rows = []
        for text in input:
            # the rendered "<bos>" text tokenizes to a leading BOS id
            ids = [self.bos_token_id] + [100 + i for i in range(len(text.split()))]
            if kwargs.get("add_special_tokens", True):
                ids = [self.bos_token_id] + ids
            rows.append(ids)
            self.tokenized.append(ids)
        return {
            "input_ids": _FakeTensor(rows),
            "attention_mask": _FakeTensor([[1] * len(row) for row in rows]),
        }

    def batch_decode(self, sequences: _FakeTensor, **kwargs: Any) -> list[str]:
        return [f"{self.name}:{row}" for row in sequences.rows]


class _FakeChatTokenizer:
    """Renders `<role>content</>` turns."""

    chat_template = "fake-template"
    eos_token = "</>"

    def apply_chat_template(
        self,
        messages: list[dict[str, Any]],
        add_generation_prompt: bool = False,
        continue_final_message: bool = False,
        **kwargs: Any,
    ) -> str:
        chat = "\n".join(
            f"<{m['role']}>{m['content']}{self.eos_token}" for m in messages
        )
        if continue_final_message:
            return chat.removesuffix(self.eos_token)
        if add_generation_prompt:
            return f"{chat}\n<assistant>"
        return chat


def _fake_hf_api_with_tokenizer(
    provider: ModuleType,
    name: str,
    model: _FakeModel,
    tokenizer: _FakeBosTokenizer | _FakeChatTokenizer,
    **api_kwargs: Any,
) -> Any:
    setattr(
        provider,
        "AutoModelForCausalLM",
        SimpleNamespace(from_pretrained=lambda *args, **kwargs: model),
    )
    setattr(
        provider,
        "AutoTokenizer",
        SimpleNamespace(from_pretrained=lambda *args, **kwargs: tokenizer),
    )
    return provider.HuggingFaceAPI(model_name=name, **api_kwargs)


def _fake_hf_api(provider: ModuleType, name: str, model: _FakeModel) -> Any:
    tokenizer = _FakeTokenizer(name)
    setattr(
        provider,
        "AutoModelForCausalLM",
        SimpleNamespace(from_pretrained=lambda *args, **kwargs: model),
    )
    setattr(
        provider,
        "AutoTokenizer",
        SimpleNamespace(from_pretrained=lambda *args, **kwargs: tokenizer),
    )
    return provider.HuggingFaceAPI(model_name=name, use_chat_template=False)


def _generation_settings(kwargs: dict[str, Any]) -> dict[str, Any]:
    return {
        key: [criteria.stop_strings for criteria in value]
        if key == "stopping_criteria"
        else value
        for key, value in kwargs.items()
    }


async def _hf_generate(
    api: Any,
    config: GenerateConfig,
    prompt: str,
    tools: list[ToolInfo] | None = None,
) -> Any:
    try:
        return await api.generate(
            input=[ChatMessageUser(content=prompt)],
            tools=tools or [],
            tool_choice="auto" if tools else "none",
            config=config,
        )
    except Exception as ex:
        return ex


async def _generate_drained_together(
    provider: ModuleType,
    requests: list[tuple[Any, GenerateConfig, str]],
    tools: list[ToolInfo] | None = None,
) -> list[Any]:
    """Queue every request, then drain and generate them as the worker does."""
    # stops batched_generate() from starting the worker thread
    setattr(provider, "batch_thread", Thread())
    results: list[Any] = [None] * len(requests)

    async def run(i: int, api: Any, config: GenerateConfig, prompt: str) -> None:
        results[i] = await _hf_generate(api, config, prompt, tools=tools)

    async with anyio.create_task_group() as tg:
        for i, (api, config, prompt) in enumerate(requests):
            tg.start_soon(run, i, api, config, prompt)
        while provider.batch_queue.qsize() < len(requests):
            await anyio.sleep(0.01)
        while not provider.batch_queue.empty():
            for batch in provider._drain_batches(provider.batch_queue, timeout=0):
                provider._generate_batch(batch)
    return results


async def test_hf_batches_requests_for_each_model_separately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        model_a, model_b = _FakeModel(101), _FakeModel(202)
        api_a = _fake_hf_api(provider, "a", model_a)
        api_b = _fake_hf_api(provider, "b", model_b)
        config = GenerateConfig(temperature=0.5)

        # the real worker thread drains all three requests at once
        results = await tg_collect(
            [
                lambda: _hf_generate(api_a, config, "1"),
                lambda: _hf_generate(api_b, config, "2"),
                lambda: _hf_generate(api_a, config, "3"),
            ]
        )

    assert [result.completion for result in results] == [
        "a:[101]",
        "b:[202]",
        "a:[101]",
    ]
    assert [sorted(prompts) for prompts, _ in model_a.calls] == [[1, 3]]
    assert [prompts for prompts, _ in model_b.calls] == [[2]]


@pytest.mark.parametrize(
    ("config_a", "config_b", "setting", "value_a", "value_b"),
    [
        (
            GenerateConfig(temperature=0.5),
            GenerateConfig(temperature=0.9),
            "temperature",
            0.5,
            0.9,
        ),
        (
            GenerateConfig(max_tokens=5),
            GenerateConfig(max_tokens=10),
            "max_new_tokens",
            5,
            10,
        ),
        (
            GenerateConfig(stop_seqs=["x"]),
            GenerateConfig(stop_seqs=["y"]),
            "stopping_criteria",
            [("x",)],
            [("y",)],
        ),
    ],
)
async def test_hf_batches_requests_for_each_config_separately(
    monkeypatch: pytest.MonkeyPatch,
    config_a: GenerateConfig,
    config_b: GenerateConfig,
    setting: str,
    value_a: Any,
    value_b: Any,
) -> None:
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        model = _FakeModel(101)
        api = _fake_hf_api(provider, "a", model)
        await _generate_drained_together(
            provider, [(api, config_a, "1"), (api, config_b, "2"), (api, config_a, "3")]
        )

    assert len(model.calls) == 2
    assert {
        tuple(sorted(prompts)): _generation_settings(kwargs)[setting]
        for prompts, kwargs in model.calls
    } == {(1, 3): value_a, (2,): value_b}


async def test_hf_batches_same_model_and_config_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        model = _FakeModel(101)
        api = _fake_hf_api(provider, "a", model)
        # equal configs, but each call builds its own partials and stop criteria
        results = await _generate_drained_together(
            provider,
            [
                (api, GenerateConfig(temperature=0.5, stop_seqs=["x"]), prompt)
                for prompt in ["1", "2", "3"]
            ],
        )

    assert [result.completion for result in results] == ["a:[101]"] * 3
    assert [sorted(prompts) for prompts, _ in model.calls] == [[1, 2, 3]]


class _PaddingTokenizer(_FakeTokenizer):
    """Prompt "user: N" is N tokens, left-padded to the longest in the batch."""

    pad_token_id = 0

    def __call__(self, input: list[str], **kwargs: Any) -> dict[str, _FakeTensor]:
        lengths = [int(text.split(":")[1]) for text in input]
        longest = max(lengths)
        return {
            "input_ids": _FakeTensor([[0] * (longest - n) + [7] * n for n in lengths]),
            "attention_mask": _FakeTensor(
                [[0] * (longest - n) + [1] * n for n in lengths]
            ),
        }


class _EosGenerationConfig(_FakeGenerationConfig):
    def __init__(self, pad_token_id: int, eos: list[int]) -> None:
        super().__init__(pad_token_id)
        self.eos_token_id = eos


class _PaddingModel(_FakeModel):
    """Generates N tokens for an N-token prompt, ending with EOS.

    Like `transformers`, sequences that finish early are padded with
    `pad_token_id` to the longest generation in the batch.
    """

    EOS = 2

    def __init__(self, token: int) -> None:
        super().__init__(token)
        self.generation_config = _EosGenerationConfig(pad_token_id=3, eos=[self.EOS])

    def generate(
        self, input_ids: _FakeTensor, attention_mask: _FakeTensor, **kwargs: Any
    ) -> SimpleNamespace:
        pad = kwargs["pad_token_id"]
        lengths = [sum(row) for row in attention_mask.rows]
        longest = max(lengths)
        return SimpleNamespace(
            sequences=_FakeTensor(
                [
                    row + [5] * (n - 1) + [self.EOS] + [pad] * (longest - n)
                    for row, n in zip(input_ids.rows, lengths)
                ]
            ),
            logits=None,
            hidden_states=None,
        )


async def test_hf_batched_usage_excludes_padding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        tokenizer = _PaddingTokenizer("a")
        api = _fake_hf_api_with_tokenizer(
            provider,
            "a",
            _PaddingModel(0),
            cast(Any, tokenizer),
            use_chat_template=False,
        )
        results = await _generate_drained_together(
            provider,
            [(api, GenerateConfig(), prompt) for prompt in ["2", "10"]],
        )

    usage = [(r.usage.input_tokens, r.usage.output_tokens) for r in results]
    assert usage == [(2, 2), (10, 10)]
    assert [r.usage.total_tokens for r in results] == [4, 20]


@pytest.mark.parametrize(
    ("tokenizer_pad", "config_pad", "expected"),
    [(0, 3, 0), (None, 3, 3), (None, None, 2)],
)
def test_hf_end_tokens_pad_id_matches_generate(
    monkeypatch: pytest.MonkeyPatch,
    tokenizer_pad: int | None,
    config_pad: int | None,
    expected: int,
) -> None:
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        model = SimpleNamespace(
            generation_config=SimpleNamespace(eos_token_id=[2], pad_token_id=config_pad)
        )
        tokenizer = SimpleNamespace(pad_token_id=tokenizer_pad)
        end_tokens = provider.HuggingFaceAPI._end_tokens(
            SimpleNamespace(model=model, tokenizer=tokenizer)
        )
    assert end_tokens.pad_token_id == expected
    assert end_tokens.eos_token_ids == frozenset({2})


@pytest.mark.parametrize(
    ("eos", "expected_eos", "expected_pad"),
    [
        (2, {2}, 2),
        ((2, 7), {2, 7}, 2),
        ([7, 2], {2, 7}, 7),
        (None, set(), None),
    ],
)
def test_hf_end_tokens_eos_forms(
    monkeypatch: pytest.MonkeyPatch,
    eos: int | tuple[int, ...] | list[int] | None,
    expected_eos: set[int],
    expected_pad: int | None,
) -> None:
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        model = SimpleNamespace(
            generation_config=SimpleNamespace(eos_token_id=eos, pad_token_id=None)
        )
        tokenizer = SimpleNamespace(pad_token_id=None)
        end_tokens = provider.HuggingFaceAPI._end_tokens(
            SimpleNamespace(model=model, tokenizer=tokenizer)
        )
    assert end_tokens.eos_token_ids == frozenset(expected_eos)
    assert end_tokens.pad_token_id == expected_pad


def test_hf_no_eos_keeps_trailing_pad_id_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # without an EOS id `generate` doesn't pad finished rows, so real trailing
    # tokens equal to the tokenizer's pad id are output, not padding
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        model = SimpleNamespace(
            generation_config=SimpleNamespace(eos_token_id=None, pad_token_id=None)
        )
        tokenizer = SimpleNamespace(pad_token_id=2)
        end_tokens = provider.HuggingFaceAPI._end_tokens(
            SimpleNamespace(model=model, tokenizer=tokenizer)
        )
        assert end_tokens == provider.EndTokens(
            eos_token_ids=frozenset(), pad_token_id=None
        )
        assert provider._output_length([5, 2, 5, 2], end_tokens) == 4


def test_hf_empty_eos_list_keeps_pad_id(monkeypatch: pytest.MonkeyPatch) -> None:
    # `generate` still adds an EOS stopping criterion for an empty EOS list,
    # so rows that end on a stop string are padded
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        model = SimpleNamespace(
            generation_config=SimpleNamespace(eos_token_id=[], pad_token_id=None)
        )
        tokenizer = SimpleNamespace(pad_token_id=2)
        end_tokens = provider.HuggingFaceAPI._end_tokens(
            SimpleNamespace(model=model, tokenizer=tokenizer)
        )
    assert end_tokens == provider.EndTokens(eos_token_ids=frozenset(), pad_token_id=2)


@pytest.mark.parametrize(
    ("tokens", "eos", "pad", "expected"),
    [
        pytest.param([5, 0, 0], {2}, 0, 1, id="pad-not-eos-trailing-run"),
        pytest.param([0, 0, 0], {2}, 0, 0, id="all-pad-pad-not-eos"),
        pytest.param([5, 6, 7], {2}, 0, 3, id="no-eos-no-pad"),
        pytest.param([5, 6, 7], set(), None, 3, id="no-end-tokens"),
        pytest.param([], {2}, 2, 0, id="empty"),
    ],
)
def test_hf_output_length_edge_cases(
    monkeypatch: pytest.MonkeyPatch,
    tokens: list[int],
    eos: set[int],
    pad: int | None,
    expected: int,
) -> None:
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        end_tokens = provider.EndTokens(eos_token_ids=frozenset(eos), pad_token_id=pad)
        assert provider._output_length(tokens, end_tokens) == expected


class _FakeLogprobs:
    """Stands in for the stacked `[batch, step, vocab]` logprobs tensor."""

    def __init__(self, rows: list[list[float]]) -> None:
        self.rows = rows

    @property
    def shape(self) -> tuple[int, int]:
        return (len(self.rows), len(self.rows[0]))

    def __getitem__(self, index: int) -> list[float]:
        return self.rows[index]


@pytest.mark.parametrize(
    ("generation_config", "outputs", "expected"),
    [
        pytest.param(
            SimpleNamespace(eos_token_id=[2], pad_token_id=3),
            [[5, 2, 3, 3], [5, 5, 5, 2]],
            [2, 4],
            id="eos-then-pad",
        ),
        pytest.param(
            SimpleNamespace(eos_token_id=2, pad_token_id=None),
            [[5, 2, 2, 2], [5, 5, 5, 2]],
            [2, 4],
            id="pad-is-eos",
        ),
        pytest.param(
            SimpleNamespace(eos_token_id=2, pad_token_id=3),
            [[5, 5, 2, 3], [5, 5, 5, 5]],
            [3, 4],
            id="int-eos",
        ),
        pytest.param(
            # the first sample ended on a stop string (token 9), not EOS
            SimpleNamespace(eos_token_id=[2], pad_token_id=3),
            [[5, 9, 3, 3], [5, 5, 5, 2]],
            [2, 4],
            id="stop-string",
        ),
        pytest.param(
            # pad is EOS (the tokenizer's pad is set to its EOS): a stop-string
            # sample that was then padded counts its first pad as EOS
            SimpleNamespace(eos_token_id=[2], pad_token_id=2),
            [[5, 9, 2, 2], [5, 5, 5, 2]],
            [3, 4],
            id="stop-string-pad-is-eos",
        ),
        pytest.param(
            # a pad id generated mid-text is counted; only the trailing run is
            # padding
            SimpleNamespace(eos_token_id=[2], pad_token_id=3),
            [[5, 3, 5, 2], [3, 5, 3, 3]],
            [4, 2],
            id="pad-generated-mid-text",
        ),
    ],
)
def test_hf_generate_batch_trims_padding(
    monkeypatch: pytest.MonkeyPatch,
    generation_config: SimpleNamespace,
    outputs: list[list[int]],
    expected: list[int],
) -> None:
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        model = SimpleNamespace(generation_config=generation_config)
        end_tokens = provider.HuggingFaceAPI._end_tokens(
            SimpleNamespace(model=model, tokenizer=SimpleNamespace(pad_token_id=None))
        )

        # step-major logits, one value per sample, as `generate` returns them
        steps = len(outputs[0])
        logits = tuple(
            [float(10 * b + t) for b in range(len(outputs))] for t in range(steps)
        )
        monkeypatch.setattr(
            provider.torch,
            "stack",
            lambda steps: SimpleNamespace(
                transpose=lambda *dims: _FakeLogprobs(
                    [list(row) for row in zip(*steps)]
                )
            ),
            raising=False,
        )
        monkeypatch.setattr(
            provider.torch,
            "nn",
            SimpleNamespace(functional=SimpleNamespace(log_softmax=lambda x, dim: x)),
            raising=False,
        )

        # one-token prompts, so the generated tokens follow column 0
        input_ids = _FakeTensor([[7] for _ in outputs])

        def generator(input_ids: _FakeTensor, attention_mask: _FakeTensor) -> Any:
            return SimpleNamespace(
                sequences=_FakeTensor(
                    [row + out for row, out in zip(input_ids.rows, outputs)]
                ),
                logits=logits,
                hidden_states=None,
            )

        items = [
            provider._QueueItem(
                input=provider.GenerateInput(
                    input=f"user: {i}",
                    device="cpu",
                    tokenizer=lambda texts: {
                        "input_ids": input_ids,
                        "attention_mask": _FakeTensor([[1] for _ in texts]),
                    },
                    generator=generator,
                    decoder=lambda sequences: [str(r) for r in sequences.rows],
                    batch_size=len(outputs),
                    end_tokens=end_tokens,
                ),
                future=Future(),
                key=None,
            )
            for i in range(len(outputs))
        ]
        provider._generate_batch(items)
        results = [item.future.result(timeout=0) for item in items]

    assert [r.output_tokens for r in results] == expected
    assert [r.input_tokens for r in results] == [1] * len(outputs)
    assert [len(r.logprobs) for r in results] == expected
    assert results[0].logprobs == [float(t) for t in range(expected[0])]


class _SequenceModel(_FakeModel):
    """Generates predetermined token sequences keyed by each prompt's first id."""

    EOS = 2

    def __init__(self, sequences: dict[int, list[int]]) -> None:
        super().__init__(0)
        self.sequences = sequences
        self.generation_config = _EosGenerationConfig(pad_token_id=3, eos=[self.EOS])

    def generate(
        self, input_ids: _FakeTensor, attention_mask: _FakeTensor, **kwargs: Any
    ) -> SimpleNamespace:
        self.calls.append(([row[0] for row in input_ids.rows], kwargs))
        pad = kwargs.get("pad_token_id", self.generation_config.pad_token_id)
        generated = [list(self.sequences[row[0]]) for row in input_ids.rows]
        longest = max(len(seq) for seq in generated)
        return SimpleNamespace(
            sequences=_FakeTensor(
                [
                    row + seq + [pad] * (longest - len(seq))
                    for row, seq in zip(input_ids.rows, generated)
                ]
            ),
            logits=None,
            hidden_states=None,
        )


@pytest.mark.parametrize(
    ("top", "known", "token"), [(None, "B", "B"), (1, "B", "B"), (1, None, "")]
)
async def test_hf_sampled_logprobs_outside_top_k(
    monkeypatch: pytest.MonkeyPatch, top: int | None, known: str | None, token: str
) -> None:
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        model = _SequenceModel({1: [1, 2], 2: [0, 1, 0]})
        api = _fake_hf_api(provider, "a", model)
        api.tokenizer.convert_ids_to_tokens = ["A", known, "<eos>"].__getitem__
        generate = model.generate

        def with_logits(*args: Any, **kwargs: Any) -> SimpleNamespace:
            result = generate(*args, **kwargs)
            result.logits = (np.log([[0.7, 0.2, 0.1]] * 2),) * 3
            return result

        monkeypatch.setattr(model, "generate", with_logits)

        class Scores(np.ndarray[Any, Any]):
            def topk(self, k: int, dim: int) -> tuple[Any, Any]:
                indices = np.argsort(-self, axis=dim)[:, :k]
                return np.take_along_axis(self, indices, axis=dim), indices

        provider.torch.stack = lambda steps: SimpleNamespace(
            transpose=lambda *dims: np.stack(steps, axis=1).view(Scores)
        )
        provider.torch.nn = SimpleNamespace(
            functional=SimpleNamespace(log_softmax=lambda x, dim: x)
        )
        config = GenerateConfig(logprobs=True, top_logprobs=top)
        short, long = await _generate_drained_together(
            provider, [(api, config, "1"), (api, config, "2")]
        )

    first, eos = short.choices[0].logprobs.content
    assert first.token == token
    assert first.bytes == [ord(c) for c in token]
    assert first.logprob == pytest.approx(np.log(0.2))
    assert [lp.token for lp in first.top_logprobs] == ["A"]
    assert eos.token == "<eos>"
    assert [lp.token for lp in long.choices[0].logprobs.content] == ["A", token, "A"]


class _DecodedTokenizer(_FakeTokenizer):
    """Maps generated token rows to predetermined decoded strings."""

    def __init__(
        self,
        name: str,
        decoded: dict[tuple[int, ...], str],
        pad_token_id: int | None = _FakeTokenizer.pad_token_id,
    ) -> None:
        super().__init__(name)
        self.decoded = decoded
        self.pad_token_id = pad_token_id

    def batch_decode(self, sequences: _FakeTensor, **kwargs: Any) -> list[str]:
        return [
            self.decoded.get(tuple(row), f"{self.name}:{row}") for row in sequences.rows
        ]


async def test_hf_stop_reason_max_tokens_and_eos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        model = _SequenceModel(
            {
                1: [5, 5, 5, 5],  # fills max_tokens=4 with no EOS -> max_tokens
                2: [5, 2],  # ends on EOS early, padded to 4 -> stop
                3: [5, 5, 5, 2],  # EOS as the very last allowed token -> stop
            }
        )
        api = _fake_hf_api(provider, "a", model)
        config = GenerateConfig(max_tokens=4)
        results = await _generate_drained_together(
            provider, [(api, config, "1"), (api, config, "2"), (api, config, "3")]
        )

    assert [r.stop_reason for r in results] == ["max_tokens", "stop", "stop"]
    assert [r.choices[0].stop_reason for r in results] == [
        "max_tokens",
        "stop",
        "stop",
    ]
    assert [r.usage.output_tokens for r in results] == [4, 2, 4]


async def test_hf_stop_reason_stop_sequence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        model = _SequenceModel(
            {
                1: [5, 6],  # stops early on stop sequence (max_tokens=5)
                # hits stop sequence on the last allowed token (max_tokens=2)
                2: [5, 6],
                3: [5, 7],  # fills max_tokens=2 without hitting stop sequence
                # stops early before max_tokens=5 with stop_seqs set, decoded text
                # omits the stop string (e.g. a special-token stop sequence)
                4: [5, 8],
            }
        )
        tokenizer = _DecodedTokenizer(
            "a",
            {
                (5, 6): "hello STOP",
                (5, 7): "hello world",
                (5, 8): "hello",
            },
        )
        api = _fake_hf_api_with_tokenizer(
            provider,
            "a",
            model,
            cast(Any, tokenizer),
            use_chat_template=False,
        )
        early = await _generate_drained_together(
            provider, [(api, GenerateConfig(max_tokens=5, stop_seqs=["STOP"]), "1")]
        )
        last_allowed = await _generate_drained_together(
            provider, [(api, GenerateConfig(max_tokens=2, stop_seqs=["STOP"]), "2")]
        )
        truncated = await _generate_drained_together(
            provider, [(api, GenerateConfig(max_tokens=2, stop_seqs=["STOP"]), "3")]
        )
        early_stripped = await _generate_drained_together(
            provider, [(api, GenerateConfig(max_tokens=5, stop_seqs=["STOP"]), "4")]
        )

        # batched (pad != eos, pad_token_id=3): sample 1 stops early on stop
        # sequence and is padded with 3 (exercising output_tokens < len(tokens)),
        # sample 2 fills max_tokens=4 without hitting stop sequence or EOS
        batched_model = _SequenceModel(
            {
                1: [5, 6],
                2: [5, 7, 7, 7],
            }
        )
        batched_tokenizer = _DecodedTokenizer(
            "a",
            {
                (5, 6, 3, 3): "hello STOP",
                (5, 7, 7, 7): "hello world",
            },
            pad_token_id=3,
        )
        batched_api = _fake_hf_api_with_tokenizer(
            provider,
            "a",
            batched_model,
            cast(Any, batched_tokenizer),
            use_chat_template=False,
        )
        batched_config = GenerateConfig(max_tokens=4, stop_seqs=["STOP"])
        batched = await _generate_drained_together(
            provider,
            [(batched_api, batched_config, "1"), (batched_api, batched_config, "2")],
        )

        # batched (pad == eos, pad_token_id=2): sample 1 stops early on stop
        # sequence and is padded with 2 (EOS)
        pad_eos_model = _SequenceModel(
            {
                1: [5, 6],
                2: [5, 7, 7, 7],
            }
        )
        pad_eos_tokenizer = _DecodedTokenizer(
            "a",
            {
                (5, 6, 2, 2): "hello STOP",
                (5, 7, 7, 7): "hello world",
            },
            pad_token_id=2,
        )
        pad_eos_api = _fake_hf_api_with_tokenizer(
            provider,
            "a",
            pad_eos_model,
            cast(Any, pad_eos_tokenizer),
            use_chat_template=False,
        )
        pad_eos = await _generate_drained_together(
            provider,
            [(pad_eos_api, batched_config, "1"), (pad_eos_api, batched_config, "2")],
        )

    assert early[0].completion == "hello STOP"
    assert early[0].stop_reason == "stop"
    assert last_allowed[0].completion == "hello STOP"
    assert last_allowed[0].stop_reason == "stop"
    assert truncated[0].completion == "hello world"
    assert truncated[0].stop_reason == "max_tokens"
    assert early_stripped[0].completion == "hello"
    assert early_stripped[0].stop_reason == "stop"
    assert [r.completion for r in batched] == ["hello STOP", "hello world"]
    assert [r.usage.output_tokens for r in batched] == [2, 4]
    assert [r.stop_reason for r in batched] == ["stop", "max_tokens"]
    assert [r.completion for r in pad_eos] == ["hello STOP", "hello world"]
    assert [r.usage.output_tokens for r in pad_eos] == [3, 4]
    assert [r.stop_reason for r in pad_eos] == ["stop", "max_tokens"]


async def test_hf_stop_reason_tool_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = ToolInfo(
        name="get_weather",
        description="Get weather",
        parameters=ToolParams(
            properties={"city": ToolParam(type="string")},
            required=["city"],
        ),
    )
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        model = _SequenceModel(
            {
                1: [5, 2],
                2: [6, 2],
                3: [7, 7, 7, 7],
            }
        )
        tokenizer = _DecodedTokenizer(
            "a",
            {
                (5, 2, 2, 2): (
                    '<tool_call>{"name": "get_weather", "arguments": {"city": "Paris"}}'
                    "</tool_call>"
                ),
                (6, 2, 2, 2): "Sunny in Paris",
                (7, 7, 7, 7): (
                    '<tool_call>{"name": "get_weather", "arguments": {"city": "Paris"}}'
                    '</tool_call><tool_call>{"name": "get_weather"'
                ),
            },
        )
        api = _fake_hf_api_with_tokenizer(
            provider,
            "a",
            model,
            cast(Any, tokenizer),
            use_chat_template=False,
        )
        config = GenerateConfig(max_tokens=4)
        results = await _generate_drained_together(
            provider,
            [(api, config, "1"), (api, config, "2"), (api, config, "3")],
            tools=[tool],
        )

    assert results[0].stop_reason == "tool_calls"
    assert results[0].message.tool_calls is not None
    assert len(results[0].message.tool_calls) == 1
    assert results[0].message.tool_calls[0].function == "get_weather"
    assert results[0].message.tool_calls[0].arguments == {"city": "Paris"}
    assert results[1].stop_reason == "stop"
    assert results[1].completion == "Sunny in Paris"
    assert results[1].message.tool_calls is None
    assert results[2].stop_reason == "max_tokens"
    assert results[2].message.tool_calls is not None
    assert len(results[2].message.tool_calls) == 1


def test_hf_stop_reason_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        end_tokens = provider.EndTokens(eos_token_ids=frozenset({2}), pad_token_id=3)
        # max_new_tokens=None, no EOS, full row -> "unknown"
        assert (
            provider._stop_reason(
                tokens=[5, 6, 7],
                output_tokens=3,
                end_tokens=end_tokens,
                max_new_tokens=None,
                output="hello",
                stop_seqs=(),
            )
            == "unknown"
        )
        # trailing non-EOS padding -> "stop" even without stop_seqs or EOS
        assert (
            provider._stop_reason(
                tokens=[5, 6, 3, 3],
                output_tokens=2,
                end_tokens=end_tokens,
                max_new_tokens=4,
                output="hello",
                stop_seqs=(),
            )
            == "stop"
        )


@pytest.mark.parametrize(
    ("model_pad_id", "tokenizer_pad_id"),
    [(0, 2), (2, 0)],
)
async def test_hf_batch_generation_uses_tokenizer_padding(
    monkeypatch: pytest.MonkeyPatch,
    model_pad_id: int,
    tokenizer_pad_id: int,
) -> None:
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        model = _FakeModel(101)
        model.generation_config = _FakeGenerationConfig(pad_token_id=model_pad_id)
        api = _fake_hf_api(provider, "a", model)
        api.tokenizer.pad_token_id = tokenizer_pad_id
        await _generate_drained_together(
            provider, [(api, GenerateConfig(), prompt) for prompt in ("1", "2")]
        )

    [(prompts, kwargs)] = model.calls
    assert sorted(prompts) == [1, 2]
    assert kwargs["pad_token_id"] == tokenizer_pad_id


async def test_hf_batches_respect_batch_size(monkeypatch: pytest.MonkeyPatch) -> None:
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        model = _FakeModel(101)
        api = _fake_hf_api(provider, "a", model)
        config = GenerateConfig(max_connections=2)
        await _generate_drained_together(
            provider, [(api, config, prompt) for prompt in ["1", "2", "3"]]
        )

    assert [len(prompts) for prompts, _ in model.calls] == [2, 1]
    assert sorted(prompt for prompts, _ in model.calls for prompt in prompts) == [
        1,
        2,
        3,
    ]


async def test_hf_batches_generate_while_other_settings_keep_arriving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        model = _FakeModel(101)
        api = _fake_hf_api(provider, "a", model)
        # stops batched_generate() from starting the worker thread
        setattr(provider, "batch_thread", Thread())

        class ContinuousArrivals:
            """Never idle: each request after the first has its own settings."""

            def __init__(self, first: Any) -> None:
                self.first = first
                self.reads = 0

            def get(self, timeout: float) -> Any:
                self.reads += 1
                if self.reads == 1:
                    return self.first
                if self.reads > 1000:
                    raise AssertionError("drain did not return")
                return provider._QueueItem(
                    input=self.first.input,
                    future=Future(),
                    key=("other settings", self.reads),
                )

        results: list[Any] = []

        async def run() -> None:
            results.append(await _hf_generate(api, GenerateConfig(), "1"))

        async with anyio.create_task_group() as tg:
            tg.start_soon(run)
            while provider.batch_queue.qsize() < 1:
                await anyio.sleep(0.01)
            arrivals = ContinuousArrivals(provider.batch_queue.get())
            for batch in provider._drain_batches(arrivals, timeout=2):
                provider._generate_batch(batch)

    assert arrivals.reads == api.max_connections()
    assert [result.completion for result in results] == ["a:[101]"]


async def test_hf_batch_error_fails_only_its_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        api_a = _fake_hf_api(provider, "a", _FakeModel(101, error=RuntimeError("a")))
        api_b = _fake_hf_api(provider, "b", _FakeModel(202))
        config = GenerateConfig()
        results = await _generate_drained_together(
            provider, [(api_a, config, "1"), (api_b, config, "2")]
        )

    assert isinstance(results[0], RuntimeError)
    assert results[1].completion == "b:[202]"


async def test_hf_batch_error_after_a_result_fails_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Layer:
        def __getitem__(self, sample_index: int) -> SimpleNamespace:
            if sample_index > 0:
                raise RuntimeError("hidden states")
            return SimpleNamespace(tolist=lambda: [0.0])

    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        model = _FakeModel(101, hidden_states=((Layer(),),))
        api = _fake_hf_api(provider, "a", model)
        config = GenerateConfig()
        results = await _generate_drained_together(
            provider, [(api, config, "1"), (api, config, "2")]
        )

    # the first request in the batch keeps its result, the other gets the error
    errors = [result for result in results if isinstance(result, RuntimeError)]
    outputs = [result for result in results if not isinstance(result, Exception)]
    assert len(errors) == 1
    assert [output.completion for output in outputs] == ["a:[101]"]


async def test_hf_output_records_model_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each output records the chat template and generation config in effect."""
    import hashlib

    template = "{% for message in messages %}{{ message['content'] }}{% endfor %}"
    with _hf_provider_with_fake_deps(monkeypatch) as provider:
        api = _fake_hf_api_with_tokenizer(
            provider,
            "fake-gemma",
            _FakeModel(101),
            _FakeBosTokenizer("gemma"),
            chat_template=template,
        )
        [output] = await _generate_drained_together(
            provider, [(api, GenerateConfig(max_tokens=1), "hi")]
        )

    assert output.metadata["hf_model_config"] == {
        "chat_template": {
            "source": "model_arg",
            "name": None,
            "sha256": hashlib.sha256(template.encode()).hexdigest(),
        },
        "generation_config": {"source": "auto", "values": {}},
        "trust_remote_code": False,
    }


def _patch_hf_loaders(
    monkeypatch: pytest.MonkeyPatch,
    generation_config: Any,
    chat_template: str | dict[str, str] | None = "repo-template",
) -> Any:
    model = SimpleNamespace(generation_config=generation_config)
    tokenizer = SimpleNamespace(chat_template=chat_template, eos_token="</s>")
    monkeypatch.setattr(
        "transformers.AutoModelForCausalLM.from_pretrained",
        lambda *args, **kwargs: model,
    )
    monkeypatch.setattr(
        "transformers.AutoTokenizer.from_pretrained",
        lambda *args, **kwargs: tokenizer,
    )
    return model


def _repo_generation_config() -> Any:
    # unused-ignore is listed because the ignore is environment-dependent:
    # it fires only when transformers is not installed. mypy reports the
    # missing module only on the first transformers import in this file, so
    # the suppression has to stay on this one.
    from transformers import (  # type: ignore[import-not-found,import-untyped,unused-ignore]
        GenerationConfig,
    )

    return GenerationConfig(
        eos_token_id=2,
        bos_token_id=1,
        temperature=0.1,
        repetition_penalty=1.5,
        sequence_bias={(42,): 10.0},
    )


@skip_if_no_transformers
@skip_if_no_accelerate
def test_hf_generation_config_auto_keeps_repo_config(monkeypatch) -> None:
    """By default the repository's generation config is used and recorded."""
    from inspect_ai.model._providers.hf import HuggingFaceAPI

    repo_config = _repo_generation_config()
    model = _patch_hf_loaders(monkeypatch, repo_config)

    api = HuggingFaceAPI(model_name="org/model")

    assert model.generation_config is repo_config
    recorded = api.repo_config.model_dump()
    assert recorded["chat_template"]["source"] == "tokenizer"
    assert recorded["generation_config"]["source"] == "auto"
    assert recorded["generation_config"]["values"]["repetition_penalty"] == 1.5
    assert recorded["generation_config"]["values"]["temperature"] == 0.1


@skip_if_no_transformers
@skip_if_no_accelerate
def test_hf_generation_config_default_drops_repo_settings(monkeypatch) -> None:
    """generation_config=default discards repo sampling settings, keeps token ids."""
    from transformers import GenerationConfig

    from inspect_ai.model._providers.hf import HuggingFaceAPI

    model = _patch_hf_loaders(monkeypatch, _repo_generation_config())

    api = HuggingFaceAPI(model_name="org/model", generation_config="default")

    config = model.generation_config
    defaults = GenerationConfig()
    assert config.eos_token_id == 2
    assert config.bos_token_id == 1
    assert config.repetition_penalty == defaults.repetition_penalty
    assert config.temperature == defaults.temperature
    assert config.sequence_bias is None
    assert api.repo_config.model_dump()["generation_config"] == {
        "source": "default",
        "values": {"bos_token_id": 1, "eos_token_id": 2},
    }


@skip_if_no_transformers
@skip_if_no_accelerate
def test_hf_generation_config_loads_from_path(monkeypatch, tmp_path) -> None:
    """generation_config=<path> loads sampling settings from that path instead."""
    from transformers import GenerationConfig

    from inspect_ai.model._providers.hf import HuggingFaceAPI

    GenerationConfig(eos_token_id=7, do_sample=True, top_p=0.9).save_pretrained(
        tmp_path
    )
    model = _patch_hf_loaders(monkeypatch, _repo_generation_config())

    api = HuggingFaceAPI(model_name="org/model", generation_config=str(tmp_path))

    # special token ids still come from the model repository
    assert model.generation_config.eos_token_id == 2
    assert model.generation_config.top_p == 0.9
    assert model.generation_config.repetition_penalty != 1.5
    assert model.generation_config.sequence_bias is None
    assert api.repo_config.model_dump()["generation_config"]["source"] == str(tmp_path)


@skip_if_no_transformers
@skip_if_no_accelerate
def test_hf_generation_config_rejects_non_str(monkeypatch) -> None:
    from inspect_ai.model._providers.hf import HuggingFaceAPI

    _patch_hf_loaders(monkeypatch, _repo_generation_config())

    with pytest.raises(ValueError, match="generation_config must be"):
        HuggingFaceAPI(model_name="org/model", generation_config={"top_p": 0.9})


@skip_if_no_transformers
@skip_if_no_accelerate
def test_hf_model_config_records_disabled_chat_template(monkeypatch) -> None:
    from inspect_ai.model._providers.hf import HuggingFaceAPI

    _patch_hf_loaders(monkeypatch, _repo_generation_config())

    api = HuggingFaceAPI(model_name="org/model", use_chat_template=False)

    assert api.repo_config.model_dump()["chat_template"] == {
        "source": None,
        "name": None,
        "sha256": None,
    }


@skip_if_no_transformers
@skip_if_no_accelerate
def test_hf_model_config_hashes_named_chat_templates(monkeypatch) -> None:
    """Tokenizers may carry a dict of named templates rather than one string."""
    import hashlib
    import json

    from inspect_ai.model._providers.hf import HuggingFaceAPI

    templates = {"tool_use": "b", "default": "a"}
    _patch_hf_loaders(monkeypatch, _repo_generation_config(), chat_template=templates)

    api = HuggingFaceAPI(model_name="org/model")

    expected = hashlib.sha256(
        json.dumps(templates, sort_keys=True).encode()
    ).hexdigest()
    assert api.repo_config.model_dump()["chat_template"] == {
        "source": "tokenizer",
        "name": None,
        "sha256": expected,
    }


@skip_if_no_transformers
@skip_if_no_accelerate
def test_hf_model_config_round_trips_through_log(monkeypatch) -> None:
    """Recorded generation config values survive ModelOutput serialization."""
    from inspect_ai.model import ModelOutput
    from inspect_ai.model._providers.hf import HuggingFaceAPI

    _patch_hf_loaders(monkeypatch, _repo_generation_config())
    api = HuggingFaceAPI(model_name="org/model")
    output = ModelOutput.from_content(
        model="org/model",
        content="ok",
    )
    output.metadata = {"hf_model_config": api.repo_config.model_dump()}

    restored = ModelOutput.model_validate_json(output.model_dump_json())

    assert restored.metadata == output.metadata
    values = restored.metadata["hf_model_config"]["generation_config"]["values"]
    assert values["sequence_bias"] == {"(42,)": 10.0}


@skip_if_no_transformers
@skip_if_no_accelerate
@pytest.mark.parametrize("tool_use_template", ["tools-v1", "tools-v2"])
def test_hf_model_config_hashes_selected_named_template(
    monkeypatch, tool_use_template: str
) -> None:
    """A template name passed as chat_template is recorded by its contents."""
    import hashlib

    from inspect_ai.model._providers.hf import HuggingFaceAPI

    templates = {"default": "a", "tool_use": tool_use_template}
    _patch_hf_loaders(monkeypatch, _repo_generation_config(), chat_template=templates)

    api = HuggingFaceAPI(model_name="org/model", chat_template="tool_use")

    assert api.repo_config.model_dump()["chat_template"] == {
        "source": "tokenizer",
        "name": "tool_use",
        "sha256": hashlib.sha256(tool_use_template.encode()).hexdigest(),
    }


@skip_if_no_transformers
@skip_if_no_torch
@pytest.mark.parametrize("source", ["default", "path"])
def test_hf_generation_config_override_survives_generate(source, tmp_path) -> None:
    """An adopted config must not be rebuilt from the model's legacy config.json.

    transformers 4.x rebuilds a generation config marked `_from_model_config`
    from the model config on `generate()` when its token ids are unchanged,
    which would restore the repository's legacy generation parameters.
    """
    import json

    torch = pytest.importorskip("torch")
    from transformers import GenerationConfig, GPT2Config, GPT2LMHeadModel

    from inspect_ai.model._providers.hf import resolve_generation_config

    # repetition_penalty here is a legacy generation parameter in config.json
    config = GPT2Config.from_dict(
        {
            "n_layer": 1,
            "n_head": 2,
            "n_embd": 16,
            "vocab_size": 100,
            "bos_token_id": 0,
            "eos_token_id": 1,
            "repetition_penalty": 1.5,
        }
    )
    model: Any = GPT2LMHeadModel(config)
    model.generation_config = GenerationConfig.from_model_config(config)
    trusted = {"_from_model_config": True, "bos_token_id": 0, "eos_token_id": 1}
    (tmp_path / "generation_config.json").write_text(json.dumps(trusted))

    model.generation_config = resolve_generation_config(
        "default" if source == "default" else str(tmp_path),
        model.generation_config,
        token=None,
    )
    model.generate(
        torch.tensor([[2, 3]]), max_new_tokens=2, do_sample=False, pad_token_id=1
    )

    assert model.generation_config.repetition_penalty != 1.5


@skip_if_no_transformers
@skip_if_no_accelerate
def test_hf_generation_config_object_passes_to_from_pretrained(monkeypatch) -> None:
    """A GenerationConfig object is still forwarded to from_pretrained()."""
    from transformers import GenerationConfig

    from inspect_ai.model._providers.hf import HuggingFaceAPI

    supplied = GenerationConfig(repetition_penalty=1.3)
    model_kwargs: dict[str, Any] = {}

    def fake_model_from_pretrained(*args: Any, **kwargs: Any) -> Any:
        model_kwargs.update(kwargs)
        return SimpleNamespace(generation_config=kwargs["generation_config"])

    _patch_hf_loaders(monkeypatch, _repo_generation_config())
    monkeypatch.setattr(
        "transformers.AutoModelForCausalLM.from_pretrained", fake_model_from_pretrained
    )

    api = HuggingFaceAPI(model_name="org/model", generation_config=supplied)

    assert model_kwargs["generation_config"] is supplied
    recorded = api.repo_config.model_dump()["generation_config"]
    assert recorded["source"] == "object"
    assert recorded["values"]["repetition_penalty"] == 1.3


def _custom_generation_config_class() -> Any:
    from transformers import GenerationConfig

    class CustomGenerationConfig(GenerationConfig):
        def __init__(self, **kwargs: Any) -> None:
            self.max_denoising_steps = kwargs.pop("max_denoising_steps", None)
            super().__init__(**kwargs)

    return CustomGenerationConfig


@skip_if_no_transformers
@skip_if_no_torch
def test_hf_generation_config_path_keeps_model_config_class(tmp_path) -> None:
    """A config loaded from a path uses the model's GenerationConfig subclass."""
    from inspect_ai.model._providers.hf import resolve_generation_config

    config_class = _custom_generation_config_class()
    config_class(max_denoising_steps=12, eos_token_id=7).save_pretrained(tmp_path)
    repo_config = config_class(max_denoising_steps=99, eos_token_id=2)

    config: Any = resolve_generation_config(str(tmp_path), repo_config, token=None)

    assert type(config) is config_class
    assert config.max_denoising_steps == 12
    assert config.eos_token_id == 2


@skip_if_no_transformers
@skip_if_no_torch
def test_hf_generation_config_default_rejects_config_subclass() -> None:
    """A subclass with model-specific settings has no meaningful default."""
    from inspect_ai.model._providers.hf import resolve_generation_config

    config_class = _custom_generation_config_class()
    repo_config = config_class(max_denoising_steps=99, eos_token_id=2)

    with pytest.raises(ValueError, match="CustomGenerationConfig"):
        resolve_generation_config("default", repo_config, token=None)


_get_balance_tool = ToolInfo(
    name="get_balance",
    description="Get the account balance",
    parameters=ToolParams(),
)
_get_weather_tool = ToolInfo(
    name="get_weather",
    description="Get the weather",
    parameters=ToolParams(
        properties={"city": ToolParam(type="string")},
        required=["city"],
    ),
)
_get_forecast_tool = ToolInfo(
    name="get_forecast",
    description="Get the forecast for several cities",
    parameters=ToolParams(
        properties={"cities": ToolParam(type="array", items=ToolParam(type="string"))},
        required=["cities"],
    ),
)


def test_hf_tool_call_accepts_empty_arguments_dict() -> None:
    from inspect_ai.model._providers.util.hf_handler import parse_tool_call_content

    tool_call = parse_tool_call_content(
        json.dumps({"name": "get_balance", "arguments": {}}), [_get_balance_tool]
    )

    assert tool_call.parse_error is None
    assert tool_call.function == "get_balance"
    assert tool_call.arguments == {}


def test_hf_tool_call_accepts_empty_arguments_under_parameters_key() -> None:
    from inspect_ai.model._providers.util.hf_handler import parse_tool_call_content

    tool_call = parse_tool_call_content(
        json.dumps({"name": "get_balance", "parameters": {}}), [_get_balance_tool]
    )

    assert tool_call.parse_error is None
    assert tool_call.function == "get_balance"
    assert tool_call.arguments == {}


def test_hf_handler_parses_tool_call_with_no_arguments() -> None:
    from inspect_ai.model._providers.util.hf_handler import HFHandler

    handler = HFHandler("org/qwen-instruct-model", "qwen-instruct")
    message = handler.parse_assistant_response(
        '<tool_call>{"name": "get_balance", "arguments": {}}</tool_call>',
        [_get_balance_tool],
    )

    assert message.tool_calls is not None
    assert len(message.tool_calls) == 1
    assert message.tool_calls[0].parse_error is None
    assert message.tool_calls[0].function == "get_balance"
    assert message.tool_calls[0].arguments == {}


def test_hf_tool_call_keeps_string_arguments_mapping() -> None:
    from inspect_ai.model._providers.util.hf_handler import parse_tool_call_content

    tool_call = parse_tool_call_content(
        json.dumps({"name": "get_weather", "arguments": "Paris"}),
        [_get_weather_tool],
    )

    assert tool_call.parse_error is None
    assert tool_call.function == "get_weather"
    assert tool_call.arguments == {"city": "Paris"}


@pytest.mark.parametrize(
    "payload",
    [
        {"arguments": {}},
        {"name": "", "arguments": {}},
        {"name": "get_balance"},
        {"name": "get_balance", "arguments": None},
    ],
)
def test_hf_tool_call_rejects_missing_name_or_arguments(
    payload: dict[str, Any],
) -> None:
    from inspect_ai.model._providers.util.hf_handler import parse_tool_call_content

    tool_call = parse_tool_call_content(json.dumps(payload), [_get_balance_tool])

    assert tool_call.parse_error is not None
    assert "Required 'name' and 'arguments' not provided" in tool_call.parse_error
    assert tool_call.function == "unknown"
    assert tool_call.arguments == {}


@pytest.mark.parametrize("content", ["[]", "not json"])
def test_hf_tool_call_rejects_non_dictionary_content(content: str) -> None:
    from inspect_ai.model._providers.util.hf_handler import parse_tool_call_content

    tool_call = parse_tool_call_content(content, [_get_balance_tool])

    assert tool_call.parse_error is not None
    assert tool_call.function == "unknown"


def test_hf_tool_call_maps_empty_string_arguments_to_first_parameter() -> None:
    from inspect_ai.model._providers.util.hf_handler import parse_tool_call_content

    tool_call = parse_tool_call_content(
        json.dumps({"name": "get_weather", "arguments": ""}),
        [_get_weather_tool],
    )

    assert tool_call.parse_error is None
    assert tool_call.function == "get_weather"
    assert tool_call.arguments == {"city": ""}


def test_hf_tool_call_maps_empty_list_arguments_to_first_parameter() -> None:
    from inspect_ai.model._providers.util.hf_handler import parse_tool_call_content

    tool_call = parse_tool_call_content(
        json.dumps({"name": "get_forecast", "arguments": []}),
        [_get_forecast_tool],
    )

    assert tool_call.parse_error is None
    assert tool_call.function == "get_forecast"
    assert tool_call.arguments == {"cities": []}


@pytest.mark.parametrize("arguments", ["", [], False, 0])
def test_hf_tool_call_rejects_falsy_bare_arguments_for_tool_without_parameters(
    arguments: object,
) -> None:
    from inspect_ai.model._providers.util.hf_handler import parse_tool_call_content

    tool_call = parse_tool_call_content(
        json.dumps({"name": "get_balance", "arguments": arguments}),
        [_get_balance_tool],
    )

    assert tool_call.parse_error is not None
    assert "has no parameters" in tool_call.parse_error
    assert tool_call.function == "unknown"
    assert tool_call.arguments == {}


async def _hf_echo(text: str) -> str:
    """Echo the given text.

    Args:
        text: The text to echo.
    """
    return f"echo:{text}"


async def _hf_count(n: int) -> str:
    """Return the given number as a string.

    Args:
        n: The number to return.
    """
    return str(n)


async def _hf_join_cities(cities: list[str]) -> str:
    """Join city names.

    Args:
        cities: City names to join.
    """
    return "cities:" + ",".join(cities)


def _hf_assistant_message(tool_def: ToolDef, arguments: object) -> ChatMessageAssistant:
    from inspect_ai.model._providers.util.hf_handler import HFHandler

    handler = HFHandler("org/qwen-instruct-model", "qwen-instruct")
    return handler.parse_assistant_response(
        f"<tool_call>{json.dumps({'name': tool_def.name, 'arguments': arguments})}</tool_call>",
        [
            ToolInfo(
                name=tool_def.name,
                description=tool_def.description,
                parameters=tool_def.parameters,
            )
        ],
    )


def _hf_tool_call_message(tool_def: ToolDef, arguments: object) -> ChatMessageAssistant:
    message = _hf_assistant_message(tool_def, arguments)

    assert message.tool_calls is not None
    assert len(message.tool_calls) == 1
    assert message.tool_calls[0].parse_error is None
    return message


@pytest.mark.anyio
@pytest.mark.parametrize(
    "arguments, tool_func, expected_content",
    [
        ("", _hf_echo, "echo:"),
        ([], _hf_join_cities, "cities:"),
    ],
)
async def test_hf_empty_string_or_list_arguments_execute_as_first_parameter(
    arguments: object, tool_func: Callable[..., Any], expected_content: str
) -> None:
    from inspect_ai.model._call_tools import execute_tools

    tool_def = ToolDef(tool_func)
    message = _hf_tool_call_message(tool_def, arguments)

    messages, _ = await execute_tools([message], [tool_def])

    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].error is None
    assert messages[-1].content == expected_content


@pytest.mark.anyio
@pytest.mark.parametrize("arguments", ["", [], False, 0])
async def test_hf_falsy_bare_arguments_do_not_invoke_tool_without_parameters(
    arguments: object,
) -> None:
    from inspect_ai.model._call_tools import execute_tools

    calls: list[str] = []

    async def hf_balance_spy() -> str:
        """Return the account balance."""
        calls.append("called")
        return "balance:100"

    tool_def = ToolDef(hf_balance_spy)
    message = _hf_assistant_message(tool_def, arguments)

    assert message.tool_calls is not None
    assert len(message.tool_calls) == 1
    assert message.tool_calls[0].parse_error is not None

    messages, _ = await execute_tools([message], [tool_def])

    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].error is not None
    assert messages[-1].error.type == "parsing"
    assert calls == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "arguments, tool_func, expected_error",
    [
        ("", _hf_count, "'' is not of type 'integer'"),
        ([], _hf_echo, "[] is not of type 'string'"),
    ],
)
async def test_hf_empty_string_or_list_arguments_fail_tool_validation(
    arguments: object, tool_func: Callable[..., Any], expected_error: str
) -> None:
    from inspect_ai.model._call_tools import execute_tools

    tool_def = ToolDef(tool_func)
    message = _hf_tool_call_message(tool_def, arguments)

    messages, _ = await execute_tools([message], [tool_def])

    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].error is not None
    assert messages[-1].error.type == "parsing"
    assert expected_error in messages[-1].error.message
