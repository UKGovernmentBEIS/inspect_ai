import threading
import weakref
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from functools import partial
from typing import Any

import anyio
import torch  # type: ignore  # torch is an optional dependency with no stubs in CI
from transformer_lens import TransformerBridge  # type: ignore

from inspect_ai._util.content import (
    ContentAudio,
    ContentDocument,
    ContentImage,
    ContentVideo,
)
from inspect_ai.model import (
    ChatCompletionChoice,
    ChatMessage,
    ChatMessageAssistant,
    GenerateConfig,
    ModelAPI,
    ModelOutput,
)
from inspect_ai.model._reasoning import emulate_reasoning_history
from inspect_ai.tool import (
    ToolChoice,
    ToolInfo,
)


class TransformerLensAPI(ModelAPI):
    def __init__(
        self,
        model_name: str,
        config: GenerateConfig = GenerateConfig(),
        **model_args: Any,
    ):
        super().__init__(
            model_name=model_name,
            config=config,
        )

        # Get the model from external code that initialized it
        # Using 'tl_model' to avoid conflict with get_model's 'model' parameter
        assert "tl_model" in model_args, "tl_model is required in model_args"
        assert isinstance(model_args["tl_model"], TransformerBridge), (
            "tl_model must be a transformer_lens.TransformerBridge"
        )

        self.model = model_args["tl_model"]

        assert "tl_generate_args" in model_args, (
            "tl_generate_args is required in model_args"
        )
        self.tl_generate_args = model_args["tl_generate_args"]

        self._generate_lock = _bridge_lock(self.model)

    async def generate(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput:
        # convert input to a list of strings
        input_str = message_content_to_string(input)

        torch_state = _capture_torch_state()

        await _acquire_bridge_lock(self._generate_lock)
        # whoever takes the handoff lock first releases the bridge lock: the
        # worker thread once generate() returns, or this task if the thread
        # never started
        handoff = threading.Lock()
        try:
            input_and_response = await anyio.to_thread.run_sync(
                partial(self._generate_sync, input_str, torch_state, handoff)
            )
        except BaseException:
            if handoff.acquire(blocking=False):
                self._generate_lock.release()
            raise
        assert isinstance(input_and_response, str), (
            "List[str] and Tensor are not supported yet"
        )

        # crop off the input
        response = input_and_response[len(input_str) :]

        choice = ChatCompletionChoice(
            message=ChatMessageAssistant(
                content=response,
                model=self.model_name,
                source="generate",
            ),
        )

        return ModelOutput(model=self.model_name, choices=[choice])

    def _generate_sync(
        self,
        input_str: str,
        torch_state: Callable[[], AbstractContextManager[None]],
        handoff: threading.Lock,
    ) -> Any:
        if not handoff.acquire(blocking=False):
            # the caller was cancelled before this thread started and has
            # already released the bridge, so skip a generation nobody awaits
            return None
        # the worker thread releases the bridge lock, so it stays held until
        # the bridge returns, even if the awaiting task was cancelled first
        try:
            with torch_state():
                return self.model.generate(input=input_str, **self.tl_generate_args)
        finally:
            self._generate_lock.release()


# TransformerBridge makes no thread-safety guarantees, so generate() calls on
# one bridge run one at a time, across every provider instance that shares it.
# The locks are kept outside the bridge so the bridge stays copyable and
# picklable, and an entry goes away when its bridge is garbage collected.
_bridge_locks: "weakref.WeakKeyDictionary[Any, threading.Lock]" = (
    weakref.WeakKeyDictionary()
)
_bridge_locks_guard = threading.Lock()


def _bridge_lock(bridge: Any) -> threading.Lock:
    with _bridge_locks_guard:
        lock = _bridge_locks.get(bridge)
        if lock is None:
            lock = threading.Lock()
            _bridge_locks[bridge] = lock
        return lock


_BRIDGE_LOCK_POLL_INTERVAL = 0.01


async def _acquire_bridge_lock(lock: threading.Lock) -> None:
    """Wait for the bridge lock on the event loop.

    Polling keeps the wait cancellable by timeouts and Task.cancel(), and a
    waiting call holds no worker thread. A blocking acquire in a worker
    thread would be neither.
    """
    while not lock.acquire(blocking=False):
        await anyio.sleep(_BRIDGE_LOCK_POLL_INTERVAL)


_AUTOCAST_DEVICE_TYPES = (
    "cpu",
    "cuda",
    "mps",
    "xpu",
    "hpu",
    "xla",
    "mtia",
    "maia",
    "privateuseone",
)


def _capture_torch_state() -> Callable[[], AbstractContextManager[None]]:
    """Capture the calling thread's grad, inference and autocast modes.

    PyTorch keeps these modes per thread, so a worker thread starts with the
    defaults. The returned factory gives a context manager that applies the
    captured modes in whichever thread enters it. Other per-thread PyTorch
    state, such as dispatch and function mode stacks, is not carried over.
    """
    inference_mode = torch.is_inference_mode_enabled()
    grad_enabled = torch.is_grad_enabled()
    autocast_cache = torch.is_autocast_cache_enabled()
    autocast = [
        (device_type, torch.get_autocast_dtype(device_type))
        for device_type in _AUTOCAST_DEVICE_TYPES
        if torch.amp.is_autocast_available(device_type)
        and torch.is_autocast_enabled(device_type)
    ]

    @contextmanager
    def apply() -> Iterator[None]:
        with ExitStack() as stack:
            stack.enter_context(torch.inference_mode(inference_mode))
            stack.enter_context(torch.set_grad_enabled(grad_enabled))
            for device_type, dtype in autocast:
                stack.enter_context(
                    torch.autocast(
                        device_type, dtype=dtype, cache_enabled=autocast_cache
                    )
                )
            yield

    return apply


def message_content_to_string(messages: list[ChatMessage]) -> str:
    """Convert list of content in `ChatMessageAssistant`, `ChatMessageUser` or `ChatMessageSystem` to a string.

    Modified from the HuggingFace provider.
    """
    out = ""
    for message in emulate_reasoning_history(messages):
        if isinstance(message.content, list):
            is_multimodal = any(
                isinstance(
                    item, ContentAudio | ContentImage | ContentVideo | ContentDocument
                )
                for item in message.content
            )
            if is_multimodal:
                raise NotImplementedError(
                    "TransformerLens provider does not support multimodal content, please provide text inputs only."
                )
            message.content = message.text
        out += f"{message.role}: {message.content}\n"

    return out
