import threading
import weakref
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, ExitStack, contextmanager
from functools import partial
from typing import Any

import anyio
import torch  # type: ignore[import-not-found]  # torch is not installed in CI (not in uv.lock)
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
        messages = message_content_to_list(input)
        response = await self._generate_in_thread(messages)

        choice = ChatCompletionChoice(
            message=ChatMessageAssistant(
                content=response,
                model=self.model_name,
                source="generate",
            ),
        )

        return ModelOutput(model=self.model_name, choices=[choice])

    async def _generate_in_thread(self, messages: list[dict[str, str]]) -> Any:
        torch_state = _capture_torch_state()

        await _acquire_bridge_lock(self._generate_lock)
        # whoever takes the handoff lock first releases the bridge lock: the
        # worker thread once generate() returns, or this task if the thread
        # never started
        handoff = threading.Lock()
        try:
            return await anyio.to_thread.run_sync(
                partial(
                    self._generate_sync,
                    messages,
                    torch_state,
                    handoff,
                )
            )
        except BaseException:
            if handoff.acquire(blocking=False):
                self._generate_lock.release()
            raise

    def _generate_sync(
        self,
        messages: list[dict[str, str]],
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
                return self._generate_response(messages)
        finally:
            self._generate_lock.release()

    def _generate_response(self, messages: list[dict[str, str]]) -> str:
        """Generate a completion; call only while holding the bridge lock.

        All bridge and tokenizer use, including chat template rendering and
        decoding, happens here so that it runs under the lock.
        """
        tokenizer = getattr(self.model, "tokenizer", None)
        if tokenizer is not None and getattr(tokenizer, "chat_template", None):
            # Direct tokenization preserves the tokenizer's control-token handling.
            input_tokens = tokenizer.apply_chat_template(
                messages,
                add_generation_prompt=True,
                tokenize=True,
                return_tensors="pt",
                return_dict=False,
            )
            # Templates handle special tokens unless the caller requests a BOS.
            generation_args = {
                "prepend_bos": False,
                **self.tl_generate_args,
                "return_type": "tokens",
            }
            # The template produces a single unpadded prompt. With tensor input,
            # padding_side can make generate treat a genuine BOS token as padding.
            generation_args.pop("padding_side", None)
            model_config = getattr(
                getattr(self.model, "original_model", None), "config", None
            )
            is_encoder_decoder = getattr(model_config, "is_encoder_decoder", False)
            prepend_bos = generation_args["prepend_bos"]
            if not is_encoder_decoder and (
                prepend_bos
                or (prepend_bos is None and self.model.cfg.default_prepend_bos)
            ):
                bos_token_id = tokenizer.bos_token_id
                if bos_token_id is not None and (
                    input_tokens.shape[-1] == 0
                    or input_tokens[0, 0].item() != bos_token_id
                ):
                    tokens_with_bos = input_tokens.new_full(
                        (1, input_tokens.shape[-1] + 1), bos_token_id
                    )
                    tokens_with_bos[:, 1:] = input_tokens
                    input_tokens = tokens_with_bos

            output_tokens = self.model.generate(input=input_tokens, **generation_args)
            # The native HF generation path can return a structured result.
            if isinstance(output_tokens, Mapping) and "sequences" in output_tokens:
                output_tokens = output_tokens["sequences"]
            # Only decoder-only models include the prompt in the output tokens.
            completion_start = 0 if is_encoder_decoder else input_tokens.shape[-1]
            response: str = tokenizer.decode(
                output_tokens[0, completion_start:],
                skip_special_tokens=True,
            )
            return response
        else:
            input_str = "".join(
                f"{message['role']}: {message['content']}\n" for message in messages
            )
            input_and_response = self.model.generate(
                input=input_str, **self.tl_generate_args
            )
            assert isinstance(input_and_response, str), (
                "List[str] and Tensor are not supported yet"
            )
            return input_and_response[len(input_str) :]


# TransformerBridge makes no thread-safety guarantees, so generate() calls on
# one bridge run one at a time, across every provider instance that shares it.
# The locks are kept outside the bridge so the bridge stays copyable and
# picklable, and an entry goes away when its bridge is garbage collected. The
# registry needs no lock of its own: it is only touched from the provider's
# __init__, and setdefault() is one dict operation.
_bridge_locks: "weakref.WeakKeyDictionary[Any, threading.Lock]" = (
    weakref.WeakKeyDictionary()
)


def _bridge_lock(bridge: Any) -> threading.Lock:
    return _bridge_locks.setdefault(bridge, threading.Lock())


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


def message_content_to_list(messages: list[ChatMessage]) -> list[dict[str, str]]:
    """Convert chat messages to text-only role and content dictionaries."""
    result = []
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
        result.append({"role": message.role, "content": message.text})

    return result
