import asyncio
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, nullcontext
from importlib.metadata import version
from importlib.util import find_spec
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, Mock

import anyio
import pytest
from pytest_mock import MockerFixture
from test_helpers.utils import (
    skip_if_no_torch,
    skip_if_no_transformer_lens,
    skip_if_trio,
)

from inspect_ai._util.content import ContentText
from inspect_ai._util.error import PrerequisiteError
from inspect_ai.model import (
    ChatMessage,
    ChatMessageSystem,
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


class FakeTorch(ModuleType):
    """Stands in for torch when it is not installed, reporting PyTorch's default modes."""

    amp = SimpleNamespace(is_autocast_available=lambda device_type: False)

    @staticmethod
    def is_inference_mode_enabled() -> bool:
        return False

    @staticmethod
    def is_grad_enabled() -> bool:
        return True

    @staticmethod
    def is_autocast_cache_enabled() -> bool:
        return True

    @staticmethod
    def inference_mode(mode: bool) -> AbstractContextManager[None]:
        return nullcontext()

    @staticmethod
    def set_grad_enabled(mode: bool) -> AbstractContextManager[None]:
        return nullcontext()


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
        # real transformer_lens depends on torch, which the provider imports
        if find_spec("torch") is None:
            monkeypatch.setitem(sys.modules, "torch", FakeTorch("torch"))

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
        self.inputs: list[str] = []
        self._count_lock = threading.Lock()

    def generate(self, input: str, **kwargs: object) -> str:
        with self._count_lock:
            self.inputs.append(input)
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


class BridgeWaiters:
    """Counts the calls that are waiting for a bridge another call holds.

    Create it after the provider module is imported, e.g. after probe_model().
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.count = 0
        module = sys.modules[PROVIDER_MODULE]
        acquire = getattr(module, "_acquire_bridge_lock", None)
        if acquire is None:
            # with no bridge lock helper there is nothing to count, so
            # wait_dispatched() waits for every call to reach the bridge: a
            # provider that queues calls some other way times out there
            return

        async def counting_acquire(lock: threading.Lock) -> None:
            if lock.acquire(blocking=False):
                return
            self.count += 1
            try:
                await acquire(lock)
            finally:
                self.count -= 1

        monkeypatch.setattr(module, "_acquire_bridge_lock", counting_acquire)


async def wait_dispatched(
    tl_model: LoopProbeTransformerBridge, waiters: BridgeWaiters, calls: int
) -> None:
    """Wait until each of `calls` calls is inside generate() or waiting for the bridge."""
    while len(tl_model.inputs) + waiters.count < calls:
        await anyio.sleep(0.01)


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
    fake_transformer_lens: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_transformer_lens("4.0.0")
    tl_model = LoopProbeTransformerBridge()
    model = probe_model(tl_model)
    waiters = BridgeWaiters(monkeypatch)

    async def release_when_dispatched() -> None:
        try:
            await wait_dispatched(tl_model, waiters, 3)
        finally:
            tl_model.release.set()

    completions: list[str] = []

    async def run_generate(content: str) -> None:
        output = await model.generate(input=[ChatMessageUser(content=content)])
        completions.append(output.completion)

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            tg.start_soon(release_when_dispatched)
            for i in range(3):
                tg.start_soon(run_generate, f"Hello {i}")

    assert completions == ["world"] * 3
    assert tl_model.max_active == 1


@pytest.mark.anyio
async def test_transformer_lens_generate_calls_on_shared_bridge_do_not_overlap(
    fake_transformer_lens: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_transformer_lens("4.0.0")
    tl_model = LoopProbeTransformerBridge()
    # e.g. the evaluated model and a grader built on the same bridge
    models = [probe_model(tl_model), probe_model(tl_model)]
    waiters = BridgeWaiters(monkeypatch)

    async def release_when_dispatched() -> None:
        try:
            await wait_dispatched(tl_model, waiters, 2)
        finally:
            tl_model.release.set()

    completions: list[str] = []

    async def run_generate(model: Model) -> None:
        output = await model.generate(input=[ChatMessageUser(content="Hello")])
        completions.append(output.completion)

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            tg.start_soon(release_when_dispatched)
            for model in models:
                tg.start_soon(run_generate, model)

    assert completions == ["world"] * 2
    assert tl_model.max_active == 1


@pytest.mark.anyio
async def test_transformer_lens_generate_cancelled_mid_generation(
    fake_transformer_lens: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_transformer_lens("4.0.0")
    tl_model = LoopProbeTransformerBridge()
    model = probe_model(tl_model)
    waiters = BridgeWaiters(monkeypatch)
    first_scope = anyio.CancelScope()

    async def run_first() -> None:
        with first_scope:
            await model.generate(input=[ChatMessageUser(content="first")])

    completions: list[str] = []

    async def run_second() -> None:
        output = await model.generate(input=[ChatMessageUser(content="second")])
        completions.append(output.completion)

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            tg.start_soon(run_first)
            try:
                await wait_started(tl_model)
                first_scope.cancel()
                tg.start_soon(run_second)
                await wait_dispatched(tl_model, waiters, 2)
            finally:
                tl_model.release.set()

    assert completions == ["world"]
    assert tl_model.max_active == 1


@skip_if_trio
@pytest.mark.anyio
async def test_transformer_lens_generate_task_cancelled_mid_generation(
    fake_transformer_lens: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bridge stays locked until the worker thread of a Task.cancel()-ed call finishes.

    The cancelled task may return before its worker thread finishes (AnyIO
    before 4.17) or wait for it.
    """
    fake_transformer_lens("4.0.0")
    tl_model = LoopProbeTransformerBridge()
    model = probe_model(tl_model)
    waiters = BridgeWaiters(monkeypatch)

    with anyio.fail_after(10):
        try:
            first = asyncio.create_task(
                model.generate(input=[ChatMessageUser(content="first")])
            )
            await wait_started(tl_model)
            first.cancel()

            second = asyncio.create_task(
                model.generate(input=[ChatMessageUser(content="second")])
            )
            await wait_dispatched(tl_model, waiters, 2)
            # the first call's worker thread is still inside generate()
            assert tl_model.active == 1
        finally:
            tl_model.release.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        response = await second

    assert response.completion == "world"
    assert tl_model.max_active == 1


@pytest.mark.anyio
async def test_transformer_lens_generate_queued_call_times_out_without_generating(
    fake_transformer_lens: Callable[..., None],
) -> None:
    """A call waiting for the bridge stops at its deadline and never runs generate()."""
    fake_transformer_lens("4.0.0")
    tl_model = LoopProbeTransformerBridge()
    model = probe_model(tl_model)

    async def run_first() -> None:
        await model.generate(input=[ChatMessageUser(content="first")])

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            tg.start_soon(run_first)
            try:
                await wait_started(tl_model)

                with anyio.move_on_after(0.2) as scope:
                    await model.generate(input=[ChatMessageUser(content="second")])
                # the first generation is still holding the bridge
                assert scope.cancelled_caught
                assert tl_model.active == 1
            finally:
                tl_model.release.set()

    assert tl_model.inputs == ["user: first\n"]


@skip_if_trio
@pytest.mark.anyio
async def test_transformer_lens_generate_queued_call_task_cancelled_without_generating(
    fake_transformer_lens: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Task.cancel() on a call waiting for the bridge stops it before generate()."""
    fake_transformer_lens("4.0.0")
    tl_model = LoopProbeTransformerBridge()
    model = probe_model(tl_model)
    waiters = BridgeWaiters(monkeypatch)

    with anyio.fail_after(10):
        try:
            first = asyncio.create_task(
                model.generate(input=[ChatMessageUser(content="first")])
            )
            await wait_started(tl_model)

            queued = asyncio.create_task(
                model.generate(input=[ChatMessageUser(content="queued")])
            )
            await wait_dispatched(tl_model, waiters, 2)
            queued.cancel()
            with pytest.raises(asyncio.CancelledError):
                await queued
        finally:
            tl_model.release.set()
        await first
        # the bridge lock was not leaked by the cancelled call
        response = await model.generate(input=[ChatMessageUser(content="third")])

    assert response.completion == "world"
    assert tl_model.inputs == ["user: first\n", "user: third\n"]


@pytest.mark.anyio
async def test_transformer_lens_generate_queued_calls_hold_no_worker_threads(
    fake_transformer_lens: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Calls waiting for the bridge do not take threads from the shared pool."""
    fake_transformer_lens("4.0.0")
    tl_model = LoopProbeTransformerBridge()
    model = get_model(
        "transformer_lens/test-model",
        memoize=False,
        config=GenerateConfig(max_connections=8),
        tl_model=tl_model,
        tl_generate_args={},
    )
    waiters = BridgeWaiters(monkeypatch)
    limiter = anyio.to_thread.current_default_thread_limiter()

    async def run_generate(content: str) -> None:
        await model.generate(input=[ChatMessageUser(content=content)])

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            for i in range(5):
                tg.start_soon(run_generate, f"Hello {i}")
            try:
                await wait_dispatched(tl_model, waiters, 5)
                borrowed = limiter.borrowed_tokens
            finally:
                tl_model.release.set()

    # only the running generation holds a worker thread
    assert borrowed == 1
    assert len(tl_model.inputs) == 5


@pytest.mark.anyio
async def test_transformer_lens_generate_cancelled_before_thread_starts(
    fake_transformer_lens: Callable[..., None],
) -> None:
    """A call cancelled while waiting for a worker thread releases the bridge."""
    fake_transformer_lens("4.0.0")
    tl_model = LoopProbeTransformerBridge()
    model = probe_model(tl_model)
    limiter = anyio.to_thread.current_default_thread_limiter()
    total_tokens = limiter.total_tokens
    occupant_release = threading.Event()

    async def occupy_thread_pool() -> None:
        await anyio.to_thread.run_sync(occupant_release.wait)

    try:
        limiter.total_tokens = 1
        with anyio.fail_after(10):
            async with anyio.create_task_group() as tg:
                tg.start_soon(occupy_thread_pool)
                # the task group waits for the occupant thread on exit, so
                # free it here, or a failure below would hang instead
                try:
                    while limiter.borrowed_tokens < 1:
                        await anyio.sleep(0.01)

                    # the call takes the bridge, then waits for a free thread
                    with anyio.move_on_after(0.2) as scope:
                        await model.generate(
                            input=[ChatMessageUser(content="cancelled")]
                        )
                    assert scope.cancelled_caught
                finally:
                    occupant_release.set()

            limiter.total_tokens = total_tokens
            tl_model.release.set()
            response = await model.generate(input=[ChatMessageUser(content="next")])
    finally:
        occupant_release.set()
        limiter.total_tokens = total_tokens

    assert response.completion == "world"
    assert tl_model.inputs == ["user: next\n"]


class TorchStateTransformerBridge(FakeTransformerBridge):
    """Records the PyTorch modes in effect inside generate()."""

    def __init__(self) -> None:
        self.state: dict[str, object] | None = None

    def generate(self, input: str, **kwargs: object) -> str:
        self.state = torch_state()
        return f"{input}world"


def torch_state() -> dict[str, object]:
    torch = pytest.importorskip("torch")

    return {
        "grad_enabled": torch.is_grad_enabled(),
        "inference_mode": torch.is_inference_mode_enabled(),
        "autocast_cpu": torch.is_autocast_enabled("cpu"),
        "autocast_cpu_dtype": torch.get_autocast_dtype("cpu"),
    }


def torch_mode(name: str) -> AbstractContextManager[Any]:
    torch = pytest.importorskip("torch")

    match name:
        case "defaults":
            return nullcontext()
        case "no_grad":
            return torch.no_grad()
        case "inference_mode":
            return torch.inference_mode()
        case "autocast":
            return torch.autocast("cpu", dtype=torch.bfloat16)
        case _:
            raise ValueError(name)


@skip_if_no_torch
@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["defaults", "no_grad", "inference_mode", "autocast"])
async def test_transformer_lens_generate_keeps_caller_torch_modes(
    fake_transformer_lens: Callable[..., None], mode: str
) -> None:
    fake_transformer_lens("4.0.0")
    tl_model = TorchStateTransformerBridge()
    model = get_model(
        "transformer_lens/test-model",
        memoize=False,
        tl_model=tl_model,
        tl_generate_args={},
    )

    with torch_mode(mode):
        expected = torch_state()
        await model.generate(input=[ChatMessageUser(content="Hello")])

    assert tl_model.state == expected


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


@pytest.mark.anyio
async def test_transformer_lens_chat_template_uses_tokenizer_under_bridge_lock(
    fake_transformer_lens: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tokenizer belongs to the bridge, so template use must hold its lock."""
    fake_transformer_lens("4.0.0")
    bridge = FakeTransformerBridge()
    model = get_model(
        "transformer_lens/test-model",
        memoize=False,
        tl_model=bridge,
        tl_generate_args={},
    )
    lock = sys.modules[PROVIDER_MODULE]._bridge_lock(bridge)
    lock_held: dict[str, bool] = {}

    def record(name: str, result: Any) -> Callable[..., Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            lock_held[name] = lock.locked()
            return result

        return call

    input_tokens = MagicMock(shape=(1, 8))
    tokenizer = Mock(
        chat_template="model chat template",
        apply_chat_template=Mock(
            side_effect=record("apply_chat_template", input_tokens)
        ),
        decode=Mock(side_effect=record("decode", "Hi")),
    )
    monkeypatch.setattr(bridge, "tokenizer", tokenizer, raising=False)
    monkeypatch.setattr(
        bridge, "generate", Mock(side_effect=record("generate", MagicMock()))
    )

    response = await model.generate(input=[ChatMessageUser(content="Hello")])

    assert response.completion == "Hi"
    assert lock_held == {"apply_chat_template": True, "generate": True, "decode": True}
    assert not lock.locked()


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
async def test_transformer_lens_generate_keeps_caller_torch_modes_real_model() -> None:
    torch = pytest.importorskip("torch")
    TransformerBridge = pytest.importorskip("transformer_lens").TransformerBridge

    tl_model = TransformerBridge.boot_transformers("gpt2", device="cpu")
    tl_generate_args = {"max_new_tokens": 5, "do_sample": False, "verbose": False}
    model = get_model(
        "transformer_lens/test-model",
        memoize=False,
        tl_model=tl_model,
        tl_generate_args=tl_generate_args,
    )

    # record the modes each forward pass of the model runs under
    states: list[dict[str, object]] = []
    embedding = next(
        module
        for module in tl_model.modules()
        if isinstance(module, torch.nn.Embedding)
    )
    embedding.register_forward_pre_hook(
        lambda module, args: states.append(torch_state())
    )

    with torch.inference_mode(), torch.autocast("cpu", dtype=torch.bfloat16):
        expected_state = torch_state()
        output = await model.generate(input=[ChatMessageUser(content="Hello")])
        input_str = "user: Hello\n"
        expected = tl_model.generate(input=input_str, **tl_generate_args)

    assert states
    assert all(state == expected_state for state in states)
    assert output.completion == expected[len(input_str) :]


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
