from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from copy import copy
from dataclasses import fields
from datetime import datetime
from functools import partial, wraps
from importlib import import_module
from logging import getLogger
from typing import Any, Literal, ParamSpec, TypeVar, cast
from typing import Protocol as TypingProtocol
from weakref import WeakKeyDictionary

from anyio.lowlevel import checkpoint
from inspect_sentinel import (
    AfterGenerate,
    AfterToolCall,
    BeforeGenerate,
    BeforeToolCall,
    Context,
    Decision,
    Escalations,
    EvalContext,
    Failed,
    HostResponse,
    HumanAnswer,
    HumanDecision,
    Observation,
    Report,
    Reported,
    Step,
    Truncation,
)
from inspect_sentinel._integration import (
    HostContext,
    HostEndpoints,
    kept_human_decision,
    run_sentinel,
    supersedes,
    watched_stages,
)

from inspect_ai._util.exception import TerminateSampleError
from inspect_ai._util.logger import warn_once
from inspect_ai._util.registry import registry_info, registry_lookup
from inspect_ai.approval._human.approver import human_approver
from inspect_ai.event._model import ModelEvent
from inspect_ai.event._sentinel import (
    CoveredMessage,
    SentinelAction,
    SentinelEvent,
    SentinelFetch,
    SentinelStatus,
    SentinelSuspicion,
)
from inspect_ai.event._tool import ToolEvent
from inspect_ai.log._samples import sample_active
from inspect_ai.log._transcript import (
    Transcript,
    TranscriptHistoryUnavailableError,
    transcript,
)
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageTool,
)
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._model import (
    Model,
    active_model,
    get_model,
    model_roles,
    suspend_model_event_sink,
)
from inspect_ai.model._model_info import get_model_input_budget
from inspect_ai.model._model_output import ModelOutput
from inspect_ai.scorer._metric import Reference
from inspect_ai.solver._task_state import sample_state
from inspect_ai.tool._tool import ToolApprovalError, ToolResult
from inspect_ai.tool._tool_call import (
    ToolCall,
    ToolCallView,
    ToolCallViewer,
    ToolCallViewError,
    resolve_tool_call_view,
)
from inspect_ai.tool._tool_choice import ToolChoice
from inspect_ai.tool._tool_info import ToolInfo
from inspect_ai.util._limit import suspend_limits
from inspect_ai.util._span import span
from inspect_ai.util._store import store

from ._agent_state import agent_messages
from ._config import SENTINEL_MIN_VERSION, SentinelRoot
from ._context import (
    SentinelFailure,
    active_sentinel,
    active_sentinel_endpoints,
    active_task_description,
    active_task_metadata,
    fail_sample,
)
from ._conversation import current_conversation
from ._person import (
    ask_about_request,
    ask_about_turn,
    chosen_decision,
    escalation_lines,
    human_view,
    offered_choices,
    person_answered,
)
from ._provenance import (
    BridgedReviews,
    Reviews,
    call_digest,
    keep_reviews,
    result_digest,
)
from ._scope import BRIDGE_CHECK_SPAN, sentinel_scope
from ._stats import sample_tally
from ._steps import (
    ConversationRecord,
    Producer,
    after_generate,
    after_tool_call,
    before_generate,
    before_tool_call,
    not_sent_before,
    produced_by,
    producer_of,
    step_stage,
)

logger = getLogger(__name__)

_UPGRADE = f"inspect_ai requires inspect_sentinel {SENTINEL_MIN_VERSION} or later: pip install --upgrade inspect-sentinel"

_Kind = Literal["observation", "decision"]

_P = ParamSpec("_P")
_T = TypeVar("_T")


def _fails_the_sample(
    *, tool_stage: bool, result_stage: bool = False
) -> Callable[[Callable[_P, Awaitable[_T]]], Callable[_P, Awaitable[_T]]]:
    """Make a `SentinelFailure` leaving a stage's dispatch fail the sample (`fail_sample`).

    Once the sample has failed, a stage is refused (`_refuse_once_failed`),
    before its monitors run and again after they return, so a check that was
    running when another step failed the sample doesn't authorise its step.
    A result stage is refused only after its monitors return: its step has
    already run (a provider request or a tool that was shielded from the
    sample's cancellation), so the monitors see its result as the log
    records it.

    A failure raised straight to the agent's code (from a generate stage
    through `Model.generate()`, or from a tool stage through a bridge,
    `bridge=True`) is raised only after a cancellation checkpoint, so
    unshielded code that catches it can't start another step first. Any other
    tool stage's failure is raised as it is: `execute_tools()` records it, and
    its own awaits deliver the cancellation.

    Args:
        tool_stage: The stage is a tool stage, which takes `bridge`.
        result_stage: The stage checks the result of a step that has run.
    """

    def decorate(stage: Callable[_P, Awaitable[_T]]) -> Callable[_P, Awaitable[_T]]:
        @wraps(stage)
        async def dispatch(*args: _P.args, **kwargs: _P.kwargs) -> _T:
            if not result_stage:
                await _refuse_once_failed(checked=False)
            try:
                result = await stage(*args, **kwargs)
            except SentinelFailure as ex:
                fail_sample(ex)
                if not tool_stage or kwargs.get("bridge", False):
                    await checkpoint()
                raise
            await _refuse_once_failed(checked=True)
            return result

        return dispatch

    return decorate


async def _refuse_once_failed(*, checked: bool) -> None:
    """Refuse a stage once the sample has failed (`fail_sample`).

    The sample's cancellation is let through first. Where it can't be, in a
    shielded scope, the stage is refused with the sample's failure, without
    running monitors or recording another failure. Nothing is awaited until a
    failure is kept.

    Only the solve is refused, from the attempt's start to its end. What the
    sample runs before it (init hooks) and after it (scoring and end hooks,
    task cleanup), or when it never starts, is checked as for a sample with
    no failure: that work releases what the sample holds.

    Args:
        checked: The stage's monitors ran before this refusal. A stage refused
            before they ran is marked (`SentinelFailure.refused`), so its call
            is not logged as a checked one.
    """
    active = sample_active()
    if active is None or active.started is None or active.solve_has_ended:
        return
    failure = active.sentinel_failure
    if isinstance(failure, SentinelFailure):
        await checkpoint()
        raise SentinelFailure(failure.error, refused=not checked) from failure.error


@_fails_the_sample(tool_stage=True)
async def sentinel_before_tool_call(
    message: str,
    message_id: str | None,
    call: ToolCall,
    viewer: ToolCallViewer | None,
    history: list[ChatMessage] | None,
    producer: ModelEvent | None = None,
    *,
    assistant_message: ChatMessageAssistant | None = None,
    bridge: bool = False,
    execution_id: str | None = None,
) -> Decision | None:
    """Run the sentinel before a tool call runs.

    `producer` is the model call that produced `call`, if the caller knows it (an agent bridge); otherwise it is found in `history`. `assistant_message` is the message that made the call, if it is not `producer`'s output message (a bridge that handed the call over under a fresh id): the caller's own copy, which it doesn't change after.
    """
    if not _watches(BeforeToolCall):
        return None
    _require_message_id()
    try:
        view = resolve_tool_call_view(call, viewer, reject_on_error=True)
    except ToolCallViewError as ex:
        raise ToolApprovalError(str(ex)) from ex
    produced = _producer(call, history, producer, assistant_message)
    conversation = current_conversation()
    step = before_tool_call(
        conversation=conversation,
        message=message,
        message_id=_message_id(message_id),
        call=call,
        view=view,
        producer=produced,
        agent_messages=agent_messages(conversation),
        record=_record(conversation),
    )
    return await _run(step, call.id, bridge=bridge, execution_id=execution_id)


def apply_sentinel_decision(decision: Decision | None, call: ToolCall) -> ToolCall:
    if decision is None:
        return call
    if decision.action == "reject":
        raise ToolApprovalError(decision.message)
    elif decision.action == "terminate":
        raise TerminateSampleError(
            decision.explanation or "Sentinel requested termination."
        )
    elif decision.action == "modify":
        if decision.modified is None:
            failure = SentinelFailure(
                RuntimeError("A sentinel modify decision has no modified call.")
            )
            fail_sample(failure)
            raise failure
        return decision.modified
    return call


@_fails_the_sample(tool_stage=True, result_stage=True)
async def sentinel_after_tool_call(
    message: str,
    message_id: str | None,
    call: ToolCall,
    result: ChatMessageTool,
    output: ToolResult,
    truncated: tuple[int, int] | Literal[False] | None,
    viewer: ToolCallViewer | None,
    history: list[ChatMessage] | None,
    producer: ModelEvent | None = None,
    *,
    assistant_message: ChatMessageAssistant | None = None,
    reject_on_viewer_error: bool = False,
    bridge: bool = False,
    execution_id: str | None = None,
    view: ToolCallView | None = None,
) -> None:
    """Run the sentinel after a tool call ran, before the model sees its result.

    `producer` and `assistant_message` are as for `sentinel_before_tool_call`.

    `view` is the call's view, if already rendered with `viewer` (a bridge
    renders it to tell the step apart from those already checked); otherwise
    it is rendered here.
    """
    if not _watches(AfterToolCall):
        return
    _require_message_id()
    produced = _producer(call, history, producer, assistant_message)
    conversation = current_conversation()
    step = after_tool_call(
        conversation=conversation,
        message=message,
        message_id=_message_id(message_id),
        call=call,
        view=view
        if view is not None
        else resolve_tool_call_view(
            call, viewer, reject_on_error=reject_on_viewer_error
        ),
        result=result,
        output=output,
        # None when the host cannot tell (a scaffold-run tool under a bridge)
        truncated=Truncation(*truncated) if truncated else truncated,
        producer=produced,
        agent_messages=agent_messages(conversation),
        record=_record(conversation),
    )
    decision = await _run(step, call.id, bridge=bridge, execution_id=execution_id)
    if decision is not None and decision.action == "terminate":
        raise TerminateSampleError(
            decision.explanation or "Sentinel requested termination."
        )


@_fails_the_sample(tool_stage=False)
async def sentinel_before_generate(
    *,
    generate_id: str,
    model: str,
    input: list[ChatMessage],
    tools: list[ToolInfo],
    tool_choice: ToolChoice,
    config: GenerateConfig,
) -> BeforeGenerate | None:
    """Run the sentinel before one of the agent's generates.

    Args:
        generate_id: The generate's id, the `uuid` its first `ModelEvent` is created with: the step id of both generate stages.
        model: The model's name.
        input: The input as prepared for the model.
        tools: The tools as prepared for the model.
        tool_choice: The tool choice as prepared for the model.
        config: The generate config.

    Returns:
        The step, for `sentinel_after_generate`, or None when nothing in the sentinel watches either generate stage.

    Raises:
        TerminateSampleError: The sentinel requested termination.
        SentinelFailure: A monitor or protocol failed.
    """
    root = active_sentinel()
    if root is None or not (watched_stages(root) & {BeforeGenerate, AfterGenerate}):
        return None
    conversation = current_conversation()
    step = before_generate(
        model=model,
        conversation=conversation,
        input=input,
        tools=tools,
        tool_choice=tool_choice,
        config=config,
        agent_messages=agent_messages(conversation),
        record=_record(conversation),
    )
    await _run_generate(step, generate_id)
    return step


@_fails_the_sample(tool_stage=False, result_stage=True)
async def sentinel_after_generate(
    before: BeforeGenerate, output: ModelOutput, generate_id: str
) -> None:
    """Run the sentinel after one of the agent's generates, before its output reaches the agent.

    Raises:
        TerminateSampleError: The sentinel requested termination.
        SentinelFailure: A monitor or protocol failed.
    """
    step = after_generate(
        model=before.model,
        conversation=before.conversation,
        input=before.input,
        tools=before.tools,
        tool_choice=before.tool_choice,
        config=before.config,
        output=output,
        agent_messages=agent_messages(before.conversation),
        record=_record(before.conversation),
    )
    await _run_generate(step, generate_id)


async def _run_generate(step: BeforeGenerate | AfterGenerate, step_id: str) -> None:
    decision = await _run(step, step_id)
    if decision is not None and decision.action == "terminate":
        raise TerminateSampleError(
            decision.explanation or "Sentinel requested termination."
        )


def _watches(stage: type[Step]) -> bool:
    root = active_sentinel()
    return root is not None and stage in watched_stages(root)


def watches_tool_results() -> bool:
    return _watches(AfterToolCall)


async def _run(
    step: Step,
    step_id: str,
    *,
    bridge: bool = False,
    execution_id: str | None = None,
) -> Decision | None:
    root = active_sentinel()
    if root is None or type(step) not in watched_stages(root):
        return None
    recorder = _Recorder(step_id, execution_id)
    tally = sample_tally()
    counted = tally.step(step_stage(step)) if tally is not None else None
    try:
        try:
            async with span(
                name=BRIDGE_CHECK_SPAN if bridge else "sentinel", type="sentinel"
            ):
                try:
                    with (
                        suspend_limits(),
                        sentinel_scope("sentinel", final=True),
                        suspend_model_event_sink(),
                        _watching_channels(),
                    ):
                        decision = await run_sentinel(
                            root, _host_context(recorder), step
                        )
                except Exception as ex:
                    recorder.raised(root, step, ex)
                    raise
        except TimeoutError as ex:
            # the sample runner treats a bare TimeoutError as benign
            raise RuntimeError(
                f"A sentinel timed out at the {step_stage(step)} stage: {ex}"
            ) from ex
    except Exception as ex:
        if counted is not None:
            counted.unjudged("error")
        raise SentinelFailure(ex) from ex
    except BaseException:
        # cancelled before the sentinel decided
        if counted is not None:
            counted.cancelled()
        raise
    if recorder.kept:
        record = _record(step.conversation)
        record.publish([decision for decision, _ in recorder.kept])
        keep_reviews(
            recorder.kept,
            step,
            step.conversation,
            record.reviews,
            bridged=bridged_reviews() if bridge else None,
            modified=recorder.modified,
            bound=_covered_recorder,
        )
    if decision is not None and decision.action == "escalate":
        if counted is not None:
            counted.unjudged("error")
        raise SentinelFailure(
            RuntimeError(
                f"inspect_sentinel returned an escalate at the {step_stage(step)} stage, "
                f"which it should have turned into a terminate. {_UPGRADE}"
            )
        )
    if counted is not None:
        counted.judged(decision.action if decision is not None else None)
    return decision


def _covered_recorder(event: SentinelEvent) -> Callable[[str, bool], None]:
    """The callback that records on a bridged `tool_call` decision's event the result it was published as covering (`_record_covered`)."""
    return partial(_record_covered, event)


def _record_covered(event: SentinelEvent, digest: str, observed: bool) -> None:
    """Record on a bridged decision's event the result it was published as covering and whether it was observed, for replay (`SentinelEvent.covered_message`)."""
    event.covered_message = CoveredMessage(digest=digest, observed=observed)
    transcript()._event_updated(event)


def sentinel_tool_attempted(
    execution_id: str, call_id: str, message_id: str | None
) -> None:
    """Note a native execution's attempt at a call once its `ToolEvent` is logged, whatever its outcome (`Reviews.attempt`): the first attempt at a turn's call takes the turn's approval of it. An approver that raises before the tool is entered makes no attempt (no `ToolEvent` is logged for it), so a retry of the call takes the approval.

    Args:
        execution_id: The execution (`ToolEvent.execution_id`).
        call_id: The call's id (`ToolEvent.id`).
        message_id: The id of the assistant message whose call it is (`ToolEvent.call_message_id`).
    """
    _record(current_conversation()).reviews.attempt(execution_id, call_id, message_id)


def sentinel_tool_completed(
    execution_id: str, call: ToolCall, result: ChatMessageTool
) -> None:
    """Publish the results a native execution's earlier `human()` decisions cover, once it completed and its `tool_result` step settled (`Reviews.complete`).

    Args:
        execution_id: The execution (`ToolEvent.execution_id`).
        call: The call that ran, as its `ToolEvent` records it (`tool_event_call`).
        result: The result message the execution produced.
    """
    _record(current_conversation()).reviews.complete(execution_id, call, result)


def bridged_reviews() -> BridgedReviews:
    """The current sample's `BridgedReviews`."""
    reviews = _bridged.get(transcript())
    if reviews is None:
        reviews = _bridged[transcript()] = BridgedReviews()
    return reviews


def note_host_run(event: ToolEvent) -> None:
    """Note a sandbox agent bridge's complete host tool event (`BridgedReviews.ran`)."""
    bridged_reviews().ran(event)


def place_bridged_reviews(input: Sequence[ChatMessage]) -> None:
    """Publish the bridged `human()` decisions whose results a request's input carries, after the request's checks (`BridgedReviews.place`)."""
    bridged_reviews().place(input, _conversation_reviews)


def _conversation_reviews(conversation: str) -> Reviews:
    return _record(conversation).reviews


# each sample's bridged decisions awaiting their results
_bridged: "WeakKeyDictionary[Transcript, BridgedReviews]" = WeakKeyDictionary()


def _host_context(recorder: "_Recorder") -> HostContext:
    return HostContext(
        host=_HostNative(_eval_context(), active_sentinel_endpoints()),
        recorder=recorder,
        store=store(),
    )


def _eval_context() -> EvalContext | None:
    active = sample_active()
    state = sample_state()
    if active is None or state is None:
        return None
    return EvalContext(
        task=active.task,
        task_description=active_task_description(),
        sample_id=state.sample_id,
        epoch=state.epoch,
        sample_description=active.sample.description,
        sample_input=state.input,
        metadata={**active_task_metadata(), **state.metadata},
    )


def record_agent_turn(input: list[ChatMessage], model: str) -> None:
    _record(current_conversation()).record(input, model)


def _record(conversation: str) -> ConversationRecord:
    records = _records.setdefault(transcript(), {})
    record = records.get(conversation)
    if record is None:
        record = records[conversation] = ConversationRecord()
    return record


# each conversation's record, per sample
_records: "WeakKeyDictionary[Transcript, dict[str, ConversationRecord]]" = (
    WeakKeyDictionary()
)


def _require_message_id() -> None:
    if "message_id" not in {f.name for f in fields(BeforeToolCall)}:
        raise SentinelFailure(
            RuntimeError(
                f"The installed inspect_sentinel predates the tool steps' message_id. {_UPGRADE}"
            )
        )


def _message_id(message_id: str | None) -> str:
    # every message is given an id when built; only one read back from a
    # log that recorded none lacks it
    assert message_id is not None, (
        "The assistant message that made a tool call has no id."
    )
    return message_id


def _assistant_index(call: ToolCall, history: list[ChatMessage]) -> int | None:
    for index in range(len(history) - 1, -1, -1):
        message = history[index]
        if isinstance(message, ChatMessageAssistant) and any(
            tool_call.id == call.id for tool_call in message.tool_calls or []
        ):
            return index
    return None


def _producer(
    call: ToolCall,
    history: list[ChatMessage] | None,
    producer: ModelEvent | None,
    assistant_message: ChatMessageAssistant | None,
) -> Producer | None:
    """What a tool step reads of the model call that produced `call`: `producer`, else the one found in `history`.

    Only a model call whose message (`assistant_message`, else its output message) holds `call` counts. A call the scaffold added to the model's message is not the model's, which is also how replay decides.
    """
    if producer is not None:
        produced = producer_of(producer, assistant_message)
    elif history is not None:
        produced = _found_producer(call, history)
    else:
        return None
    if produced is None or not any(
        proposed.id == call.id for proposed in produced.message.tool_calls or []
    ):
        return None
    return produced


def _found_producer(call: ToolCall, history: list[ChatMessage]) -> Producer | None:
    """What a tool step reads of the model call that produced `call`.

    A call of the message whose calls the current `execute_tools()` runs gets that turn's producer (`tool_turn`), without a search of `history`, which a tool may have added to. Any other call gets the producer of the message in `history` holding it.
    """
    turn = _tool_turn.get()
    if turn is not None and call.id in turn.call_ids:
        return turn.producer()
    message_id = _assistant_message_id(call, history)
    return producer_of(_message_event(message_id)) if message_id is not None else None


def _producing_event(call: ToolCall, history: list[ChatMessage]) -> ModelEvent | None:
    """The model call that produced the message in `history` holding `call`."""
    message_id = _assistant_message_id(call, history)
    return _message_event(message_id) if message_id is not None else None


def _assistant_message_id(call: ToolCall, history: list[ChatMessage]) -> str | None:
    """The id of the message in `history` holding `call`."""
    index = _assistant_index(call, history)
    return history[index].id if index is not None else None


def _message_event(message_id: str) -> ModelEvent | None:
    """The latest model call that produced the message `message_id`."""
    try:
        return transcript().history.find_last(produced_by(message_id))
    except TranscriptHistoryUnavailableError:
        return None
    except Exception as ex:
        raise SentinelFailure(ex) from ex


class _ToolTurn:
    """The message whose calls one `execute_tools()` call runs, and the model call that produced it."""

    def __init__(self, message: ChatMessageAssistant | None) -> None:
        self.message_id = message.id if message is not None else None
        # the calls execute_tools() runs, as the message held them when it started
        self.call_ids = frozenset(
            call.id
            for call in (message.tool_calls if message is not None else None) or []
        )
        self._producer: Producer | None = None
        self._found = False

    def producer(self) -> Producer | None:
        """The model call that produced the message, found once per turn."""
        if not self._found:
            if self.message_id is not None:
                self._producer = producer_of(_message_event(self.message_id))
            self._found = True
        return self._producer


_tool_turn: ContextVar[_ToolTurn | None] = ContextVar("_tool_turn", default=None)


@contextmanager
def tool_turn(messages: Sequence[ChatMessage]) -> Iterator[None]:
    """Bind the tool steps of one `execute_tools()` call to the message whose calls it runs (the last of `messages`) and to its producer (`_found_producer`).

    The producer is found before any call runs, so a model call a tool makes during the turn can't be taken for it, even one that produces the same message id (a reused output). A message a tool adds to the history can't be either, even one holding a call with the same id. The steps also share one object where a bounded transcript evicts the model call while they run, when each lookup would read back a new copy.
    """
    message = messages[-1] if messages else None
    turn = _ToolTurn(
        message
        if isinstance(message, ChatMessageAssistant) and message.tool_calls
        else None
    )
    if turn.call_ids and (_watches(BeforeToolCall) or _watches(AfterToolCall)):
        try:
            turn.producer()
        except SentinelFailure:
            # the turn's first step looks again, and fails its call as any step does
            pass
    token = _tool_turn.set(turn)
    try:
        yield
    finally:
        _tool_turn.reset(token)


class _HostNative:
    def __init__(
        self, eval: EvalContext | None, endpoints: HostEndpoints | None = None
    ) -> None:
        self.eval = eval
        self._endpoints = endpoints

    def _resolve(self, model: str | None, role: str | None) -> Model:
        """Resolve the model a host call names, the way `generate` does.

        A `model` name without a `role` runs as its own model under the
        'sentinel' role; otherwise the role (default 'monitor') resolves,
        falling back to the agent's own model when no role is configured.
        """
        if isinstance(cast(object, model), Model):
            raise TypeError(
                "A host model argument must be a model name, not a Model. "
                "Configure the Model for a role with Task(model_roles={'<role>': model}) "
                "or --model-role, and pass role='<role>'."
            )
        if model == "":
            raise ValueError(
                "A host model argument must be a model name, not an empty string. "
                "Pass None to use a role."
            )
        if role == "":
            raise ValueError(
                "A host role argument must be a model role, not an empty string. "
                "Pass None for the 'monitor' role."
            )
        if model is not None and role is None:
            resolved = copy(get_model(model))
            resolved._set_role("sentinel")
            return resolved
        role = role or "monitor"
        if model is None and role not in model_roles():
            warn_once(
                logger,
                f"No model is configured for the sentinel role '{role}', so monitor calls use the agent's own model. "
                f"Set one with Task(model_roles={{'{role}': ...}}) or --model-role {role}=<model>.",
            )
        return get_model(model, role=role, default=active_model())

    async def generate(
        self,
        input: str | list[ChatMessage],
        *,
        model: str | None = None,
        role: str | None = None,
        tools: list[ToolInfo] | None = None,
        tool_choice: ToolChoice | None = None,
        config: GenerateConfig | None = None,
    ) -> ModelOutput:
        return await self._resolve(model, role).generate(
            input,
            tools=tools or [],
            tool_choice=tool_choice,
            config=config or GenerateConfig(),
        )

    async def input_budget(
        self,
        *,
        model: str | None = None,
        role: str | None = None,
        config: GenerateConfig | None = None,
    ) -> int:
        return get_model_input_budget(self._resolve(model, role), config)

    async def count_tokens(
        self,
        input: str | list[ChatMessage],
        *,
        model: str | None = None,
        role: str | None = None,
        config: GenerateConfig | None = None,
    ) -> int:
        return await self._resolve(model, role).count_tokens(input, config)

    async def fetch(
        self,
        endpoint: str,
        *,
        method: str = "POST",
        json: Any = None,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> HostResponse:
        # a task without endpoints fetches from none, so the call fails as
        # `unknown_endpoint`
        endpoints = self._endpoints if self._endpoints is not None else HostEndpoints()
        return await endpoints.fetch(
            endpoint,
            method=method,
            json=json,
            params=params,
            headers=headers,
            timeout=timeout,
        )

    async def ask_human(
        self,
        step: Step,
        escalations: Escalations,
        choices: Sequence[str],
    ) -> HumanAnswer:
        if "modify" in choices:
            raise NotImplementedError(
                "human() cannot offer 'modify' in inspect_ai, since its human "
                "approval surfaces cannot edit a tool call yet."
            )
        if isinstance(step, BeforeGenerate | AfterGenerate) and "reject" in choices:
            raise ValueError(
                f"human() cannot offer 'reject' at the {step_stage(step)} stage, "
                "where a generate can only proceed or be terminated."
            )
        offered = offered_choices(choices)
        # the approval surfaces are given the conversation; a step with no
        # agent's list gives what the model saw instead, and nothing when that
        # is unknown too
        if step.agent_messages is not None:
            conversation = step.agent_messages
        elif step.input is not None:
            conversation = step.input
        else:
            conversation = []
        approve = human_approver(choices=offered)
        async with _asking() as question:
            if isinstance(step, BeforeGenerate):
                approval = await ask_about_request(
                    approve,
                    step.model,
                    len(step.input),
                    # by this host's record of what the model was sent:
                    # `step.history` is what the conversation has sent any model
                    not_sent_before(
                        step.input, _record(step.conversation).sent_to(step.model)
                    ),
                    [tool.name for tool in step.tools],
                    step.tool_choice,
                    [(e.name, e.report.explanation) for e in escalations],
                    offered,
                    list(conversation),
                )
            elif isinstance(step, AfterGenerate):
                approval = await ask_about_turn(
                    approve,
                    step.output.message if step.output.choices else None,
                    [(e.name, e.report.explanation) for e in escalations],
                    offered,
                    list(conversation),
                )
            else:
                approval = await approve(
                    step.message,
                    step.call,
                    _human_view(step, escalations),
                    list(conversation),
                )
            question.answered = person_answered(approval, offered)
        decision, reason = chosen_decision(approval, offered)
        return HumanAnswer(decision=decision, reason=reason)


def _human_view(
    step: BeforeToolCall | AfterToolCall, escalations: Escalations
) -> ToolCallView:
    return human_view(
        step.view,
        _escalation_lines(escalations) if escalations else None,
        step.result if isinstance(step, AfterToolCall) else None,
    )


def _escalation_lines(escalations: Escalations) -> str:
    return escalation_lines((e.name, e.report.explanation) for e in escalations)


class _Question:
    """A question `human()` asks a person."""

    def __init__(self) -> None:
        # whether the person chose; a surface can answer for one who didn't
        self.answered = True


@asynccontextmanager
async def _asking() -> AsyncIterator[_Question]:
    """Count a question `human()` asks a person while the block runs.

    The question is answered where the block returns and leaves `answered` set, and cancelled where it doesn't: the block raised, or was cancelled, or the surface answered for a person who didn't choose.
    """
    tally = sample_tally()
    reviews = tally.human_reviews if tally is not None else None
    if reviews is not None:
        reviews.total += 1
    question = _Question()
    try:
        yield question
    except BaseException:
        question.answered = False
        raise
    finally:
        if reviews is not None:
            if question.answered:
                reviews.answered += 1
            else:
                reviews.cancelled += 1


@contextmanager
def _watching_channels() -> Iterator[None]:
    """Count the questions `human()` asks through a channel, which never reach `Host.ask_human`."""
    # exported after inspect_sentinel 0.4.0; without it a question asked
    # through a channel is not counted
    watching_channels = getattr(
        import_module("inspect_sentinel._integration"), "watching_channels", None
    )
    if watching_channels is None:
        yield
        return

    @asynccontextmanager
    async def wait() -> AsyncIterator[None]:
        async with _asking():
            yield

    with watching_channels(wait):
        yield


class _Fetched(TypingProtocol):
    """A call the function made through `Host.fetch` (inspect_sentinel's `Fetched`)."""

    @property
    def endpoint(self) -> str: ...

    @property
    def method(self) -> str: ...

    @property
    def status(self) -> int | None: ...

    @property
    def error(self) -> str | None: ...

    @property
    def attempts(self) -> int: ...

    @property
    def time(self) -> float: ...


class _Times(TypingProtocol):
    """When the function a record is about ran, as inspect_sentinel's runner measures it (its `FunctionTimes`)."""

    @property
    def timestamp(self) -> datetime: ...

    @property
    def completed(self) -> datetime: ...

    @property
    def working_time(self) -> float: ...

    @property
    def fetches(self) -> Sequence[_Fetched]: ...


def _timing(times: _Times | None) -> dict[str, Any]:
    # an inspect_sentinel whose runner doesn't time the functions passes no
    # times, and the event is stamped when it is written
    if times is None:
        return {}
    return {
        "timestamp": times.timestamp,
        "completed": times.completed,
        "working_time": times.working_time,
        "fetches": [
            SentinelFetch(
                endpoint=fetched.endpoint,
                method=fetched.method,
                status=fetched.status,
                error=fetched.error,
                attempts=fetched.attempts,
                time=fetched.time,
            )
            for fetched in times.fetches
        ]
        or None,
    }


class _Recorder:
    # asks inspect_sentinel's runner to pass each record's `times` (its
    # `TimedRecorder`); a runner that doesn't know of it passes none
    takes_times = True

    def __init__(
        self,
        step_id: str,
        execution_id: str | None = None,
    ) -> None:
        self._step_id = step_id
        # the execution a tool-stage step judged (`SentinelEvent.execution_id`)
        self.execution_id = execution_id
        # this step's human() decisions, published once it settles, each with
        # its event, which records what it judged (`call_digest`,
        # `result_digest`) and, for an agent bridge's `tool_call` decision,
        # the result it is published as covering (`covered_message`)
        self.kept: list[tuple[HumanDecision, SentinelEvent]] = []
        # whether any instance reported a modify
        self.modified = False

    def record(
        self,
        context: Context,
        factory: str,
        step: Step,
        reported: Reported[Report],
        *,
        times: "_Times | None" = None,
    ) -> None:
        report = reported.report
        if isinstance(report, Observation):
            self._emit(
                context,
                factory,
                step,
                "observation",
                "reported",
                function=reported.function,
                suspicion=report.suspicion,
                explanation=report.explanation,
                references=report.references,
                metadata=report.metadata,
                times=times,
            )
            return
        if report.action == "modify":
            self.modified = True
        kept = kept_human_decision(factory, step, self._step_id, reported)
        digest = (
            call_digest(step.call)
            if kept is not None and isinstance(step, BeforeToolCall | AfterToolCall)
            else None
        )
        judged = (
            result_digest(step.result)
            if kept is not None and isinstance(step, AfterToolCall)
            else None
        )
        event = self._emit_decision(
            context,
            factory,
            step,
            "reported",
            reported.function,
            report,
            times,
            call_digest=digest,
            result_digest=judged,
        )
        if kept is not None:
            self.kept.append((kept, event))

    def failed(
        self,
        context: Context,
        factory: str,
        step: Step,
        failed: Failed,
        *,
        times: "_Times | None" = None,
    ) -> None:
        self._emit(
            context,
            factory,
            step,
            "observation",
            "error",
            function=failed.function,
            error=f"{type(failed.error).__name__}: {failed.error}",
            times=times,
        )

    def raised(self, root: SentinelRoot, step: Step, error: Exception) -> None:
        # the step's invocation failed, so its human() decisions are not
        # published; replay reads this event to withhold them too
        transcript()._event(
            SentinelEvent(
                factory=registry_info(root).name,
                path="",
                function=root.__name__,
                step_id=self._step_id,
                execution_id=self.execution_id,
                conversation=step.conversation,
                stage=step_stage(step),
                kind="observation",
                status="error",
                error=f"{type(error).__name__}: {error}",
            )
        )

    def cancelled(
        self,
        context: Context,
        factory: str,
        step: Step,
        name: str,
        *,
        times: "_Times | None" = None,
    ) -> None:
        self._emit(
            context, factory, step, _factory_kind(factory), "cancelled", times=times
        )

    def bypassed(
        self,
        context: Context,
        factory: str,
        step: Step,
        name: str,
        *,
        times: "_Times | None" = None,
    ) -> None:
        self._emit(context, factory, step, "decision", "bypassed", times=times)

    def abstained(
        self,
        context: Context,
        factory: str,
        step: Step,
        name: str,
        function: str,
        *,
        times: "_Times | None" = None,
    ) -> None:
        # inspect_sentinel's runner calls this (its `AbstainedRecorder`) for a
        # function that returned None after calling `Host.fetch`, so the calls
        # are recorded with it. The event names no function: an Inspect from
        # before this status refuses a function on a status it does not know.
        # That Inspect reads the log, but replays a root's abstained event as
        # a step whose judging didn't finish
        self._emit(
            context, factory, step, _factory_kind(factory), "abstained", times=times
        )

    def superseded(
        self,
        context: Context,
        factory: str,
        step: Step,
        reported: Reported[Decision],
        *,
        times: "_Times | None" = None,
    ) -> None:
        self._emit_decision(
            context,
            factory,
            step,
            "superseded",
            reported.function,
            reported.report,
            times,
        )
        self.kept = [
            (k, e) for k, e in self.kept if not supersedes(context.path, reported, k)
        ]

    def _emit_decision(
        self,
        context: Context,
        factory: str,
        step: Step,
        status: SentinelStatus,
        function: str,
        decision: Decision,
        times: "_Times | None" = None,
        call_digest: str | None = None,
        result_digest: str | None = None,
    ) -> SentinelEvent:
        return self._emit(
            context,
            factory,
            step,
            "decision",
            status,
            function=function,
            call_digest=call_digest,
            result_digest=result_digest,
            action=decision.action,
            audit=decision.audit,
            message=decision.message,
            explanation=decision.explanation,
            references=decision.references,
            metadata=decision.metadata,
            modified=decision.modified,
            times=times,
        )

    def _emit(
        self,
        context: Context,
        factory: str,
        step: Step,
        kind: _Kind,
        status: SentinelStatus,
        *,
        function: str | None = None,
        suspicion: SentinelSuspicion | None = None,
        action: SentinelAction | None = None,
        audit: bool = False,
        message: str | None = None,
        explanation: str | None = None,
        references: Sequence[Reference] = (),
        metadata: dict[str, Any] | None = None,
        modified: ToolCall | None = None,
        error: str | None = None,
        times: "_Times | None" = None,
        call_digest: str | None = None,
        result_digest: str | None = None,
    ) -> SentinelEvent:
        event = SentinelEvent(
            factory=factory,
            path=context.path,
            function=function,
            step_id=self._step_id,
            execution_id=self.execution_id,
            call_digest=call_digest,
            result_digest=result_digest,
            conversation=step.conversation,
            stage=step_stage(step),
            kind=kind,
            status=status,
            suspicion=suspicion,
            action=action,
            audit=audit,
            message=message,
            explanation=explanation,
            references=list(references),
            metadata=metadata,
            modified=modified,
            error=error,
            **_timing(times),
        )
        transcript()._event(event)
        return event


def _factory_kind(factory: str) -> _Kind:
    if registry_lookup("protocol", factory) is not None:
        return "decision"
    return "observation"
