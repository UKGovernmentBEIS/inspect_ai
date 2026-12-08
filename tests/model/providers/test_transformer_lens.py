import sys
import threading
from collections.abc import Callable, Iterator
from importlib.metadata import version
from types import ModuleType
from typing import Any

import anyio
import pytest
from test_helpers.utils import skip_if_no_transformer_lens

from inspect_ai._util.error import PrerequisiteError
from inspect_ai.model import (
    ChatMessageUser,
    GenerateConfig,
    Model,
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


class LoopProbeTransformerBridge(FakeTransformerBridge):
    """Blocks in generate() until a coroutine on the event loop releases it."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.active = 0
        self.max_active = 0
        self._count_lock = threading.Lock()

    def generate(self, input: str, **kwargs: object) -> str:
        with self._count_lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            self.started.set()
            # if generate() runs on the event loop, nothing can set the event
            if not self.release.wait(timeout=5):
                raise TimeoutError("event loop was blocked during generate()")
            return f"{input}world"
        finally:
            with self._count_lock:
                self.active -= 1


async def wait_started(tl_model: LoopProbeTransformerBridge) -> None:
    while not tl_model.started.is_set():
        await anyio.sleep(0.01)


def probe_model(tl_model: LoopProbeTransformerBridge) -> Model:
    return get_model(
        "transformer_lens/test-model",
        memoize=False,
        config=GenerateConfig(max_connections=4),
        tl_model=tl_model,
        tl_generate_args={},
    )


@pytest.mark.anyio
async def test_transformer_lens_generate_does_not_block_event_loop(
    fake_transformer_lens: Callable[..., None],
) -> None:
    fake_transformer_lens("4.0.0")
    tl_model = LoopProbeTransformerBridge()
    model = probe_model(tl_model)

    async def release_when_started() -> None:
        await wait_started(tl_model)
        tl_model.release.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(release_when_started)
        response = await model.generate(input=[ChatMessageUser(content="Hello")])

    assert response.completion == "world"


@pytest.mark.anyio
async def test_transformer_lens_generate_calls_do_not_overlap(
    fake_transformer_lens: Callable[..., None],
) -> None:
    fake_transformer_lens("4.0.0")
    tl_model = LoopProbeTransformerBridge()
    model = probe_model(tl_model)

    async def release_after_siblings_dispatched() -> None:
        await wait_started(tl_model)
        # give the other generate() calls time to reach the model if unguarded
        await anyio.sleep(0.1)
        tl_model.release.set()

    completions: list[str] = []

    async def run_generate(content: str) -> None:
        output = await model.generate(input=[ChatMessageUser(content=content)])
        completions.append(output.completion)

    async with anyio.create_task_group() as tg:
        tg.start_soon(release_after_siblings_dispatched)
        for i in range(3):
            tg.start_soon(run_generate, f"Hello {i}")

    assert completions == ["world"] * 3
    assert tl_model.max_active == 1


@pytest.mark.anyio
async def test_transformer_lens_generate_cancelled_mid_generation(
    fake_transformer_lens: Callable[..., None],
) -> None:
    fake_transformer_lens("4.0.0")
    tl_model = LoopProbeTransformerBridge()
    model = probe_model(tl_model)

    async def run_generate() -> None:
        await model.generate(input=[ChatMessageUser(content="Hello")])

    async with anyio.create_task_group() as tg:
        tg.start_soon(run_generate)
        await wait_started(tl_model)
        tg.cancel_scope.cancel()
        tl_model.release.set()

    # the cancelled call waited for its worker thread and released the lock
    assert tl_model.active == 0
    response = await model.generate(input=[ChatMessageUser(content="Hello")])
    assert response.completion == "world"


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
