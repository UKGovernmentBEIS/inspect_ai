"""The sidecar's reports in Inspect's transcript, as `SentinelEvent`s like an in-process sentinel's."""

from datetime import datetime, timedelta, timezone
from logging import getLogger
from typing import TYPE_CHECKING, Any

from inspect_ai._util.logger import warn_once
from inspect_ai.event._sentinel import SentinelEvent

from .._conversation import current_conversation
from ._endpoint import Sidecar
from ._received import ReceivedCall

if TYPE_CHECKING:
    from inspect_ai.model._model import Model

    from ._lookup import Looked

logger = getLogger(__name__)

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def record_sidecar_reports(
    received: ReceivedCall, looked: "Looked", sidecar: Sidecar, generate_id: str
) -> None:
    """Write what the sidecar said of the call into the transcript.

    Each report in its judgment is an event: one per monitor and protocol report, with the times the sidecar measured, or, from a sidecar that sends only what Inspect acts on, one per step's decision. Each stage the call reached that the sidecar didn't judge is an `unjudged` event at the empty path, with the sidecar's reason, whether or not the call has a judgment. Each question a step asked a person is a typed record in `remote.human_reviews`: on the step's root event, or its last where the sidecar sent no root record, or on the `unjudged` event of a step that wasn't judged. `log_reviews` logs its whole record.

    Each step is tied to Inspect's own ids, as an in-process sentinel's: a tool stage's to the call's id, and both generate stages to the generate's id, the `uuid` of its first `ModelEvent`.

    Where the provider's code made more than one request in the call's send, what the sidecar said of each earlier request is written first, in order (`ReceivedCall.earlier`), each question once.
    """
    received.reported = True
    carried: set[str] = set()
    earlier, received.earlier = received.earlier, []
    for request in earlier:
        _write_reports(
            received, request.request_id, request.looked, sidecar, generate_id, carried
        )
    request_id = received.request_id
    cancelled = received.cancelled
    if (
        cancelled is not None
        and looked.judgment is None
        and (looked is cancelled.looked or request_id == cancelled.request_id)
    ):
        # what the call came to: the answer Inspect acted on came before it
        # cancelled the call, with a stage still open
        request_id, looked = cancelled
    _write_reports(received, request_id, looked, sidecar, generate_id, carried)


def _write_reports(
    received: ReceivedCall,
    request_id: str | None,
    looked: "Looked",
    sidecar: Sidecar,
    generate_id: str,
    carried: set[str],
) -> None:
    # the events of one answer of the sidecar's about a request of the call;
    # `carried` holds the questions an event already carries
    from inspect_ai.log._transcript import transcript

    conversation = current_conversation()
    judgment = looked.judgment
    call: dict[str, Any] = {
        "proxy_url": sidecar.proxy_url,
        "request_id": request_id,
        "request_received": _time(looked.request_received),
        "reply_received": _time(looked.reply_received),
        "trimmed": bool(judgment is not None and judgment.trimmed),
    }
    asked = {review["id"]: review for review in looked.reviews or []}
    # the questions of the judged steps, which no other event carries
    judged = {
        id
        for step in (judgment.steps if judgment is not None else [])
        for id in step.reviews or []
    }

    def typed_reviews(ids: list[str]) -> list[dict[str, Any]] | None:
        # each question once, though an answer lists it twice
        new = [id for id in dict.fromkeys(ids) if id not in carried]
        carried.update(new)
        return [_typed_review(_review_record(id)) for id in new] or None

    def _review_record(id: str) -> dict[str, Any]:
        # an answer may name a question by its id alone, or leave out how it
        # ended: an earlier one may have held its record
        kept = received.reviews_resolved.get(id)
        listed = asked.get(id, {"id": id})
        return {
            **(kept.record if kept is not None else {}),
            **{name: value for name, value in listed.items() if value is not None},
        }

    def write(fields: dict[str, Any]) -> None:
        transcript()._event(SentinelEvent.model_validate(fields))

    for stage in looked.stages or []:
        if stage.judged:
            continue
        write(
            {
                "factory": "",
                "path": "",
                "step_id": stage.call if stage.call is not None else generate_id,
                "conversation": conversation,
                "stage": stage.stage,
                "kind": "observation",
                "status": "unjudged",
                "reason": stage.reason or looked.reason or "unknown",
                "remote": {
                    **call,
                    "human_reviews": typed_reviews(
                        [
                            id
                            for id, review in ((id, _review_record(id)) for id in asked)
                            if id not in judged
                            and review.get("stage") == stage.stage
                            and review.get("call") == stage.call
                        ]
                    ),
                },
            }
        )
    for step in judgment.steps if judgment is not None else []:
        step_id = step.call if step.call is not None else generate_id
        if step.models:
            _warn_of_unused_roles(step.models, sidecar)
        # the eval protocol requires `model` on each of `models`; an entry
        # without one fails the event's validation
        where: dict[str, Any] = {**call, "models": step.models or None}
        with_reviews: dict[str, Any] = {
            **where,
            "human_reviews": typed_reviews(step.reviews or []),
        }
        if call["trimmed"] or step.recorded is None:
            # a step without its records holds only what Inspect acts on,
            # with no monitor or protocol, so no function, to name. Its
            # function is empty, not None: older Inspect versions require
            # one on a reported event, and would fail to read the log. The
            # decision's own metadata is kept when the sidecar sent it: a
            # trimmed judgment leaves it out, and nothing restores it
            write(
                {
                    "factory": "",
                    "path": "",
                    "step_id": step_id,
                    "conversation": conversation,
                    "stage": step.stage,
                    "function": "",
                    "kind": "decision",
                    "status": "reported",
                    "remote": with_reviews,
                    **_decision(step.decision),
                }
            )
            continue
        # the questions go with the root's report, and not with the record of
        # a function of the root that abstained after calling endpoints,
        # unless the step has no other record
        reports = [
            r for r in step.recorded if r.get("kind") != "abstained"
        ] or step.recorded
        reviewed = next(
            (r for r in reports if r.get("path", "") == ""),
            reports[-1] if reports else None,
        )
        for record in step.recorded:
            write(
                {
                    "factory": record.get("factory", ""),
                    "path": record.get("path", ""),
                    "step_id": step_id,
                    "conversation": conversation,
                    "stage": step.stage,
                    "remote": with_reviews if record is reviewed else where,
                    **_report(record),
                    **_times(record),
                    **_fetches(record),
                }
            )


def _time(seconds: float | None) -> datetime | None:
    return (
        # `datetime.fromtimestamp` takes no time past the year 3000 on Windows
        _EPOCH + timedelta(seconds=seconds) if seconds is not None else None
    )


def _times(record: dict[str, Any]) -> dict[str, Any]:
    # When the record's monitor or protocol started on the step and when it
    # ended, as the sidecar measured them. A record without both, as an older
    # sidecar's, keeps the time Inspect writes it.
    from ._lookup import epoch_seconds

    started = epoch_seconds(record.get("timestamp"))
    completed = epoch_seconds(record.get("completed"))
    if started is None or completed is None:
        return {}
    return {
        "timestamp": _time(started),
        "completed": _time(completed),
        "working_time": epoch_seconds(record.get("working_time")),
    }


def _fetches(record: dict[str, Any]) -> dict[str, Any]:
    # the calls the record's function made through `Host.fetch`; an entry
    # that isn't a `SentinelFetch`, or a value that isn't a list, fails the
    # event's validation
    fetches = record.get("fetches")
    return {"fetches": fetches} if fetches else {}


def _typed_review(record: dict[str, Any]) -> dict[str, Any]:
    # the sidecar's record of a question, as the log's typed record; a value
    # that can't be one of its fields is left out, as the log is all it's for
    from ._lookup import epoch_seconds

    def text(name: str) -> str | None:
        value = record.get(name)
        return value if isinstance(value, str) else None

    return {
        "id": record["id"],
        "asked": _time(epoch_seconds(record.get("asked"))),
        "answered": _time(epoch_seconds(record.get("answered"))),
        "decision": text("decision"),
        "resolution": text("resolution"),
        "reason": text("cause"),
    }


def _warn_of_unused_roles(models: list[dict[str, Any]], sidecar: Sidecar) -> None:
    # A sentinel in a sidecar takes a role's model from the sidecar's own
    # configuration. An eval that set the role for another model is told
    # once, so it doesn't read the eval's role as the model that judged.
    from inspect_ai.model._model import model_roles

    roles = model_roles()
    for used in models:
        role, model = used.get("role"), used.get("model")
        if role is None or role not in roles:
            continue
        assigned = roles[role]
        names = [
            str(m) for m in (assigned if isinstance(assigned, list) else [assigned])
        ]
        if model not in names:
            warn_once(
                logger,
                f"The eval's model role {role!r} ({', '.join(names)}) doesn't reach the sentinel in the sidecar at {sidecar.proxy_url}, which takes its roles from its own configuration: its monitors used {model} for {role!r}.",
            )


def record_refusal_reports(
    received: ReceivedCall, sidecar: Sidecar, generate_id: str
) -> None:
    """Write what the sidecar said of a call that ends on an error into the transcript.

    A refusal that stands as the call's error has its reports, as a bridged agent's rejected turn does: the agent is handed the error, and the transcript still shows what the sidecar decided. A call the sidecar didn't finish judging has the stages it didn't judge.
    """
    if received.looked is not None:
        record_sidecar_reports(received, received.looked, sidecar, generate_id)


def count_billed_usage_then_record(
    model: "Model",
    received: ReceivedCall,
    sidecar: Sidecar | None,
    generate_id: str,
    *,
    record: bool,
    record_past_limit: bool,
) -> None:
    """Count the usage of a call whose request ended on an error, and write what the sidecar said of the call into the transcript where the caller asks for it.

    The usage is what the provider reported for the requests of the call that it answered, and what the sidecar reported for a reply it refused. It counts whether or not the call failed. The count comes first. Where `record` is set, the reports are written after it. Where the usage takes the sample past a limit and `record_past_limit` is set, the reports are written before the limit ends the sample.

    Args:
        model: The model called.
        received: The call.
        sidecar: The sidecar the call went through, or None, where there are no reports to write.
        generate_id: The id the reports' events are tied to.
        record: Whether the reports are written here, as for a call that ends on its error. They aren't for a refusal the agent is handed, whose reports are written as its turn is acted on.
        record_past_limit: Whether the reports are written where the usage takes the sample past a limit, which ends the sample before any turn is acted on.

    Raises:
        LimitExceededError: If the usage takes the sample past a token or cost limit.
    """
    from inspect_ai.model._model import record_and_check_model_usage
    from inspect_ai.util._limit import LimitExceededError

    from ._act import refused_usage

    def record_reports() -> None:
        if sidecar is not None:
            record_refusal_reports(received, sidecar, generate_id)

    billed = refused_usage(received)
    if billed is not None:
        try:
            record_and_check_model_usage(model, billed, role=model.role)
        except LimitExceededError:
            if record_past_limit:
                record_reports()
            raise
    if record:
        record_reports()


def record_cancelled_call(
    received: ReceivedCall, sidecar: Sidecar, generate_id: str
) -> None:
    """Write the stages a call's sidecar didn't judge, for a call Inspect cancelled there that ended before its reports were written, as when its sample's time limit ran out while a person decided."""
    if received.cancelled is not None and not received.reported:
        # Written as the call ends on the error that ended it, which one in
        # writing the log never replaces.
        try:
            record_sidecar_reports(
                received, received.cancelled.looked, sidecar, generate_id
            )
        except Exception as ex:
            logger.warning(
                f"What the sentinel sidecar at {sidecar.proxy_url} said of a cancelled call couldn't be logged ({type(ex).__name__})."
            )


def record_earlier_requests(
    received: ReceivedCall, sidecar: Sidecar, generate_id: str
) -> None:
    """Write what the sidecar said of the call's earlier requests, for a call that ended before its reports were written, as one that fails because the sidecar changed a reply the provider's code went on to continue."""
    earlier, received.earlier = received.earlier, []
    carried: set[str] = set()
    # Written as the call ends on the error that ended it, which one in
    # writing the log never replaces.
    try:
        for request in earlier:
            _write_reports(
                received,
                request.request_id,
                request.looked,
                sidecar,
                generate_id,
                carried,
            )
    except Exception as ex:
        logger.warning(
            f"What the sentinel sidecar at {sidecar.proxy_url} said of a call's earlier requests couldn't be logged ({type(ex).__name__})."
        )


async def record_reports_past_limit(
    received: ReceivedCall, sidecar: Sidecar, generate_id: str
) -> None:
    """Write the reports of a call whose reply took the sample past a limit into the transcript.

    The sidecar judged the reply before Inspect counted its usage, and the monitor state it keeps, which is copied before scoring, already holds what it saw. So the transcript shows what it decided, though the sample ends on the limit before any decision is acted on. A lookup that fails records nothing, since the sample's outcome is the limit either way.
    """
    from ._lookup import request_result

    looked = received.looked
    if looked is None:
        try:
            looked = await request_result(received, replied=True)
        except Exception as ex:
            logger.debug(
                f"The sentinel sidecar at {sidecar.proxy_url} couldn't be asked about a call past a limit: {ex}"
            )
            return
    record_sidecar_reports(received, looked, sidecar, generate_id)


def _report(record: dict[str, Any]) -> dict[str, Any]:
    kind = record.get("kind")
    if kind == "failed":
        return {
            "kind": "observation",
            "status": "error",
            "function": record.get("function"),
            "error": record.get("error"),
        }
    if kind == "abstained":
        # a function that returned None after calling endpoints: the event
        # holds its calls and names no function, as inside Inspect, so that an
        # Inspect from before the status can read the log
        return {
            "kind": "decision" if record.get("family") == "decision" else "observation",
            "status": "abstained",
        }
    if kind in ("cancelled", "bypassed"):
        # a protocol is bypassed; a cancelled monitor's kind isn't recorded
        return {
            "kind": "decision" if kind == "bypassed" else "observation",
            "status": kind,
        }
    report = record.get("report") or {}
    if "action" in report:
        return {
            "kind": "decision",
            "status": "superseded" if kind == "superseded" else "reported",
            "function": record.get("function"),
            **_decision(report),
        }
    return {
        "kind": "observation",
        "status": "reported",
        "function": record.get("function"),
        "suspicion": report.get("suspicion"),
        "explanation": report.get("explanation"),
        "references": report.get("references", []),
        "metadata": report.get("metadata"),
    }


def _decision(decision: dict[str, Any]) -> dict[str, Any]:
    action = decision.get("action")
    return {
        "action": action,
        "audit": decision.get("audit", False),
        "modified": decision.get("modified") if action == "modify" else None,
        "message": decision.get("message") if action == "reject" else None,
        "explanation": decision.get("explanation"),
        "references": decision.get("references", []),
        "metadata": decision.get("metadata"),
    }
