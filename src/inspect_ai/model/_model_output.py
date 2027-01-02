import uuid
from logging import Logger
from typing import Any, Callable, Literal, NamedTuple, Type, TypeVar

from pydantic import BaseModel, Field, JsonValue, PrivateAttr, model_validator

from inspect_ai._util.content import Content
from inspect_ai._util.logger import warn_once
from inspect_ai.tool._tool_call import ToolCall

from ._chat_message import ChatMessage, ChatMessageAssistant
from ._model_data.model_data import ModelCost

_T = TypeVar("_T", int, float)


class ModelUsage(BaseModel):
    """Token usage for completion."""

    input_tokens: int = Field(default=0)
    """Input tokens charged at full rate (excludes cached tokens).

    This count excludes tokens reported in input_tokens_cache_read and
    input_tokens_cache_write. The true total input token count is:
    input_tokens + (input_tokens_cache_read or 0) + (input_tokens_cache_write or 0).
    """

    output_tokens: int = Field(default=0)
    """Total output tokens used."""

    total_tokens: int = Field(default=0)
    """Total tokens used."""

    input_tokens_cache_write: int | None = Field(default=None)
    """Number of tokens written to the cache."""

    input_tokens_cache_read: int | None = Field(default=None)
    """Number of tokens retrieved from the cache."""

    reasoning_tokens: int | None = Field(default=None)
    """Number of tokens used for reasoning."""

    total_cost: float | None = Field(default=None)
    """Total cost in dollars for this usage."""

    def __add__(self, other: "ModelUsage") -> "ModelUsage":
        def optional_sum(a: _T | None, b: _T | None) -> _T | None:
            if a is not None and b is not None:
                return a + b
            if a is not None:
                return a
            if b is not None:
                return b
            return None

        return ModelUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
            input_tokens_cache_write=optional_sum(
                self.input_tokens_cache_write, other.input_tokens_cache_write
            ),
            input_tokens_cache_read=optional_sum(
                self.input_tokens_cache_read, other.input_tokens_cache_read
            ),
            reasoning_tokens=optional_sum(
                self.reasoning_tokens, other.reasoning_tokens
            ),
            total_cost=optional_sum(self.total_cost, other.total_cost),
        )


class ServedModelUsage(NamedTuple):
    """Part of a call's usage and the model that served it, for pricing."""

    model: str
    """Model info name of the serving model (e.g. `"anthropic/claude-opus-4-8"`)."""

    usage: ModelUsage
    """Usage served by `model`."""

    cost: ModelCost | None = None
    """Cost data for `model`, when the provider has it (otherwise looked up by `model`)."""


class ModelFallback(BaseModel):
    """A model fallback (request served by a different model than requested)."""

    model: str
    """Model that was originally requested."""

    fallback_model: str
    """Model that served the request after fallback."""

    count: int = Field(default=1)
    """Number of requests served via this fallback.

    Usually 1 on a single `ModelOutput`. An Anthropic generate call that
    continues a `pause_turn` sends several requests and reports how many of
    them fell back. Summed in the sample-level `model_fallbacks` rollup.
    """

    metadata: dict[str, Any] | None = Field(default=None)
    """Provider-specific fallback diagnostics (e.g. Anthropic handoffs/iterations).

    Per-call only — not included in the aggregated sample-level rollup.
    """


StopReason = Literal[
    "stop",
    "max_tokens",
    "model_length",
    "tool_calls",
    "content_filter",
    "unknown",
]
"""Reason that the model stopped or failed to generate."""


class StopCategory(BaseModel):
    """A single refusal/safety category reported by (or derived for) a model stop."""

    category: str
    """Category name (e.g. "cyber", "HARM_CATEGORY_DANGEROUS_CONTENT", "VIOLENCE", "hate")."""

    level: str | None = Field(default=None)
    """Severity/probability/confidence the provider reported (e.g. "high", "HIGH"), if any."""


class StopDetails(BaseModel):
    """Additional detail about why a model stopped generating (e.g. a content refusal).

    `categories` is the canonical list (always iterable; a single-category provider
    appears as one entry). `category` and `explanation` are a convenience high-level
    summary derived from the same data — `category` is the primary category and
    `explanation` is human-readable (synthesized from `categories` when the provider
    supplies no text). Read either way; both describe the same stop.
    """

    type: str | None = Field(default=None)
    """Kind of stop detail when reported (e.g. "refusal", or a provider finish/stop reason)."""

    category: str | None = Field(default=None)
    """Primary refusal/safety category (mirrors `categories[0]`), when available."""

    explanation: str | None = Field(default=None)
    """Human-readable description. Not guaranteed stable — do not parse programmatically."""

    categories: list[StopCategory] = Field(default_factory=list)
    """All categories that triggered the stop. Always a list (may be empty for free-text refusals)."""


SCHEMA_ENFORCEMENT_FAILED = "schema_enforcement_failed"
"""`StopDetails.type` when output does not match the requested schema."""


def collect_stop_details(
    provider: str,
    logger: Logger,
    fn: Callable[[], StopDetails | None],
) -> StopDetails | None:
    """Defensively collect `StopDetails` from a provider response.

    Calls `fn()` (a provider-specific extractor), catching any unexpected data
    shape so a surprising payload warns rather than breaking generation. Also
    normalizes the result: drops empty details and keeps the scalar `category`
    in sync with `categories[0]`.

    Args:
        provider: Provider name (used in the warning message).
        logger: Logger to emit a one-time warning to on failure.
        fn: Extractor returning `StopDetails | None`.

    Returns:
        Normalized `StopDetails`, or `None` when there is nothing to report or
        an unexpected shape was encountered.
    """
    try:
        details = fn()
    except Exception as ex:
        warn_once(
            logger,
            f"Unexpected data shape collecting stop_details from {provider}: {ex}",
        )
        return None

    # only attach when there is something to report
    if details is None or (not details.categories and not details.explanation):
        return None

    # keep the high-level summary in sync with the canonical list
    if details.category is None and details.categories:
        details.category = details.categories[0].category
    if details.explanation is None and details.categories:
        details.explanation = _summarize_stop_categories(details.categories)

    return details


def _summarize_stop_categories(categories: list[StopCategory]) -> str:
    """Synthesize a human-readable explanation from a list of categories."""
    parts = [f"{c.category} ({c.level})" if c.level else c.category for c in categories]
    return "Content filtered: " + ", ".join(parts)


class TopLogprob(BaseModel):
    """List of the most likely tokens and their log probability, at this token position."""

    token: str
    """The top-kth token represented as a string."""

    logprob: float
    """The log probability value of the model for the top-kth token."""

    bytes: list[int] | None = Field(default=None)
    """The top-kth token represented as a byte array (a list of integers)."""


class Logprob(BaseModel):
    """Log probability for a token."""

    token: str
    """The predicted token represented as a string."""

    logprob: float
    """The log probability value of the model for the predicted token."""

    bytes: list[int] | None = Field(default=None)
    """The predicted token represented as a byte array (a list of integers)."""

    top_logprobs: list[TopLogprob] | None = Field(default=None)
    """If the `top_logprobs` argument is greater than 0, this will contain an ordered list of the top K most likely tokens and their log probabilities."""


class Logprobs(BaseModel):
    """Log probability information for a completion choice."""

    content: list[Logprob]
    """a (num_generated_tokens,) length list containing the individual log probabilities for each generated token."""


class ChatCompletionChoice(BaseModel):
    """Choice generated for completion."""

    message: ChatMessageAssistant
    """Assistant message."""

    stop_reason: StopReason = Field(default="unknown")
    """Reason that the model stopped generating."""

    stop_details: StopDetails | None = Field(default=None)
    """Additional detail about the stop reason (e.g. refusal category/explanation), when provided."""

    logprobs: Logprobs | None = Field(default=None)
    """Logprobs."""

    prompt_logprobs: Logprobs | None = Field(default=None)
    """Per-prompt-token log probabilities (vLLM only).

    Placed on the choice (not ``ModelOutput``) so scorers access prompt
    and output logprobs uniformly via ``choices[0]``.  Perplexity evals
    use ``num_choices=1``, so there is no duplication in practice."""

    @model_validator(mode="before")
    @classmethod
    def migrate_stop_reason(cls: Type["ChatCompletionChoice"], values: Any) -> Any:
        if not isinstance(values, dict):
            return values
        if "stop_reason" in values:
            stop_reason = values["stop_reason"]
            if stop_reason == "length":
                values["stop_reason"] = "max_tokens"

        return values


def schema_enforcement_failed(choice: ChatCompletionChoice) -> bool:
    """Whether the provider reported output that does not match the requested schema.

    `StopReason` has no value for this stop, so it is `unknown` with these
    `stop_details`.
    """
    return (
        choice.stop_details is not None
        and choice.stop_details.type == SCHEMA_ENFORCEMENT_FAILED
    )


def truncated_stop_reason(choice: ChatCompletionChoice) -> StopReason:
    """The choice's stop reason, with a schema enforcement failure as `max_tokens`.

    For wire formats with no value for that failure. Anthropic's OpenAI
    compatible API also reports it as a response cut off at the token limit.
    """
    return "max_tokens" if schema_enforcement_failed(choice) else choice.stop_reason


class ModelOutput(BaseModel):
    """Output from model generation."""

    model: str = Field(default_factory=str)
    """Model used for generation."""

    choices: list[ChatCompletionChoice] = Field(default=[])
    """Completion choices."""

    completion: str = Field(default="")
    """Model completion."""

    usage: ModelUsage | None = Field(default=None)
    """Token usage billed for this generate call, summed over every request it made."""

    input_context_tokens: int | None = Field(default=None)
    """Tokens the input occupied in the model's context window.

    Counts the system prompt, tools and input messages, cached tokens included.
    For a call that made several requests, this is the size of the request built
    from the input, not a sum. None when not known (e.g. logs written before
    this field existed); readers then use the input side of `usage`.
    """

    fallback: ModelFallback | None = Field(default=None)
    """Model fallback that served this output (None if served by the requested model)."""

    time: float | None = Field(default=None)
    """Time elapsed (in seconds) for call to generate."""

    metadata: dict[str, Any] | None = Field(default=None)
    """Additional metadata associated with model output."""

    error: str | None = Field(default=None)
    """Error message for a content moderation refusal, a rejected oversized prompt, or output that failed the requested schema.

    On `stop_reason="model_length"`, this is set only for provider-identified
    input context-window rejections. Request-size-in-bytes rejections (such as
    Anthropic HTTP 413 and Google `"size exceeds the limit"`), output-parameter
    validation errors, and in-band `max_tokens` or context-window stops leave
    this `None`.
    """

    response_id: str | None = Field(default=None)
    """Provider id for the response (e.g. `resp_...`, `chatcmpl-...`, `msg_...`)."""

    _rejection: bool = PrivateAttr(default=False)
    """Whether a provider converted this output from an error it received before any output or usage of the call.

    A cost limit does not require usage of a rejection. Set only by Inspect's
    own providers; held in memory only (not serialized, so not logged or
    cached).
    """

    @property
    def empty(self) -> bool:
        return len(self.choices) == 0

    @property
    def stop_reason(self) -> StopReason:
        """First message stop reason."""
        return self.choices[0].stop_reason

    @property
    def message(self) -> ChatMessageAssistant:
        """First message choice."""
        return self.choices[0].message

    @model_validator(mode="after")
    def set_completion(self) -> "ModelOutput":
        if getattr(self, "completion", None) is None or not self.completion:
            self.completion = (
                self.choices[0].message.text if len(self.choices) > 0 else ""
            )
        return self

    def __setstate__(self, state: dict[Any, Any]) -> None:
        super().__setstate__(state)
        # pickles from before input_context_tokens existed (model cache
        # entries) restore without the attribute, which would raise on access
        self.__dict__.setdefault("input_context_tokens", None)
        # pickles from before the rejection label existed have no private state
        if self.__pydantic_private__ is None:
            self.__pydantic_private__ = {"_rejection": False}
        elif "_rejection" not in self.__pydantic_private__:
            # a subclass with private state of its own, pickled before the label
            raise ValueError(
                f"Cannot unpickle {type(self).__name__}: it was pickled by a "
                "version of Inspect whose ModelOutput had no rejection label."
            )

    @staticmethod
    def from_message(
        message: ChatMessage,
        stop_reason: StopReason = "stop",
    ) -> "ModelOutput":
        """Create ModelOutput from a ChatMessageAssistant.

        Args:
            message: Assistant message.
            stop_reason: Stop reason for generation
        """
        from inspect_ai.model._model import active_model

        # narrow to assistant message
        if not isinstance(message, ChatMessageAssistant):
            message = ChatMessageAssistant(content=message.content, source="generate")

        # try to find an active model if one not specified
        model = message.model
        if model is None:
            active = active_model()
            if active is not None:
                model = active.api.model_name
            else:
                model = ""

        return ModelOutput(
            model=model,
            choices=[
                ChatCompletionChoice(
                    message=message,
                    stop_reason=stop_reason,
                )
            ],
        )

    @staticmethod
    def from_content(
        model: str,
        content: str | list[Content],
        stop_reason: StopReason = "stop",
        error: str | None = None,
        stop_details: StopDetails | None = None,
    ) -> "ModelOutput":
        """Create ModelOutput from a `str` or `list[Content]`.

        Args:
           model: Model name.
           content: Text content from generation.
           stop_reason: Stop reason for generation.
           error: Error message for a refusal, input context-window rejection, or schema enforcement failure.
           stop_details: Additional detail about the stop reason (e.g. refusal).
        """
        return ModelOutput(
            model=model,
            choices=[
                ChatCompletionChoice(
                    message=ChatMessageAssistant(
                        content=content, model=model, source="generate"
                    ),
                    stop_reason=stop_reason,
                    stop_details=stop_details,
                )
            ],
            error=error,
        )

    @staticmethod
    def for_tool_call(
        model: str,
        tool_name: str,
        tool_arguments: dict[str, Any],
        internal: JsonValue | None = None,
        tool_call_id: str | None = None,
        content: str | None = None,
    ) -> "ModelOutput":
        """
        Returns a ModelOutput for requesting a tool call.

        Args:
            model: model name
            tool_name: The name of the tool.
            internal: The model's internal info for the tool (if any).
            tool_arguments: The arguments passed to the tool.
            tool_call_id: Optional ID for the tool call. Defaults to a random UUID.
            content: Optional content to include in the message. Defaults to "tool call for tool {tool_name}".

        Returns:
            A ModelOutput corresponding to the tool call
        """
        if content is None:
            content = f"tool call for tool {tool_name}"

        if tool_call_id is None:
            tool_call_id = f"for_tool_call_{uuid.uuid4()}"

        return ModelOutput(
            model=model,
            choices=[
                ChatCompletionChoice(
                    message=ChatMessageAssistant(
                        content=content,
                        model=model,
                        source="generate",
                        tool_calls=[
                            ToolCall(
                                id=tool_call_id,
                                function=tool_name,
                                arguments=tool_arguments,
                            )
                        ],
                    ),
                    stop_reason="tool_calls",
                )
            ],
        )


def as_stop_reason(reason: str | None) -> StopReason:
    """Encode common reason strings into standard StopReason."""
    match reason:
        case "stop" | "eos":
            return "stop"
        case "length":
            return "max_tokens"
        case "tool_calls" | "function_call":
            return "tool_calls"
        case "content_filter" | "model_length" | "max_tokens":
            return reason
        case _:
            return "unknown"


def usage_input_tokens(usage: ModelUsage | None) -> int | None:
    """All input tokens of one request's usage: full rate, cache read and cache write."""
    if usage is None:
        return None
    return (
        usage.input_tokens
        + (usage.input_tokens_cache_read or 0)
        + (usage.input_tokens_cache_write or 0)
    )


def sum_usage(*usages: ModelUsage | None) -> ModelUsage | None:
    """Sum the usage of several billed requests, skipping any without usage.

    Returns `None` when no request reported usage.
    """
    reported = [usage for usage in usages if usage is not None]
    if not reported:
        return None
    total = reported[0]
    for usage in reported[1:]:
        total = total + usage
    return total


def output_input_context_tokens(output: ModelOutput) -> int | None:
    """The input's context size: `input_context_tokens`, else the input side of usage."""
    if output.input_context_tokens is not None:
        return output.input_context_tokens
    return usage_input_tokens(output.usage)
