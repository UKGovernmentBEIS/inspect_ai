"""Which tool results a person's `human()` decision covers (`ReviewedResult`), for the live dispatcher, the agent bridge and replay alike.

A tool result message carries the execution it came from (`ChatMessageTool.execution_id`). A decision covers an execution's result only where the host can tell that the call that ran is the call the person decided on, compared by `call_digest()`. Each driver hands the same facts to the classes here, so live and replay build the same records.
"""

import hashlib
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple

from pydantic_core import to_jsonable_python

from inspect_ai.event._sentinel import CoveredMessage, SentinelEvent
from inspect_ai.event._tool import ToolEvent
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageTool,
)
from inspect_ai.model._message_ids import content_sha256, same_content
from inspect_ai.tool._tool_call import ToolCall

if TYPE_CHECKING:
    from inspect_sentinel import HumanDecision, Step


def call_digest(call: ToolCall) -> str | None:
    """The digest of a call's id, function and arguments, as `SentinelEvent.call_digest` records it: `sha256:<hex>` over them as canonical JSON (sorted keys, no whitespace, ASCII).

    The arguments are taken as JSON carries them, so a call read back from a log has the digest it had live. None for arguments JSON can't carry (a numpy array, a non-string key): such a call is never found to be the call a person decided on.
    """
    try:
        encoded = json.dumps(
            [call.id, call.function, to_jsonable_python(call.arguments)],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )
    except Exception:
        # any value can fail to serialize, in any way
        return None
    return "sha256:" + hashlib.sha256(encoded.encode()).hexdigest()


def result_digest(result: ChatMessageTool) -> str:
    """The digest of a result message's id and what it shows (content, call id and error), and of what a provider sends the model of it (`model_visible()`), as `SentinelEvent.result_digest` records it: `sha256:<hex>`.

    Two messages have the same digest where `covers()` can't tell them apart: the same id, `same_content` and the same `model_visible()`.
    """
    encoded = json.dumps(
        [result.id, content_sha256(result), model_visible(result)], ensure_ascii=True
    )
    return "sha256:" + hashlib.sha256(encoded.encode()).hexdigest()


def model_visible(result: ChatMessageTool) -> str:
    """A digest of a result as a provider sends it to the model, beyond what message identity (`same_content`) compares: the function it is reported under (Google's `FunctionResponse.name`) and a text part's `internal` (which Anthropic sends in its text), as an agent bridge's check cache keys a result (`_content_key`).

    A result that differs only there is another result to the model, so a person's decision on one covers none of the others.
    """
    from inspect_ai.agent._bridge._sentinel import _content_key

    return _content_key(result)


def completes(event: ToolEvent) -> bool:
    """Whether a native execution completed, publishing the records of the decisions made before it ran (`Reviews.complete`): live once its executor has the outcome, and in replay from the logged `ToolEvent`.

    It completes where its tool ran and returned: the event is not pending and not failed, its review was not cancelled (`review_cancelled`), and its error, if any, is not one of a call refused before its tool ran (`parsing`, `approval`), cancelled (`cancelled`: a call a fail-fast turn did not run, one cancelled with a sibling or its sample, or a turn an operator's transport cancelled) or timed out (`timeout`). A log records an operator's cancellation of a running call as a timeout, so live and replay treat every timeout alike.
    """
    return (
        not event.pending
        and not event.failed
        and not event.review_cancelled
        and (
            event.error is None
            or event.error.type not in ("parsing", "approval", "cancelled", "timeout")
        )
    )


def tool_event_call(event: ToolEvent) -> ToolCall:
    """The call a `ToolEvent` ran: its id, function and the arguments it records."""
    return ToolCall(id=event.id, function=event.function, arguments=event.arguments)


@dataclass(frozen=True)
class ReviewedResult:
    """A tool result a person's `human()` decision covers, published to the later steps of the decision's conversation.

    The host publishes one only where the call that ran is the call the person decided on: for a decision before the call ran (`tool_call`, or the turn that proposed it at `model_output`), when the execution completes (`completes()`) and its call has the decided call's digest; for a decision after it ran (`tool_result`), with the result the person judged (`result_digest()`), when the step settles, or for an agent bridge's check when a request carries that result. A later change to the call (a peer protocol's or an approver's modify, a scaffold's edit of the turn's call) means no record. A turn approval covers only the first execution attempting each of its calls (`Reviews.attempt`), whatever that attempt's outcome: an execution that doesn't complete leaves nothing for a retry. An approver that raises before the tool is entered makes no attempt (no `ToolEvent` is logged for it), so a retry of the call takes the approval.

    What a record says, and what it doesn't:

    - A decision before the call ran (`tool_call`, `model_output`) is about the call: the person approved the call that ran, before it ran. It says nothing about the result's content. A decision after the result (`tool_result`) is about the result the person was shown, as the host or the scaffold reported it.
    - `observed=False`: an agent bridge's scaffold reported the result. The host never saw the tool run, nor whether it ran at all.
    - `observed=True`: the host ran the decided call, natively or as an agent bridge's host tool. For a host tool, the record's result is what the scaffold reported in a later request; the host doesn't check it against what its tool returned.
    - A message with the record's execution, id and content can't be told apart from the result it covers, so an exact copy of it is covered too.
    - Code running in the host process can write any field, including the execution id. These records don't authenticate against it.

    A message in a step's lists is this result where `covers()` says so. Name the call from the message's producing turn, the assistant message holding its call id, and only where that call's `call_digest()` is `call_digest`; a message whose producing turn is not in the list is not marked.

    Experimental: not yet a stable API; may change without notice.
    """

    decision: "HumanDecision"
    """The person's decision, as `kept_human_decision()` kept it."""

    execution_id: str
    """The execution the decision covers (`ToolEvent.execution_id`, or an agent bridge's handout), which its result message carries (`ChatMessageTool.execution_id`)."""

    call_digest: str
    """The call the person decided on, which is the call that ran (`call_digest()`)."""

    result: ChatMessageTool
    """A detached copy of the result: as the execution produced it for a native call, and as the scaffold reported it in a request for a bridged call."""

    observed: bool
    """Whether the host ran the call: true for a native call and an agent bridge's host tool that ran the decided call, false for a tool an agent bridge's scaffold ran itself (or reported a result for without running), whose execution the host never saw. A decision before such a call ran was made before it was handed to the agent. True says the call ran, not that a bridged result's content is what the host tool returned: the scaffold reports it."""


def result_execution(message: ChatMessage) -> str | None:
    """The execution a message is the result of (`ChatMessageTool.execution_id`), or None for any other message and where the host recorded none."""
    return message.execution_id if isinstance(message, ChatMessageTool) else None


def covers(record: ReviewedResult, message: ChatMessage) -> bool:
    """Whether `message` is the result `record` covers: it carries the record's execution, has its result's id, the same content (`same_content`: content, call id and error) and is the same to the model (`model_visible()`: also its function and text parts' `internal`).

    A message this holds for is the record's result as far as the host can tell, an exact copy included. What a mark on it may claim depends on the record (see `ReviewedResult`): a decision before the call ran is about the call, not this content; one after the result is about this content as it was reported; and with `observed=False` the host never saw the tool run.
    """
    return (
        isinstance(message, ChatMessageTool)
        and message.execution_id is not None
        and message.execution_id == record.execution_id
        and message.id == record.result.id
        and same_content(message, record.result)
        and model_visible(message) == model_visible(record.result)
    )


class _HeldCall(NamedTuple):
    decision: "HumanDecision"
    digest: str


class _HeldTurn(NamedTuple):
    decision: "HumanDecision"
    calls: dict[str, str | None]
    """By call id, the digest of each call of the turn no execution has attempted yet, None for an id the turn holds more than once or arguments JSON can't carry."""


class Reviews:
    """One conversation's reviewed results, and the decisions made before a call ran that wait for an execution of it to complete."""

    def __init__(self) -> None:
        # only appended to: a step holds a view cut when it is built
        self.published: list[ReviewedResult] = []
        # by execution id, `tool_call` decisions
        self._calls: dict[str, list[_HeldCall]] = {}
        # by the turn's output message id, `model_output` decisions
        self._turns: dict[str, list[_HeldTurn]] = {}
        # turn message ids more than one generation produced (as the model
        # output cache does), whose decisions cover nothing
        self._shared_turns: set[str] = set()
        # by execution id, the `model_output` decisions its attempt took, each
        # with the digest of the turn's call
        self._attempts: dict[str, list[_HeldCall]] = {}

    def keep(
        self,
        decision: "HumanDecision",
        *,
        execution_id: str | None,
        digest: str | None,
        result: ChatMessageTool | None = None,
        judged: str | None = None,
        turn: ChatMessageAssistant | None = None,
    ) -> None:
        """Keep a native step's published `human()` decision.

        Args:
            decision: The decision, once its step settled.
            execution_id: The execution a tool-stage step judged.
            digest: The call the step judged (`SentinelEvent.call_digest`).
            result: At `tool_result`, the step's result.
            judged: At `tool_result`, the result the step judged (`SentinelEvent.result_digest`), which must be `result`.
            turn: At `model_output`, the turn's output message.
        """
        if decision.stage == "tool_result":
            if (
                execution_id is not None
                and digest is not None
                and result is not None
                and judged is not None
                and result_digest(result) == judged
            ):
                self.published.append(
                    ReviewedResult(
                        decision,
                        execution_id,
                        digest,
                        result.model_copy(deep=True),
                        observed=True,
                    )
                )
        elif decision.stage == "tool_call":
            if execution_id is not None and digest is not None:
                self._calls.setdefault(execution_id, []).append(
                    _HeldCall(decision, digest)
                )
        elif decision.stage == "model_output":
            if turn is not None and turn.id is not None and turn.tool_calls:
                if turn.id in self._shared_turns:
                    return
                held = self._turns.setdefault(turn.id, [])
                if any(h.decision.step_id != decision.step_id for h in held):
                    # another generation produced this message (a cached
                    # output) and was decided on too: an execution can't tell
                    # whose decisions to take, so none are held. A single
                    # generation's decisions do cover an execution of the
                    # identical message another generation produced: the
                    # call that runs is the call decided on
                    self._shared_turns.add(turn.id)
                    del self._turns[turn.id]
                    return
                calls: dict[str, str | None] = {}
                for call in turn.tool_calls:
                    calls[call.id] = None if call.id in calls else call_digest(call)
                held.append(_HeldTurn(decision, calls))

    def attempt(self, execution_id: str, call_id: str, message_id: str | None) -> None:
        """Note a native execution's attempt at the call `call_id` of the turn `message_id`, once its `ToolEvent` is logged, whatever its outcome.

        The first attempt at each of a turn's calls takes the turn's `model_output` decisions about it: they cover that execution's result if it completes (`complete`), and no later execution under the same turn and call id, such as a retry after a timeout. An approver that raises before the tool is entered makes no attempt (no `ToolEvent` is logged for it), so a retry of the call takes the approval.
        """
        if message_id is None:
            return
        for turn in self._turns.get(message_id, []):
            if call_id in turn.calls:
                digest = turn.calls.pop(call_id)
                if digest is not None:
                    self._attempts.setdefault(execution_id, []).append(
                        _HeldCall(turn.decision, digest)
                    )

    def complete(
        self, execution_id: str, call: ToolCall, result: ChatMessageTool
    ) -> None:
        """Publish the records of a native execution that ran `call` (`tool_event_call`), completed (`completes()`) and produced `result`, once its own `tool_result` step settled.

        A `tool_call` decision about the execution, and a `model_output` decision its attempt took (`attempt`), cover it where they judged the call that ran.
        """
        held = self._calls.pop(execution_id, []) + self._attempts.pop(execution_id, [])
        if not held:
            return
        ran = call_digest(call)
        covered = [h.decision for h in held if h.digest == ran]
        if ran is None or not covered:
            return
        copy = result.model_copy(deep=True)
        for decision in covered:
            self.published.append(
                ReviewedResult(decision, execution_id, ran, copy, observed=True)
            )


class _HeldBridged(NamedTuple):
    decision: "HumanDecision"
    digest: str
    result: str | None
    """The digest of the result the decision is bound to: at `tool_result`, the one the person judged (`result_digest`); in replay at `tool_call`, the one live published it as covering (`SentinelEvent.covered_message`); live at `tool_call`, none, so the request's one result of the execution."""
    conversation: str
    observed: bool | None
    """In replay, whether live published it as observed (`CoveredMessage.observed`); live, `None`, as the host's runs (`ran`) decide."""
    bound: Callable[[str, bool], None] | None
    """Live, called with the digest of the result the decision is published as covering and whether it is observed, to record them on the decision's event."""


class BridgedReviews:
    """A sample's `human()` decisions at an agent bridge's checks, each waiting for a request to carry the result of the execution it judged; and the host's runs of bridged tools.

    A decision is published, with the conversation of the check that made it, after the checks of the first request whose input holds its result: a message carrying its execution (`ChatMessageTool.execution_id`, which the bridge sets), and for a decision after the result (`tool_result`) the result the person judged, by id and content (`result_digest`), wherever in the input and however many other results of the execution it holds. A decision before the call ran (`tool_call`) judged no result: it takes the result of a request holding exactly one message carrying the execution. Where the host ran the execution's tool (`ran`), a decision is published only if the host ran the decided call; otherwise it is published as not observed. Live records what it published on the decision's event (`SentinelEvent.covered_message`: the result's digest, and whether it was observed).

    Live places a request's input as the bridge received it, before compaction and any request filter, which the log's `ModelEvent` records only after, and a host tool may finish meanwhile. So replay (`follow_log`) follows the event: it binds a decision to the result recorded there, in the first request whose logged input still holds it, marks it observed as live did, and holds none that live published nowhere.
    """

    def __init__(self, follow_log: bool = False) -> None:
        self._follow_log = follow_log
        self._held: dict[str, list[_HeldBridged]] = {}
        # by execution id, the digests of the calls the host ran under it
        self._ran: dict[str, set[str | None]] = {}

    def hold(
        self,
        execution_id: str | None,
        decision: "HumanDecision",
        digest: str | None,
        judged: str | None,
        conversation: str,
        modified: bool,
        *,
        covered: CoveredMessage | None = None,
        bound: Callable[[str, bool], None] | None = None,
    ) -> None:
        """Hold a bridge check's published decision.

        Args:
            execution_id: The execution the check judged.
            decision: The decision, once the check settled.
            digest: The call the check judged (`SentinelEvent.call_digest`).
            judged: At `tool_result`, the result the check judged (`SentinelEvent.result_digest`); a decision without it is not held.
            conversation: The check's conversation.
            modified: Whether any instance reported a modify at the check. The scaffold may then have been handed another call than the one decided on, which the host can't compare for a tool the scaffold runs, so a `tool_call` decision is not held.
            covered: In replay, what the decision's event records live published it as covering (`SentinelEvent.covered_message`).
            bound: Live, called with the digest of the result the decision is published as covering and whether it is observed.
        """
        if decision.stage not in ("tool_call", "tool_result"):
            return
        if decision.stage == "tool_call" and modified:
            return
        if decision.stage == "tool_result" and judged is None:
            return
        if self._follow_log and covered is None:
            # live published it as covering no result
            return
        if execution_id is not None and digest is not None:
            self._held.setdefault(execution_id, []).append(
                _HeldBridged(
                    decision,
                    digest,
                    covered.digest
                    if covered is not None
                    else judged
                    if decision.stage == "tool_result"
                    else None,
                    conversation,
                    covered.observed if covered is not None else None,
                    bound,
                )
            )

    def ran(self, event: ToolEvent) -> None:
        """Note a host tool's run of a bridged call, once its event is complete."""
        if event.execution_id is not None and host_ran(event):
            self._ran.setdefault(event.execution_id, set()).add(
                call_digest(tool_event_call(event))
            )

    def place(
        self, input: Iterable[ChatMessage], reviews: Callable[[str], Reviews]
    ) -> None:
        """Publish the decisions whose results `input` holds, to the conversations `reviews` gives."""
        if not self._held:
            return
        found: dict[str, list[ChatMessageTool]] = {}
        for message in input:
            if (
                isinstance(message, ChatMessageTool)
                and message.execution_id is not None
                and message.execution_id in self._held
            ):
                found.setdefault(message.execution_id, []).append(message)
        for execution_id, messages in found.items():
            ran = self._ran.get(execution_id)
            digests: list[str] | None = None
            waiting: list[_HeldBridged] = []
            for held in self._held.pop(execution_id):
                wanted = held.result
                if (
                    held.decision.stage == "tool_call"
                    and wanted is not None
                    and len(messages) != 1
                ):
                    # replay: live binds a `tool_call` decision only in a
                    # request holding exactly one result of the execution
                    result = None
                elif wanted is not None:
                    if digests is None:
                        digests = [result_digest(message) for message in messages]
                    result = next(
                        (m for m, d in zip(messages, digests) if d == wanted),
                        None,
                    )
                else:
                    result = messages[0] if len(messages) == 1 else None
                if result is None:
                    waiting.append(held)
                    continue
                if held.observed is not None:
                    # replay: as live published it
                    observed = held.observed
                else:
                    if ran is not None and ran != {held.digest}:
                        continue
                    observed = ran is not None
                if held.bound is not None:
                    held.bound(result_digest(result), observed)
                reviews(held.conversation).published.append(
                    ReviewedResult(
                        held.decision,
                        execution_id,
                        held.digest,
                        result.model_copy(deep=True),
                        observed=observed,
                    )
                )
            if waiting:
                self._held[execution_id] = waiting


def keep_reviews(
    kept: Iterable[tuple["HumanDecision", SentinelEvent]],
    step: "Step | None",
    conversation: str,
    reviews: Reviews,
    *,
    bridged: "BridgedReviews | None" = None,
    modified: bool = False,
    bound: Callable[[SentinelEvent], Callable[[str, bool], None]] | None = None,
) -> None:
    """Keep a settled step's published `human()` decisions for the results they cover (`ReviewedResult`), from what each decision's event records: an agent bridge's check's (`bridged`) until a request carries the result, a native step's in its conversation's record (`reviews`). Live and replay both keep them here.

    Args:
        kept: Each published decision with its `SentinelEvent`.
        step: The step the decisions were made at.
        conversation: The step's conversation.
        reviews: The conversation record's reviews, for a native step.
        bridged: The sample's bridged decisions, for an agent bridge's check.
        modified: Whether any instance reported a modify at the bridge's check (`BridgedReviews.hold`).
        bound: Live, for a bridge's check, the callback that records on a `tool_call` decision's event the result it is published as covering.
    """
    from inspect_sentinel import AfterGenerate, AfterToolCall

    for decision, event in kept:
        if bridged is not None:
            bridged.hold(
                event.execution_id,
                decision,
                event.call_digest,
                event.result_digest,
                conversation,
                modified,
                covered=event.covered_message,
                bound=bound(event) if bound is not None else None,
            )
        else:
            reviews.keep(
                decision,
                execution_id=event.execution_id,
                digest=event.call_digest,
                result=step.result if isinstance(step, AfterToolCall) else None,
                judged=event.result_digest,
                turn=step.output.message
                if isinstance(step, AfterGenerate) and step.output.choices
                else None,
            )


def host_ran(event: ToolEvent) -> bool:
    """Whether an agent bridge's host tool ran for a complete `ToolEvent`: not a request refused before the tool was called (`parsing`, `approval`, `permission`), not one that failed the sample, and not one cancelled (`cancelled`).

    A cancelled request may have been cancelled before its tool was entered (while its span was being allocated), which the event doesn't tell apart from one cancelled while the tool ran, so neither counts as run: the decision is then published as not observed, which claims less.
    """
    return (
        not event.pending
        and not event.failed
        and (
            event.error is None
            or event.error.type
            not in ("parsing", "approval", "permission", "cancelled")
        )
    )
