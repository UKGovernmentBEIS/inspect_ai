from __future__ import annotations

import concurrent
import concurrent.futures
import copy
import functools
import gc
import hashlib
import json
import os
import time
from concurrent.futures import Future
from dataclasses import dataclass
from logging import getLogger
from queue import Empty, Queue
from threading import Thread
from types import MethodType
from typing import Any, Hashable, Literal, NamedTuple, Protocol, cast

import anyio
import numpy as np
import torch  # type: ignore
import transformers  # type: ignore
from pydantic import BaseModel
from torch import Tensor  # type: ignore
from transformers import (  # type: ignore
    AutoModelForCausalLM,
    AutoTokenizer,
    GenerationConfig,
    PreTrainedTokenizerBase,
    set_seed,
)
from typing_extensions import override

from inspect_ai._util.constants import DEFAULT_MAX_TOKENS
from inspect_ai._util.content import (
    ContentAudio,
    ContentDocument,
    ContentImage,
    ContentText,
    ContentVideo,
)
from inspect_ai._util.trace import trace_action
from inspect_ai._util.version import verify_required_version
from inspect_ai.model._reasoning import emulate_reasoning_history
from inspect_ai.tool import ToolChoice, ToolInfo
from inspect_ai.tool._tool_info import tool_function_dump
from inspect_ai.util._json import JSON_SCHEMA_EXTENDED_FIELDS

from .._chat_message import ChatMessage, ChatMessageAssistant
from .._generate_config import GenerateConfig
from .._model import ModelAPI
from .._model_info import MODEL_INFO_LOOKUP_API_KEY
from .._model_output import (
    ChatCompletionChoice,
    Logprob,
    Logprobs,
    ModelOutput,
    ModelUsage,
    StopReason,
    TopLogprob,
)
from .util import ChatAPIHandler, HFHandler
from .util.hidden_states import hidden_states_to_jsonable

logger = getLogger(__name__)


HF_TOKEN = "HF_TOKEN"


def hub_token(api_key: str | None) -> str | None:
    """Token to pass to the Hub, or `None` to let `huggingface_hub` resolve one.

    Resolves `MODEL_INFO_LOOKUP_API_KEY` to `None`. Sending the placeholder as a
    token makes the Hub treat the request as unauthenticated (and rate limit it
    as such), and passing any token at all stops `huggingface_hub` falling back
    to `HF_TOKEN` or the token cached by `huggingface-cli login`.
    """
    return None if api_key == MODEL_INFO_LOOKUP_API_KEY else api_key


class HFChatTemplateInfo(BaseModel):
    """Chat template used to render prompts."""

    source: Literal["tokenizer", "model_arg"] | None
    """`tokenizer` (the tokenizer's template), `model_arg` (the `chat_template` model arg), or `None` when no template is applied."""

    name: str | None = None
    """Name of the tokenizer template selected by the `chat_template` model arg."""

    sha256: str | None
    """SHA-256 of the template text. When the tokenizer has named templates and none is selected, the full set is hashed as sorted JSON."""


class HFGenerationConfigInfo(BaseModel):
    """Generation config the model applies before Inspect's `GenerateConfig`."""

    source: str
    """Value of the `generation_config` model arg: `auto`, `default`, a path or Hub id, or `object` for a `transformers.GenerationConfig`."""

    values: dict[str, Any]
    """Fields that differ from the `transformers` defaults."""


class HFModelConfig(BaseModel):
    """Model repository inputs that shape prompts and sampling.

    Recorded in `ModelOutput.metadata["hf_model_config"]`.
    """

    chat_template: HFChatTemplateInfo
    generation_config: HFGenerationConfigInfo
    trust_remote_code: bool


class HuggingFaceAPI(ModelAPI):
    def __init__(
        self,
        model_name: str,
        base_url: str | None = None,
        api_key: str | None = None,
        config: GenerateConfig = GenerateConfig(),
        **model_args: Any,
    ):
        super().__init__(
            model_name=model_name,
            base_url=base_url,
            api_key=api_key,
            api_key_vars=[HF_TOKEN],
            config=config,
        )

        # set random seeds
        if config.seed is not None:
            set_random_seeds(config.seed)

        # collect known model_args (then delete them so we can pass the rest on)
        def collect_model_arg(name: str) -> Any | None:
            nonlocal model_args
            value = model_args.get(name, None)
            if value is not None:
                model_args.pop(name)
            return value

        device = collect_model_arg("device")
        tokenizer = collect_model_arg("tokenizer")
        model_path = collect_model_arg("model_path")
        tokenizer_path = collect_model_arg("tokenizer_path")
        self.batch_size = collect_model_arg("batch_size")
        self.chat_template = collect_model_arg("chat_template")
        self.use_chat_template = collect_model_arg("use_chat_template")
        self.tokenizer_call_args = collect_model_arg("tokenizer_call_args")
        self.enable_thinking = collect_model_arg("enable_thinking")
        if self.tokenizer_call_args is None:
            self.tokenizer_call_args = {}
        self.hidden_states = collect_model_arg("hidden_states")
        do_sample = collect_model_arg("do_sample")
        self.do_sample: bool = do_sample if do_sample is not None else True
        trust_remote_code = collect_model_arg("trust_remote_code")
        if trust_remote_code is None:
            trust_remote_code = False
        if not isinstance(trust_remote_code, bool):
            raise ValueError("trust_remote_code must be a bool")
        self.trust_remote_code = trust_remote_code
        generation_config = collect_model_arg("generation_config")
        if generation_config is None:
            generation_config = "auto"
        if isinstance(generation_config, str):
            self.generation_config_source = generation_config
        elif isinstance(generation_config, GenerationConfig):
            # from_pretrained() uses it in place of the repository's config
            model_args["generation_config"] = generation_config
            self.generation_config_source = "object"
        else:
            raise ValueError(
                "generation_config must be 'auto', 'default', a path or "
                "Hugging Face Hub id to load a generation config from, or a "
                "transformers.GenerationConfig"
            )

        # select the transformers auto-class used to load the model. Some
        # architectures (e.g. the Mistral 3 series and other image-text-to-text
        # models) are not registered with AutoModelForCausalLM and must be
        # loaded with a different class such as AutoModelForImageTextToText.
        auto_model_class = collect_model_arg("auto_model_class")
        if auto_model_class is not None:
            if not isinstance(auto_model_class, str):
                raise ValueError("auto_model_class must be a str")
            model_loader = getattr(transformers, auto_model_class, None)
            if model_loader is None:
                raise ValueError(
                    f"auto_model_class '{auto_model_class}' is not a valid "
                    "transformers class"
                )
        else:
            model_loader = AutoModelForCausalLM

        # device
        if device:
            self.device = device
        elif torch.backends.mps.is_available():
            self.device = "mps"
        elif torch.cuda.is_available():
            self.device = "cuda:0"
        else:
            self.device = "cpu"

        # model
        if model_path:
            self.model: Any = model_loader.from_pretrained(
                model_path,
                device_map=self.device,
                token=hub_token(self.api_key),
                trust_remote_code=trust_remote_code,
                **model_args,
            )
        else:
            self.model = model_loader.from_pretrained(
                model_name,
                device_map=self.device,
                token=hub_token(self.api_key),
                trust_remote_code=trust_remote_code,
                **model_args,
            )

        # tokenizer
        if tokenizer:
            self.tokenizer = AutoTokenizer.from_pretrained(  # type: ignore[no-untyped-call]
                tokenizer,
                token=hub_token(self.api_key),
                trust_remote_code=trust_remote_code,
            )
        elif model_path:
            if tokenizer_path:
                self.tokenizer = AutoTokenizer.from_pretrained(  # type: ignore[no-untyped-call]
                    tokenizer_path,
                    token=hub_token(self.api_key),
                    trust_remote_code=trust_remote_code,
                )
            else:
                self.tokenizer = AutoTokenizer.from_pretrained(  # type: ignore[no-untyped-call]
                    model_path,
                    token=hub_token(self.api_key),
                    trust_remote_code=trust_remote_code,
                )
        else:
            self.tokenizer = AutoTokenizer.from_pretrained(  # type: ignore[no-untyped-call]
                model_name,
                token=hub_token(self.api_key),
                trust_remote_code=trust_remote_code,
            )
        # LLMs generally don't have a pad token and we need one for batching
        self.tokenizer.pad_token = self.tokenizer.eos_token
        self.tokenizer.padding_side = "left"

        if isinstance(generation_config, str) and generation_config != "auto":
            self.model.generation_config = resolve_generation_config(
                generation_config,
                self.model.generation_config,
                token=hub_token(self.api_key),
            )

    @override
    def close(self) -> None:
        self.model = None
        self.tokenizer = None  # type: ignore[assignment]
        gc.collect()

    async def generate(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput:
        # create handler
        handler: ChatAPIHandler | None = (
            HFHandler(self.model_name, self.model_family()) if len(tools) > 0 else None
        )

        # create chat
        chat = self.hf_chat(input, tools)

        assert isinstance(self.tokenizer_call_args, dict)
        # A rendered chat template may already contain the model's special
        # tokens (e.g. BOS for Gemma and Llama 3), so tokenizing it must not
        # add them a second time. An explicit tokenizer_call_args value still wins.
        tokenizer_call_args = dict(self.tokenizer_call_args)
        if (
            "add_special_tokens" not in tokenizer_call_args
            and self._effective_chat_template() is not None
        ):
            tokenizer_call_args["add_special_tokens"] = False
        # prepare tokenizer
        tokenizer = functools.partial(  # type: ignore[misc]
            self.tokenizer,
            return_tensors="pt",
            padding=True,
            **tokenizer_call_args,
        )

        # prepare generator
        kwargs: dict[str, Any] = dict(do_sample=self.do_sample)
        # Keep the padding of finished sequences in sync with tokenization.
        pad_token_id = self.tokenizer.pad_token_id
        if pad_token_id is not None:
            kwargs["pad_token_id"] = pad_token_id
        if config.max_tokens is not None:
            kwargs["max_new_tokens"] = config.max_tokens
        if config.temperature is not None:
            kwargs["temperature"] = config.temperature
        if config.top_p is not None:
            kwargs["top_p"] = config.top_p
        if config.top_k is not None:
            kwargs["top_k"] = config.top_k
        if config.logprobs is not None:
            kwargs["output_logits"] = config.logprobs
        if self.hidden_states is not None:
            kwargs["output_hidden_states"] = self.hidden_states
        if "return_dict_in_generate" in kwargs:
            assert kwargs["return_dict_in_generate"]
        if config.stop_seqs is not None:
            from transformers.generation import StopStringCriteria  # type: ignore

            stopping_criteria = [StopStringCriteria(self.tokenizer, config.stop_seqs)]
            kwargs["stopping_criteria"] = stopping_criteria

        kwargs["return_dict_in_generate"] = True
        generator = functools.partial(self.model.generate, **kwargs)

        # prepare decoder
        decoder = functools.partial(
            self.tokenizer.batch_decode,
            skip_special_tokens=True,
            clean_up_tokenization_spaces=False,
        )

        # generate (uses a queue to batch so we await)
        response = await batched_generate(
            GenerateInput(
                input=chat,
                device=self.model.device,
                tokenizer=tokenizer,
                generator=generator,
                decoder=decoder,
                batch_size=config.max_connections or self.max_connections(),
                end_tokens=self._end_tokens(),
                max_new_tokens=config.max_tokens,
                stop_seqs=tuple(config.stop_seqs) if config.stop_seqs else (),
            )
        )

        # gather logprobs
        final_logprobs = None
        if config.logprobs is not None:
            final_logprobs = extract_logprobs(
                response=response,
                top=config.top_logprobs,
                tokenizer=self.tokenizer,
            )

        # construct choice
        message = chat_completion_assistant_message(
            response, tools, handler, self.model_name
        )
        stop_reason: StopReason = (
            "tool_calls"
            if message.tool_calls and response.stop_reason == "stop"
            else response.stop_reason
        )
        choice = ChatCompletionChoice(
            message=message,
            stop_reason=stop_reason,
            logprobs=(
                Logprobs(content=final_logprobs) if final_logprobs is not None else None
            ),
        )

        # return output
        return ModelOutput(
            model=self.model_name,
            choices=[choice],
            usage=ModelUsage(
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
                total_tokens=response.total_tokens,
            ),
            time=response.time,
            metadata=self._output_metadata(response),
        )

    def _output_metadata(self, response: GenerateOutput) -> dict[str, Any]:
        metadata: dict[str, Any] = {"hf_model_config": self.repo_config.model_dump()}
        if response.hidden_states is not None:
            metadata["hidden_states"] = response.hidden_states
        return metadata

    @functools.cached_property
    def repo_config(self) -> HFModelConfig:
        """Record the model-repository inputs that shape prompts and sampling.

        A model repository's chat template and `generation_config.json` change
        what the model is prompted with and how it samples, independent of its
        weights. Recording their effective values lets a reader of the log see
        what the repository contributed to a result.
        """
        chat_template = self._effective_chat_template()
        tokenizer_templates = self.tokenizer.chat_template
        template_name: str | None = None
        template_source: Literal["tokenizer", "model_arg"] | None
        if chat_template is None:
            template_source = None
        elif (
            isinstance(self.chat_template, str)
            and isinstance(tokenizer_templates, dict)
            and self.chat_template in tokenizer_templates
        ):
            # transformers treats the model arg as a template name here
            template_name = self.chat_template
            chat_template = tokenizer_templates[template_name]
            template_source = "tokenizer"
        elif isinstance(self.chat_template, str):
            template_source = "model_arg"
        else:
            template_source = "tokenizer"
        values = {
            name: value
            for name, value in json.loads(
                self.model.generation_config.to_json_string(use_diff=True)
            ).items()
            if name != "transformers_version" and not name.startswith("_")
        }
        return HFModelConfig(
            chat_template=HFChatTemplateInfo(
                source=template_source,
                name=template_name,
                sha256=chat_template_sha256(chat_template),
            ),
            generation_config=HFGenerationConfigInfo(
                source=self.generation_config_source, values=values
            ),
            trust_remote_code=self.trust_remote_code,
        )

    def _end_tokens(self) -> "EndTokens":
        """Token ids `model.generate` ends and pads a sequence with.

        EOS ids come from the model's generation config. The pad id is the
        tokenizer's when it has one (`generate` is passed it explicitly), else
        the generation config's, else the first EOS id, as `generate` does.
        When the generation config has no `eos_token_id`, `generate` has no EOS
        stopping criterion and doesn't pad finished rows, so the pad id is None
        and no tokens are trimmed.
        """
        generation_config = getattr(self.model, "generation_config", None)
        eos = getattr(generation_config, "eos_token_id", None)
        if eos is None:
            return EndTokens(eos_token_ids=frozenset(), pad_token_id=None)
        eos_ids = (
            [eos]
            if isinstance(eos, int)
            else [v for v in eos if isinstance(v, int)]
            if isinstance(eos, list | tuple)
            else []
        )
        pad = self.tokenizer.pad_token_id
        if not isinstance(pad, int):
            pad = getattr(generation_config, "pad_token_id", None)
        if not isinstance(pad, int):
            pad = eos_ids[0] if eos_ids else None
        return EndTokens(eos_token_ids=frozenset(eos_ids), pad_token_id=pad)

    @override
    def max_tokens(self) -> int | None:
        """Default is 16, bump it up to a value suitable for evals."""
        return DEFAULT_MAX_TOKENS

    @override
    def max_connections(self) -> int:
        """Effectively the batch size."""
        return 32

    @override
    def collapse_user_messages(self) -> bool:
        return True

    def _effective_chat_template(self) -> str | None:
        """Chat template `hf_chat` will apply, or `None` for the manual fallback."""
        chat_template = (
            self.chat_template
            if isinstance(self.chat_template, str)
            else self.tokenizer.chat_template
        )
        if self.use_chat_template is False:
            return None
        return chat_template

    def hf_chat(self, messages: list[ChatMessage], tools: list[ToolInfo]) -> str:
        # convert to hf format
        tools_list = []
        hf_messages = copy.deepcopy(emulate_reasoning_history(messages))
        if len(tools) > 0:
            tools_list = [
                tool_function_dump(tool, exclude=JSON_SCHEMA_EXTENDED_FIELDS)
                for tool in tools
            ]
            family = self.model_family().lower()
            if "mistral" in family:
                hf_messages = shorten_tool_id(hf_messages)
                tools_list = tools_to_mistral_format(tools_list)
            elif "qwen" in family:
                hf_messages = inspect_tools_to_string(hf_messages)

        hf_messages = message_content_to_string(hf_messages)
        chat_template = self._effective_chat_template()

        # apply chat template
        if chat_template is not None:
            chat = self._apply_chat_template(
                hf_messages=hf_messages,
                tools_list=tools_list,
                chat_template=chat_template,
            )
        else:
            chat = ""
            for message in hf_messages:
                chat += f"{message.role}: {message.content}\n"
        # return
        return chat

    def _apply_chat_template(
        self,
        hf_messages: list[ChatMessage],
        tools_list: list[dict[str, Any]],
        chat_template: str | None,
    ) -> str:
        # convert to dicts so templates that use dict methods
        # (e.g. `message.get('reasoning')`) render correctly
        messages = [message.model_dump(exclude_none=True) for message in hf_messages]

        prefilled = hf_messages and hf_messages[-1].role == "assistant"

        # note: prefilled templates doesn't work properly for legacy transformers versions
        if prefilled:
            verify_required_version(
                "Prefilled messages for Hugging Face models", "transformers", "4.46.0"
            )

        template_args: dict[str, Any] = dict(
            add_generation_prompt=not prefilled,
            continue_final_message=prefilled,
            tokenize=False,
            tools=tools_list if len(tools_list) > 0 else None,
            enable_thinking=self.enable_thinking,
        )

        if chat_template is not None:
            try:
                return cast(
                    str,
                    self.tokenizer.apply_chat_template(
                        messages,
                        chat_template=chat_template,
                        **template_args,
                    ),
                )
            except TypeError:
                # Back-compat for tokenizers that don't accept `chat_template=` kwarg.
                original_template = self.tokenizer.chat_template
                try:
                    self.tokenizer.chat_template = chat_template
                    return cast(
                        str,
                        self.tokenizer.apply_chat_template(
                            messages,
                            **template_args,
                        ),
                    )
                finally:
                    self.tokenizer.chat_template = original_template

        return cast(
            str,
            self.tokenizer.apply_chat_template(
                messages,
                **template_args,
            ),
        )


def chat_template_sha256(chat_template: str | dict[str, str] | None) -> str | None:
    """Hash a chat template; a set of named templates is hashed as sorted JSON."""
    if chat_template is None:
        return None
    if not isinstance(chat_template, str):
        chat_template = json.dumps(chat_template, sort_keys=True)
    return hashlib.sha256(chat_template.encode()).hexdigest()


GENERATION_SPECIAL_TOKENS = (
    "bos_token_id",
    "eos_token_id",
    "pad_token_id",
    "decoder_start_token_id",
)


def resolve_generation_config(
    source: str, repo_config: GenerationConfig, token: str | None
) -> GenerationConfig:
    """Build the generation config used in place of the model repository's.

    `"default"` uses the `transformers` defaults. Any other value is a local
    path or Hub id to load the config from, using the model's generation config
    class. In both cases the special token ids come from the repository, since
    they refer to its tokenizer's vocabulary and generation needs the EOS token
    to stop.

    Raises:
        ValueError: `"default"` was requested for a model whose generation
            config is a `GenerationConfig` subclass. Such models (e.g. diffusion
            models) need model-specific settings that have no defaults.
    """
    config_class = type(repo_config)
    if source == "default":
        if config_class is not GenerationConfig:
            raise ValueError(
                "generation_config='default' is not supported for models that "
                f"use {config_class.__name__}, whose settings are model-specific. "
                "Pass a path or Hugging Face Hub id to a generation config you "
                "trust instead."
            )
        config = GenerationConfig.from_dict({})
    else:
        config = config_class.from_pretrained(source, token=token)
    for name in GENERATION_SPECIAL_TOKENS:
        setattr(config, name, getattr(repo_config, name, None))
    # transformers 4.x regenerates a config marked as derived from the model
    # config from the model's config.json on generate(), which would restore
    # the repository's legacy generation parameters
    config._from_model_config = False  # noqa: SLF001  # transformers 4.x has no public option to stop generate() regenerating the config; without this the repository's legacy generation parameters return
    return config


def message_content_to_string(messages: list[ChatMessage]) -> list[ChatMessage]:
    """Convert list of content in `ChatMessageAssistant`, `ChatMessageUser` or `ChatMessageSystem` to a string."""
    for message in messages:
        if isinstance(message.content, list):
            is_multimodal = any(
                isinstance(
                    item, ContentAudio | ContentImage | ContentVideo | ContentDocument
                )
                for item in message.content
            )
            if is_multimodal:
                raise NotImplementedError(
                    "HuggingFace provider does not support multimodal content, please provide text inputs only."
                )
            message.content = message.text
    return messages


def shorten_tool_id(messages: list[ChatMessage]) -> list[ChatMessage]:
    """Shorten the tool_call_id in the messages to the last 9 characters for Mistral."""
    for i, message in enumerate(messages):
        if message.role == "tool":
            # Trim tool_call_id in tool messages
            if message.tool_call_id is not None:
                message.tool_call_id = message.tool_call_id[-9:]
        elif message.role == "assistant" and hasattr(message, "tool_calls"):
            # Trim tool_call IDs inside tool_calls for assistant messages
            for tool_call in message.tool_calls or []:
                tool_call.id = tool_call.id[-9:]
    return messages


def tools_to_mistral_format(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert tools to the format required for Mistral."""
    mistral_tools = []
    for tool in tools:
        mistral_tools.append(
            {
                "function": {
                    "name": tool["name"],
                    "description": tool["description"],
                    "parameters": {
                        "type": tool["parameters"]["type"],
                        "properties": tool["parameters"]["properties"],
                        "required": tool["parameters"]["required"],
                    },
                }
            }
        )
    return mistral_tools


def inspect_tools_to_string(messages: list[ChatMessage]) -> list[ChatMessage]:
    """Convert tools to a string for Qwen."""
    for message in messages:
        if message.role == "assistant":
            # check if the message contains a tool call
            tool_content = ""
            if message.tool_calls:
                for tool_call in message.tool_calls:
                    tool_content += f'\n```json\n{{"name": "{tool_call.function}", "arguments": {json.dumps(tool_call.arguments)}}}\n```'
            # remove the tool call from the message
            message.tool_calls = None
            if isinstance(message.content, str):
                message.content += tool_content
            else:
                message.content.append(ContentText(text=tool_content))
    return messages


def chat_completion_assistant_message(
    response: Any,
    tools: list[ToolInfo],
    handler: ChatAPIHandler | None,
    model_name: str,
) -> ChatMessageAssistant:
    if handler:
        return handler.parse_assistant_response(response.output, tools)
    else:
        return ChatMessageAssistant(
            content=response.output, model=model_name, source="generate"
        )


def set_random_seeds(seed: int | None = None) -> None:
    if seed is None:
        seed = np.random.default_rng().integers(2**32 - 1)  # type: ignore
    # python hash seed
    os.environ["PYTHONHASHSEED"] = str(seed)
    # transformers seed
    set_seed(seed)  # type: ignore


# return value from generate as a result of specifying return_dict_in_generate
class ModelGenerateOutput:
    sequences: Tensor
    logits: tuple[Tensor]
    hidden_states: tuple[tuple[Tensor]] | None


class Tokenizer(Protocol):
    def __call__(
        self, input: list[str]
    ) -> dict[Literal["input_ids", "attention_mask"], Tensor]: ...


class Generator(Protocol):
    def __call__(self, input_ids: Tensor, attention_mask: Tensor) -> Tensor: ...


class Decoder(Protocol):
    def __call__(self, sequences: Tensor) -> list[str]: ...


class EndTokens(NamedTuple):
    """Token ids `model.generate` ends a sequence with and pads it with."""

    eos_token_ids: frozenset[int]
    pad_token_id: int | None


@dataclass
class GenerateInput:
    input: str
    device: str
    tokenizer: Tokenizer
    generator: Generator
    decoder: Decoder
    batch_size: int
    end_tokens: EndTokens
    """EOS and padding ids, used to find where each sample's output ends."""
    max_new_tokens: int | None = None
    stop_seqs: tuple[str, ...] = ()


@dataclass
class GenerateOutput:
    output: str
    input_tokens: int
    output_tokens: int
    total_tokens: int
    token_ids: list[int]
    logprobs: torch.Tensor | None
    hidden_states: list[list[Any]] | None
    time: float
    stop_reason: StopReason = "unknown"


@dataclass
class _QueueItem:
    input: GenerateInput
    future: Future[GenerateOutput]
    key: Hashable


batch_thread: Thread | None = None

batch_queue: "Queue[_QueueItem]" = Queue()


async def batched_generate(input: GenerateInput) -> GenerateOutput:
    # start the background thread if necessary
    global batch_thread
    if batch_thread is None:
        batch_thread = Thread(target=process_batches, daemon=True)
        batch_thread.start()

    # enqueue the job
    future = Future[GenerateOutput]()
    batch_queue.put(_QueueItem(input=input, future=future, key=_batch_key(input)))

    # await the future
    with trace_action(logger, "HF Batched Generate", "HF Batched Generate"):
        while True:
            try:
                return future.result(timeout=0.01)
            except concurrent.futures.TimeoutError:
                pass
            await anyio.sleep(1)


def process_batches() -> None:
    while True:
        # drain the queue (wait until no new messages have shown up for 2 seconds)
        for batch in _drain_batches(batch_queue, timeout=2):
            _generate_batch(batch)


def _drain_batches(
    queue: "Queue[_QueueItem]", timeout: float
) -> list[list[_QueueItem]]:
    """Drain queued requests into batches that can be generated together.

    Stops when no request has arrived for `timeout` seconds or when it has
    collected a batch size of requests across all batches, so requests that
    keep arriving with different settings cannot hold back the ones already
    collected. Requests are grouped by their batch key, so each batch holds
    requests for one model with the same tokenizer, generation and decoder
    settings, and no more than its batch size. Batches are returned in order of
    their first request.
    """
    batches: dict[Hashable, list[_QueueItem]] = {}
    collected = 0
    while True:
        try:
            item = queue.get(timeout=timeout)
        except Empty:
            # we have exhausted the queue
            break
        batches.setdefault(item.key, []).append(item)
        collected += 1
        if collected >= item.input.batch_size:
            # max batch size reached
            break
    return list(batches.values())


def _batch_key(input: GenerateInput) -> Hashable:
    """Key that is equal for requests that can share a batch.

    `generate()` builds new partials for every call, so the key is built from
    what they carry: the model and tokenizer objects (by identity) and their
    keyword arguments (by value). Identity is safe because a queued request
    holds references to those objects until it is generated.
    """
    return (
        input.device,
        input.batch_size,
        _callable_key(input.tokenizer),
        _callable_key(input.generator),
        _callable_key(input.decoder),
    )


def _callable_key(fn: object) -> Hashable:
    if isinstance(fn, functools.partial):
        return (
            _callable_key(fn.func),
            tuple(_value_key(arg) for arg in fn.args),
            tuple(
                sorted((name, _value_key(value)) for name, value in fn.keywords.items())
            ),
        )
    if isinstance(fn, MethodType):
        # a new bound method object is created on each attribute access
        return ("method", id(fn.__self__), fn.__func__)
    return ("object", id(fn))


def _value_key(value: object) -> Hashable:
    if value is None or isinstance(value, str | int | float):
        return value
    if isinstance(value, list | tuple):
        return (type(value).__name__, tuple(_value_key(item) for item in value))
    if isinstance(value, dict):
        return ("dict", tuple((key, _value_key(item)) for key, item in value.items()))
    if isinstance(value, transformers.generation.StopStringCriteria):
        # built anew from config.stop_seqs on each call
        return ("StopStringCriteria", value.stop_strings)
    if callable(value):
        return _callable_key(value)
    return ("object", id(value))


def _generate_batch(batch: list[_QueueItem]) -> None:
    try:
        # capture the generator and decoder functions
        start_time = time.monotonic()
        first_input = batch[0].input
        device = first_input.device
        tokenizer = first_input.tokenizer
        generator = first_input.generator
        decoder = first_input.decoder

        # tokenize and move to device
        tokenized_inputs = tokenizer([item.input.input for item in batch])
        input_ids = tokenized_inputs["input_ids"]
        attention_mask = tokenized_inputs["attention_mask"]
        input_ids = input_ids.to(device)
        attention_mask = attention_mask.to(device)

        # generate
        with torch.inference_mode():
            generation_outputs = cast(
                ModelGenerateOutput,
                generator(input_ids=input_ids, attention_mask=attention_mask),
            )
            generate_ids = generation_outputs.sequences
            logits = generation_outputs.logits
            hidden_states = generation_outputs.hidden_states

        # get logprobs from logits
        logprobs = None
        if logits is not None:
            stacked_logits = torch.stack(logits).transpose(0, 1)
            logprobs = torch.nn.functional.log_softmax(stacked_logits, dim=-1)

        # decode
        generated_tokens = generate_ids[:, input_ids.size(dim=1) :]
        if logprobs is not None:
            assert logprobs.shape[1] == generated_tokens.shape[1]
        outputs = decoder(sequences=generated_tokens)

        # inputs are padded to the longest prompt and outputs to the longest
        # generation in the batch, so count each sample's own tokens
        input_lengths = attention_mask.sum(dim=1).tolist()
        generated_rows = generated_tokens.tolist()
        output_lengths = [
            _output_length(row, first_input.end_tokens) for row in generated_rows
        ]
        stop_reasons = [
            _stop_reason(
                tokens=row,
                output_tokens=output_length,
                end_tokens=item.input.end_tokens,
                max_new_tokens=item.input.max_new_tokens,
                output=output,
                stop_seqs=item.input.stop_seqs,
            )
            for item, row, output_length, output in zip(
                batch, generated_rows, output_lengths, outputs
            )
        ]

        # call back futures
        total_time = time.monotonic() - start_time
        for i, output in enumerate(outputs):
            future = batch[i].future
            input_tokens = int(input_lengths[i])
            output_tokens = output_lengths[i]

            # asyncio futures are not thread safe, so we need to pass the event loop
            # down to this point, so we can mark the future as done in a thread safe manner.
            # see: https://docs.python.org/3/library/asyncio-dev.html#concurrency-and-multithreading
            future.set_result(
                GenerateOutput(
                    output=output,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    total_tokens=input_tokens + output_tokens,
                    token_ids=generated_rows[i][:output_tokens],
                    logprobs=(
                        logprobs[i][:output_tokens] if logprobs is not None else None
                    ),
                    # slice this sample out of the batch dimension and
                    # materialize to lists here (off the event loop) so each
                    # sample records only its own activations, once
                    hidden_states=hidden_states_to_jsonable(
                        hidden_states, sample_index=i
                    ),
                    time=total_time,
                    stop_reason=stop_reasons[i],
                )
            )

    except Exception as ex:
        for item in batch:
            # an earlier sample may already have its result; setting an
            # exception on it would raise and stop the batch thread
            if not item.future.done():
                item.future.set_exception(ex)


def _output_length(tokens: list[int], end_tokens: EndTokens) -> int:
    """Number of tokens a sample generated, excluding batch padding.

    `generate` pads a finished sequence with a trailing run of pad ids, so the
    count ends at the first EOS id (inclusive) or where that trailing run
    starts, whichever is first. A pad id generated mid-text is counted. When
    the pad id is also an EOS id, a sample that ended on a stop string and was
    then padded can't be told apart from one that ended on EOS, so it counts
    one token too many. When the pad id is not an EOS id, a sample whose real
    output ends with the pad id has those tokens dropped, since they look like
    padding.
    """
    length = len(tokens)
    for i, token in enumerate(tokens):
        if token in end_tokens.eos_token_ids:
            length = i + 1
            break
    pad = end_tokens.pad_token_id
    if pad is not None:
        unpadded = len(tokens)
        while unpadded > 0 and tokens[unpadded - 1] == pad:
            unpadded -= 1
        if pad in end_tokens.eos_token_ids and unpadded < len(tokens):
            # the first token of the run is the sequence's own EOS
            unpadded += 1
        length = min(length, unpadded)
    return length


def _stop_reason(
    tokens: list[int],
    output_tokens: int,
    end_tokens: EndTokens,
    max_new_tokens: int | None,
    output: str,
    stop_seqs: tuple[str, ...],
) -> StopReason:
    """Determine why a sample stopped generating.

    EOS takes precedence over `max_new_tokens` so an EOS emitted on the final
    allowed token is reported as `"stop"`. A sequence that finished earlier
    than its batch (leaving trailing padding) or matched a stop sequence is
    also `"stop"`. A stop string that is a special token is stripped by
    `skip_special_tokens=True` decoding, so it is only detected via the
    early-stop length check. Otherwise reaching `max_new_tokens` is
    `"max_tokens"`.
    """
    if output_tokens > 0 and tokens[output_tokens - 1] in end_tokens.eos_token_ids:
        return "stop"
    if output_tokens < len(tokens):
        return "stop"
    if stop_seqs and (
        any(seq and seq in output for seq in stop_seqs)
        or (max_new_tokens is not None and output_tokens < max_new_tokens)
    ):
        return "stop"
    if max_new_tokens is not None and output_tokens >= max_new_tokens:
        return "max_tokens"
    return "unknown"


def extract_logprobs(
    response: GenerateOutput,
    top: int | None,
    tokenizer: PreTrainedTokenizerBase,
) -> list[Logprob]:
    assert response.logprobs is not None
    k = top or 1
    topk_values, topk_inds = response.logprobs.topk(k=k, dim=-1)
    final_logprobs = []
    for i, (toks, vals) in enumerate(zip(topk_inds, topk_values)):
        top_logprobs: list[TopLogprob] = []
        for tok, val in zip(toks, vals):
            # TODO: you get byte artifacts converting single ids to tokens like this...
            # but `tokenizer.decode` strips spaces. There must be a better way to do this.
            token_str = tokenizer.convert_ids_to_tokens(tok.item())
            top_logprobs.append(
                TopLogprob(
                    token=token_str,  # type: ignore[arg-type]
                    logprob=val,
                    bytes=list(map(ord, token_str)),
                )
            )
        token_id = response.token_ids[i]
        # a model can have more output ids than its tokenizer has tokens
        token = cast(str | None, tokenizer.convert_ids_to_tokens(token_id)) or ""
        final_logprobs.append(
            Logprob(
                token=token,
                logprob=response.logprobs[i, token_id].item(),
                bytes=list(map(ord, token)),
                top_logprobs=top_logprobs,
            )
        )
    return final_logprobs
