from __future__ import annotations

import contextlib
import functools
import logging
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncContextManager,
    AsyncGenerator,
    Callable,
    Iterable,
    Literal,
    NamedTuple,
    Sequence,
    Tuple,
    cast,
)

if TYPE_CHECKING:
    from inspect_ai.scorer._scorers import NamedScorers

import anyio

from inspect_ai._display import display as display_manager
from inspect_ai._eval.context import init_task_context
from inspect_ai._eval.loader import (
    load_file_tasks,
    print_record,
    scorer_from_log_name,
    scorer_from_spec,
)
from inspect_ai._eval.task.task import resolve_scorer, resolve_scorer_metrics
from inspect_ai._sentinel._scope import sentinel_scope
from inspect_ai._util._async import configured_async_backend, run_coroutine, tg_collect
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.platform import platform_init, running_in_notebook
from inspect_ai._util.redact import redact_url
from inspect_ai._util.registry import (
    LOG_METRIC_OPTION_TYPES,
    DisallowedRegistryArg,
    RegistryNameNotFound,
    create_registry_object,
    has_registry_params,
    is_model_dict,
    is_registry_dict,
    registry_info,
    registry_lookup,
    registry_params,
    registry_unqualified_name,
)
from inspect_ai._util.rich import escape_control_characters
from inspect_ai.event._event import Event
from inspect_ai.event._info import InfoEvent
from inspect_ai.event._score import ScoreEvent
from inspect_ai.event._span import SpanBeginEvent, SpanEndEvent
from inspect_ai.event._tree import (
    EventTreeSpan,
    event_sequence,
    event_tree,
)
from inspect_ai.log import (
    EvalLog,
)
from inspect_ai.log._condense import (
    AttachmentKeyConflictError,
    attachment_refs_from_object,
    attachment_state,
    escape_literal_event_refs,
    resolve_event_calls,
    resolve_sample_attachments,
)
from inspect_ai.log._headline import headline_metric_ref, resolve_headline_metric
from inspect_ai.log._log import EvalMetricDefinition, EvalSample, EvalScorer
from inspect_ai.log._resolve import rebind_sample_timelines
from inspect_ai.log._score import _find_scorers_span
from inspect_ai.log._tamper_evident import RescoreRecordWriter, store_from_url
from inspect_ai.log._tamper_evident._records import latest_marker
from inspect_ai.log._tamper_evident._supported import check_supported
from inspect_ai.log._tamper_evident._writer import rescore_nonce
from inspect_ai.log._transcript import Transcript, init_transcript, transcript
from inspect_ai.model import ModelName
from inspect_ai.model._model import (
    Model,
    ModelRoles,
    get_model,
    init_model_usage,
    init_role_usage,
    init_sample_model_data,
    model_usage,
    role_usage,
    sample_model_fallbacks,
    sample_model_usage,
    sample_role_usage,
    set_model_usage,
)
from inspect_ai.model._model_config import model_roles_config_to_model_roles
from inspect_ai.model._util import resolve_model_roles
from inspect_ai.scorer import Metric, Scorer, Target
from inspect_ai.scorer._metric import SampleScore, Score
from inspect_ai.scorer._reducer import (
    ScoreReducer,
    ScoreReducers,
    create_reducers,
    reducer_log_names,
)
from inspect_ai.scorer._scorer import ScorerSpec, as_scorer_spec, unique_scorer_name
from inspect_ai.scorer._scorer_with import resolve_scorer_score_names, scorer_with
from inspect_ai.solver import TaskState
from inspect_ai.tool._mcp._config import redacted_mcp_server_names
from inspect_ai.util._display import (
    DisplayType,
    display_type,
    display_type_initialized,
    init_display_type,
)
from inspect_ai.util._span import SCORER_SPAN_TYPE, SCORERS_SPAN_NAME, span
from inspect_ai.util._store import init_subtask_store

from .task.hf import HF_SCORER_METADATA, hf_scorer_from_log
from .task.log import resolve_eval_scorers
from .task.log import resolve_scorer_metrics as resolve_eval_scorer_metrics
from .task.results import ScorerInfo, eval_results

logger = logging.getLogger(__name__)

ScoreAction = Literal["append", "overwrite"]


def score(
    log: EvalLog,
    scorers: "NamedScorers",
    metrics: list[Metric | dict[str, list[Metric]]]
    | dict[str, list[Metric]]
    | None = None,
    epochs_reducer: ScoreReducers | None = None,
    model: str | Model | None = None,
    model_roles: ModelRoles | None = None,
    action: ScoreAction | None = None,
    display: DisplayType | None = None,
    copy: bool = True,
    tamper_evident_store: str | None = None,
) -> EvalLog:
    """Score an evaluation log.

    Scoring uses the model (unless `model` is passed) and model roles recorded
    in the log, with their base URLs and model args. Only score logs you
    trust. The log's metrics are rebuilt without importing its task file.

    Args:
       log (EvalLog): Evaluation log.
       scorers: Scorer, list of Scorers, or dict of scorers keyed by score
           name. Individual scorers may also be named with `scorer_with()`.
       metrics (list[Metric | dict[str, list[Metric]]] | dict[str, list[Metric]] | None):
           Alternative metrics (overrides the metrics provided by the
           specified scorer and log).
       epochs_reducer (ScoreReducers | None):
           Reducer function(s) for aggregating scores in each sample.
           Defaults to previously used reducer(s). When appending to existing
           scores, reducer names, parameters, and order must match those
           reconstructed from the log (mean by default), or `ValueError` is raised.
       model: Optional. Model used for re-scoring (replaces the primary
           model reconstructed from the log header).
       model_roles: Optional. Named model roles used for re-scoring
           (merged over the model roles reconstructed from the log header).
       action: Whether to append or overwrite this score
       display: Progress/status display
       copy: Whether to deepcopy the log before scoring.
       tamper_evident_store: URL of the tamper-evident store (`s3://bucket/prefix`, or `http(s)://host:port/store` with a token in `INSPECT_TAMPER_EVIDENT_TOKEN`) of a
           tamper-evident log, as `eval()` takes it. The rescore writes its
           new scores and events there, so tamper-check finds no
           evidence of tampering in the rescored log.
           Requires the eval's nonce in the `INSPECT_TAMPER_EVIDENT_NONCE`
           environment variable. Experimental: not yet a stable API; may
           change without notice.

    Returns:
       Log with scores yielded by scorer.
    """
    # standard platform init for top level entry points
    platform_init()

    # initialize display type (keeping the current one by default, as eval does)
    init_display_type(display or display_type())

    # resolve scorers into a list
    scorers = [scorers] if isinstance(scorers, Scorer) else scorers

    if running_in_notebook():
        return run_coroutine(
            score_async(
                log,
                scorers,
                metrics,
                epochs_reducer,
                model=model,
                model_roles=model_roles,
                action=action,
                copy=copy,
                tamper_evident_store=tamper_evident_store,
            )
        )
    else:
        return anyio.run(
            functools.partial(
                score_async,
                model=model,
                model_roles=model_roles,
                action=action,
                copy=copy,
                tamper_evident_store=tamper_evident_store,
            ),
            log,
            scorers,
            metrics,
            epochs_reducer,
            backend=configured_async_backend(),
        )


def _get_updated_scores(
    sample: EvalSample, scores: dict[str, SampleScore], action: ScoreAction
) -> dict[str, Score]:
    if action == "overwrite":
        return {k: v.score for k, v in scores.items()}

    updated_scores: dict[str, Score] = {**(sample.scores or {})}
    for key, score in scores.items():
        new_key = key
        count = 0
        while new_key in updated_scores:
            # This key already exists, dedupe its name
            count = count + 1
            new_key = f"{key}-{count}"

        updated_scores[new_key] = score.score

    return updated_scores


def _get_updated_events(
    sample: EvalSample, new_events: Sequence[Event], action: ScoreAction
) -> list[Event]:
    """Return `sample.events` updated with `new_events` while preserving flat event order.

    Edits the flat `sample.events` list around the final scorers span instead of
    flattening `event_tree(sample.events)` back via `event_sequence()`, which
    would reorder unrelated events whose recorded position differs from
    depth-first span traversal (e.g. a tool event recorded inside a tool span
    with its parent's `span_id`).

    An append drops the begin and end of the new scorers span, so the events
    that pointed directly at it are copied to point at the final scorers span.
    An overwrite gives a copy of the new scorers span's begin the parent of the
    span it replaces.
    """
    sample_event_tree = event_tree(sample.events)
    final_scorers_node = _find_scorers_span(sample_event_tree)

    if final_scorers_node is None:
        return [*sample.events, *new_events]

    if action == "append" and not new_events:
        return list(sample.events)
    new_scorers_node = next(
        (
            node
            for node in event_tree(new_events)
            if isinstance(node, EventTreeSpan)
            and node.type == SCORERS_SPAN_NAME
            and node.name == SCORERS_SPAN_NAME
        ),
        None,
    )

    if action == "append":
        if new_scorers_node is None:
            raise ValueError("Expected a top-level 'scorers' span in new_events.")
        new_children = [
            _reparented(ev, new_scorers_node.id, final_scorers_node.id)
            for ev in new_events
            if ev is not new_scorers_node.begin and ev is not new_scorers_node.end
        ]
        if final_scorers_node.end is not None:
            insert_idx = next(
                i for i, ev in enumerate(sample.events) if ev is final_scorers_node.end
            )
        else:
            scorers_event_ids = {id(ev) for ev in event_sequence(final_scorers_node)}
            insert_idx = (
                max(
                    i
                    for i, ev in enumerate(sample.events)
                    if id(ev) in scorers_event_ids
                )
                + 1
            )
        return [
            *sample.events[:insert_idx],
            *new_children,
            *sample.events[insert_idx:],
        ]

    replacement = [
        ev.model_copy(update={"parent_id": final_scorers_node.parent_id})
        if new_scorers_node is not None and ev is new_scorers_node.begin
        else ev
        for ev in new_events
    ]
    scorers_event_ids = {id(ev) for ev in event_sequence(final_scorers_node)}
    updated: list[Event] = []
    replaced = False
    for ev in sample.events:
        if ev is final_scorers_node.begin and not replaced:
            updated.extend(replacement)
            replaced = True
        elif id(ev) not in scorers_event_ids:
            updated.append(ev)
    return updated


def _reparented(event: Event, old_span_id: str, new_span_id: str) -> Event:
    """A copy of `event` pointing at span `new_span_id` if it points directly at `old_span_id`, else `event` itself.

    A span begin points at its parent span with `parent_id`; any other event
    except a span end points at its span with `span_id`.
    """
    if isinstance(event, SpanBeginEvent):
        if event.parent_id == old_span_id:
            return event.model_copy(update={"parent_id": new_span_id})
    elif not isinstance(event, SpanEndEvent) and event.span_id == old_span_id:
        return event.model_copy(update={"span_id": new_span_id})
    return event


async def score_async(
    log: EvalLog,
    scorers: "NamedScorers",
    metrics: list[Metric | dict[str, list[Metric]]]
    | dict[str, list[Metric]]
    | None = None,
    epochs_reducer: ScoreReducers | None = None,
    model: str | Model | None = None,
    model_roles: ModelRoles | None = None,
    action: ScoreAction | None = None,
    display: DisplayType | None = None,
    copy: bool = True,
    samples: Callable[[int], AsyncContextManager[EvalSample]] | None = None,
    tamper_evident_store: str | None = None,
    *,
    _log_scorers: bool = False,
) -> EvalLog:
    """Score an evaluation log.

    Scoring uses the model (unless `model` is passed) and model roles recorded
    in the log, with their base URLs and model args. Only score logs you
    trust. The log's metrics are rebuilt without importing its task file.

    Args:
       log (EvalLog):
         Evaluation log. Only the headers are needed if `samples`
         is passed as well.
       scorers: Scorer, list of Scorers, or dict of scorers keyed by score
         name. Individual scorers may also be named with `scorer_with()`.
       metrics (list[Metric | dict[str, list[Metric]]] | dict[str, list[Metric]] | None):
         Alternative metrics (overrides the metrics provided by the
         specified scorer and log).
       epochs_reducer (ScoreReducers  | None):
         Reducer function(s) for aggregating scores in each sample.
         Defaults to previously used reducer(s). When appending to existing
         scores, reducer names, parameters, and order must match those
         reconstructed from the log (mean by default), or `ValueError` is raised.
       model: Optional. Model used for re-scoring (replaces the primary
         model reconstructed from the log header).
       model_roles: Optional. Named model roles used for re-scoring
         (merged over the model roles reconstructed from the log header).
       action: Whether to append or overwrite this score
       display: Progress/status display
       copy: Whether to deepcopy the log before scoring.
       samples:
         Function to read samples from the log, which accepts the
         sample index and async yields an EvalSample. Can be used to
         stream samples without loading the entire log into memory.
       tamper_evident_store: URL of the tamper-evident store (`s3://bucket/prefix`, or `http(s)://host:port/store` with a token in `INSPECT_TAMPER_EVIDENT_TOKEN`) of a
         tamper-evident log, as `eval()` takes it. The rescore writes its new
         scores and events there before each sample is yielded back, so
         tamper-check finds no evidence of tampering in the rescored log.
         Requires the eval's nonce in the
         `INSPECT_TAMPER_EVIDENT_NONCE` environment variable. Experimental:
         not yet a stable API; may change without notice.

    Returns:
       Log with scores yielded by scorer.
    """
    if samples is None and log.samples is None:
        raise ValueError("There are no samples to score in the log.")
    if tamper_evident_store is not None:
        check_supported(rescore_file=log.location)
    nonce = rescore_nonce() if tamper_evident_store is not None else None

    # Resolve scorers and their score names once, before any sample is scored.
    # When appending, the header is validated and the names it records count as
    # taken, and a header that records names keeps recording them, so a list
    # appended to it gets generated names chosen once for the whole run.
    appending = (action or "append") == "append"
    header = log.eval.scorers or []
    existing: set[str] = set()
    if appending:
        _header_score_names(header)
        existing = _existing_score_names(log, header)
    records_names = appending and any(_score_name(s) is not None for s in header)
    if isinstance(scorers, Mapping):
        score_names: list[str] | None = list(scorers.keys())
        resolved_scorers = resolve_scorer(list(scorers.values()))
        _validate_score_names(list(scorers.keys()), existing)
    else:
        resolved_scorers = resolve_scorer(scorers)
        score_names = resolve_scorer_score_names(resolved_scorers, existing=existing)
        if score_names is None and records_names:
            score_names = _generated_score_names(resolved_scorers, existing)

    action = action or "append"
    reducers = create_reducers(epochs_reducer)
    if (
        action == "append"
        and reducers is not None
        and log.results is not None
        and (log.results.scores or log.reductions)
    ):
        recorded = log.eval.config.epochs_reducer
        names = ["mean"] if recorded is None else recorded
        requested_names = reducer_log_names(reducers)
        remedy = (
            "Omit epochs_reducer to keep the existing reduction, or use "
            "action='overwrite' with all scorers to change it."
        )
        if requested_names != names:
            reason = (
                f"the log uses {names!r}"
                if names
                else "epoch reduction is disabled in the log"
            )
            raise ValueError(
                f"Cannot append scores with epochs_reducer names {requested_names!r}: "
                f"{reason}. {remedy}"
            )
        if [registry_params(r) for r in reducers] != [
            registry_params(r) for r in create_reducers(names)
        ]:
            raise ValueError(
                f"Cannot append scores: epochs_reducer parameters for {names!r} "
                f"differ from those reconstructed from the log. {remedy}"
            )
        # Preserve the header, including the unnamed result view for implicit mean.
        reducers = None

    # resolve the active model and model_roles for the scoring task context.
    # caller-supplied overrides win; otherwise reconstruct from the log header
    if model is None and (record := log_model_record(log)) is not None:
        logger.info(record)
    active_model = (
        model
        if isinstance(model, Model)
        else get_model(model)
        if model is not None
        else get_model(
            model=log.eval.model,
            config=log.eval.model_generate_config.merge(log.plan.config),
            base_url=log.eval.model_base_url,
            **log.eval.model_args,
        )
    )
    log_roles = model_roles_config_to_model_roles(log.eval.model_roles) or {}
    active_roles = {**log_roles, **(resolve_model_roles(model_roles) or {})}

    if copy:
        # deepcopy so we don't mutate the passed log
        log = deepcopy(log)

    total_samples: int | None = None
    if samples is None:
        _samples = log.samples
        assert _samples is not None

        @contextlib.asynccontextmanager
        async def _read_sample(idx_sample: int) -> AsyncGenerator[EvalSample, None]:
            yield _samples[idx_sample]

        samples = _read_sample
        total_samples = len(_samples)
    else:
        total_samples = log.results.total_samples if log.results else None

    assert total_samples is not None

    if not display_type_initialized():
        init_display_type(display or "plain")

    tamper_evident = (
        await RescoreRecordWriter.start(
            store_from_url(tamper_evident_store),
            log.eval.eval_id,
            nonce,
            action,
        )
        if tamper_evident_store is not None and nonce is not None
        else None
    )

    # collect metrics from EvalLog (they may overlap w/ the scorer metrics,
    # that will be taken care of in eval_results). For append, the new scorer
    # uses its own metrics -- the original eval's metrics are already baked
    # into log.results.scores and don't need to be recreated. Resolved before
    # scoring so that a metric that can't be rebuilt fails before any scorer
    # runs. The log is trusted only when its own scorers are being run.
    log_metrics = metrics or (
        metrics_from_log_header(
            log,
            task_import=LogTaskFileImport(log, trust_log=True, import_task_file=False)
            if _log_scorers
            else LogTaskFileImport(log, trust_log=False, opt_in=SCORE_OPT_IN),
        )
        if action != "append"
        else None
    )

    with display_manager().progress(total=total_samples) as p:
        scorer_names: list[str] | None = None
        scores: list[dict[str, SampleScore] | None] = [None] * total_samples
        # tally the per-sample error state as we go so an overwrite can restate
        # completed_samples exactly rather than falling back to len(scores)
        sample_completed: list[bool] = [False] * total_samples
        sample_held_scores: list[bool] = [False] * total_samples
        held_score_names: set[str] = set()
        # whether an earlier scoring pass shows in each sample's events
        # (None when the sample carries no events to tell from)
        sample_scoring_ran: list[bool | None] = [None] * total_samples

        async def _score_sample(idx_sample: int) -> None:
            nonlocal scorer_names
            sample_score: dict[str, SampleScore] = {}

            async with samples(idx_sample) as sample:
                sample_held_scores[idx_sample] = bool(sample.scores)
                held_score_names.update(sample.scores or {})
                sample_scoring_ran[idx_sample] = _scoring_ran(sample)
                # run the task, capturing the resulting sample scores
                # and sample names for later use. The sample scores
                # returned here are only the _newly created_ scores
                # which means that metrics below are being computed
                # only for the new scores (not all scores on the sample)
                #
                # We need to capture the the full sample score here
                # since the sample score carries the scorer name that generated
                # it (so using sample.scores directly isn't enough)
                sample_score, names = await _run_score_task(
                    log,
                    sample,
                    resolved_scorers,
                    active_model,
                    active_roles,
                    action,
                    tamper_evident,
                    score_names=score_names,
                )
                for model_name, usage in model_usage().items():
                    set_model_usage(model_name, usage, log.stats.model_usage)
                for role_name, usage in role_usage().items():
                    set_model_usage(role_name, usage, log.stats.role_usage)

            assert sample.scores is not None
            scores[idx_sample] = sample_score
            sample_completed[idx_sample] = sample.error is None
            if scorer_names is None:
                scorer_names = names
            p.update(1)

        await tg_collect(
            (
                functools.partial(_score_sample, idx_sample)
                for idx_sample in range(total_samples)
            )
        )

        # resolve the scorer metrics onto the scorers
        resolved_scorers = resolve_scorer_metrics(resolved_scorers, log_metrics) or []

        # Only first scoring and overwrite can record a new reduction.
        if reducers is None:
            reducers = reducers_from_log_header(log)
        else:
            log.eval.config.epochs_reducer = reducer_log_names(reducers)

        # compute metrics
        results, reductions = eval_results(
            total_samples,
            list(filter(None, scores)),
            reducers,
            resolved_scorers,
            log_metrics,
            scorer_names if scorer_names is not None else score_names,
            early_stopping=log.results.early_stopping if log.results else None,
            metadata=log.results.metadata if log.results else None,
            # eval-set completeness contract (see EvalResults.logged_samples):
            # rescoring must not make a drained log read complete
            logged_samples=log.results.logged_samples if log.results else None,
            completed_samples=sum(sample_completed),
            # resolved below instead: these results cover only the scorers run
            # in this pass, so an "append" would resolve the headline against a
            # partial score list
            headline_metric=None,
        )

        # Update log.eval.scorers to reflect the scorers actually applied so
        # that subsequent recompute_metrics() (which derives ScorerInfo from
        # this header list) operates on the right entries.
        applied_eval_scorers = (
            resolve_eval_scorers(
                [as_scorer_spec(s) for s in resolved_scorers], score_names
            )
            or []
        )

        # Since the metrics calculation above is only be done using the scorers
        # and scores that were generated during this scoring run, we need to process
        # the results carefully, depending upon whether the action was "append" or "overwrite"
        # Named scores replace the header of a log that held no scores: its
        # scorers were only planned (an eval run without scoring). A header
        # that records names may instead be one whose scorers were applied
        # without leaving a score, and that one is kept. The samples' events
        # tell the two apart: a scoring pass leaves its mark in every sample
        # it visits. A sample without events can't say, and then the header
        # is kept.
        replace_header = (
            bool(score_names)
            and (not records_names or _never_scored(sample_scoring_ran))
            and _held_no_scores(log, sample_held_scores)
        )
        if action == "overwrite" or replace_header:
            # Completely replace the results (and reductions) with the new ones
            log.reductions = reductions
            log.results = results
            log.eval.scorers = applied_eval_scorers
        elif log.results is None:
            # No results to add to (a run that failed part way). Samples may
            # still hold scores under names the task chose: keep the header
            # entries behind those, since a chosen name (unlike a generated
            # one) can't be traced back to its scorer and metrics without them.
            kept_eval_scorers = [
                eval_scorer
                for eval_scorer in log.eval.scorers or []
                if eval_scorer.score_name is not None
                and eval_scorer.score_name in held_score_names
            ]
            log.reductions = reductions
            log.results = results
            log.eval.scorers = kept_eval_scorers + applied_eval_scorers
        else:
            # Only update the results with the new scores, leaving the rest
            # of the results as they were. The reductions computed here cover
            # just the scorers run in this pass, so append them to the existing
            # ones instead of overwriting -- otherwise every pre-existing
            # scorer's reductions would be silently dropped.
            if reductions is not None:
                log.reductions = (log.reductions or []) + reductions
            log.results.scores.extend(results.scores)
            log.eval.scorers = (log.eval.scorers or []) + applied_eval_scorers

        resolved_headline = resolve_headline_metric(
            log.results, log.eval.headline_metric
        )
        log.results.headline = (
            headline_metric_ref(resolved_headline) if resolved_headline else None
        )

    if tamper_evident is not None:
        await tamper_evident.close(log.results)

    return log


class SampleTaskState(NamedTuple):
    """A ``TaskState`` rebuilt from a serialized sample, ready for scorers."""

    state: TaskState
    target: Target
    sample: EvalSample
    """The attachment-resolved variant of the input sample."""


def task_state_from_sample(
    sample: EvalSample,
    *,
    model: Model,
    model_name: str | Model,
    model_roles: dict[str, Model | list[Model]] | None,
    append_scores: bool,
) -> SampleTaskState:
    """Rebuild a scoring-ready ``TaskState`` from a serialized sample.

    The post-hoc scoring recipe behind ``inspect score`` / ``score_async``:
    resolve attachment references (rebinding timelines to the resolved
    events), construct the ``TaskState``, bind the task context and subtask
    store, and seed a fresh transcript with the sample's events and
    timelines.

    Args:
        sample: The serialized sample to rebuild from.
        model: The active model bound for scorer calls.
        model_name: Spec for the ``TaskState``'s model name (callers may
            carry a model string that differs from ``model``'s resolution,
            e.g. the eval log header's).
        model_roles: Model roles bound for grader role resolution.
        append_scores: Seed ``TaskState.scores`` with the sample's existing
            scores (the ``inspect score`` append action) rather than empty.
    """
    # resolve attachment:// refs so scorers see real content rather than
    # opaque hashes; rebind timelines to the resolved event objects. Done
    # per-sample so peak memory is bounded by concurrency, not sample count.
    resolved_sample = sample
    if sample.attachments:
        resolved_sample = resolve_sample_attachments(sample)
        resolved_sample = rebind_sample_timelines(resolved_sample)

    target = Target(resolved_sample.target)
    state = TaskState(
        model=ModelName(model_name),
        sample_id=resolved_sample.id,
        epoch=resolved_sample.epoch,
        input=resolved_sample.input,
        target=target,
        choices=resolved_sample.choices,
        messages=resolved_sample.messages,
        output=resolved_sample.output,
        completed=True,
        metadata=resolved_sample.metadata,
        store=resolved_sample.store,
        scores=dict(resolved_sample.scores or {}) if append_scores else {},
        sample_uuid=resolved_sample.uuid,
    )

    # initialize active model, usage accumulators, and store
    init_task_context(model, model_roles)
    init_model_usage({})
    init_role_usage({})
    init_sample_model_data(
        initial_model_usage=resolved_sample.model_usage,
        initial_role_usage=resolved_sample.role_usage,
        initial_model_fallbacks={
            (fallback.model, fallback.fallback_model): fallback.count
            for fallback in resolved_sample.model_fallbacks or []
        },
    )
    init_subtask_store(state.store)

    # load a copy of the current sample events into the transcript
    init_transcript(
        Transcript([*resolved_sample.events], log_model_api=False, bounded=False)
    )

    # restore stored timelines so timeline-dependent scorers (e.g. scout
    # @scanner(timeline=True), petri's audit_judge) work on re-score
    for tl in resolved_sample.timelines or []:
        transcript().add_timeline(tl)

    return SampleTaskState(state=state, target=target, sample=resolved_sample)


async def _run_score_task(
    log_header: EvalLog,
    sample: EvalSample,
    scorers: list[Scorer],
    model: Model,
    model_roles: dict[str, Model | list[Model]],
    action: ScoreAction,
    tamper_evident: RescoreRecordWriter | None = None,
    score_names: list[str] | None = None,
) -> Tuple[dict[str, SampleScore], list[str]]:
    state, target, resolved_sample = task_state_from_sample(
        sample,
        model=model,
        model_name=log_header.eval.model,
        model_roles=model_roles,
        append_scores=action == "append",
    )

    if state.scores is None:
        state.scores = {}
    existing_score_names = [*state.scores]
    if score_names is not None:
        taken = [name for name in score_names if name in existing_score_names]
        if taken:
            raise ValueError(
                f"Score names already on sample {state.sample_id}: "
                f"{', '.join(taken)}. Choose other names or use action='overwrite'."
            )

    results: dict[str, SampleScore] = {}
    scorer_names: list[str] = []

    # A sample whose monitor state a sentinel sidecar kept, and whose copy of
    # it failed when the sample was saved, runs no scorer: no copy is possible
    # now, and a scorer would read defaults as nothing flagged. Its scores and
    # events are still updated as the action says, so an overwrite leaves it
    # with none, as the metrics count it.
    from inspect_ai._sentinel._sidecar._state import monitor_state_missing

    missing = monitor_state_missing(state.store)
    not_scored = (
        None
        if missing is None
        else f"The sample isn't scored, as its monitor state wasn't copied from the sentinel sidecar: {missing}."
    )
    if not_scored is not None:
        for i, scorer in enumerate(scorers):
            scorer_names.append(
                score_names[i]
                if score_names is not None
                else unique_scorer_name(
                    scorer, list({*existing_score_names, *scorer_names})
                )
            )

    latest = latest_marker(sample.events)
    async with span(name=SCORERS_SPAN_NAME):
        if tamper_evident is not None:
            transcript()._event(tamper_evident.marker(latest))
        if not_scored is not None:
            # said in the scorers' span, where the scores would be, which an
            # overwrite replaces and an append adds to; the warning is recorded
            # in the transcript too, so it is said here as well
            logger.warning(f"Sample {sample.id} (epoch {sample.epoch}): {not_scored}")
            transcript()._event(
                InfoEvent(source="sentinel_sidecar", data={"not_scored": not_scored})
            )
        for i, scorer in enumerate(scorers if not_scored is None else []):
            scorer_name = (
                score_names[i]
                if score_names is not None
                else unique_scorer_name(scorer, list({*existing_score_names, *results}))
            )
            scorer_names.append(scorer_name)
            async with span(name=scorer_name, type=SCORER_SPAN_TYPE):
                with sentinel_scope("scorer", final=True):
                    score_result = await scorer(state, target)
                if scorer_name in state.scores:
                    raise RuntimeError(
                        f"Scorer {scorer_name} has modified state.scores"
                    )
                if score_result is not None:
                    state.scores[scorer_name] = score_result

                    transcript()._event(
                        ScoreEvent(
                            score=score_result,
                            target=target.target,
                            scorer=scorer_name,
                            scorer_args=registry_params(scorer)
                            if has_registry_params(scorer)
                            else None,
                            model_usage=dict(sample_model_usage()) or None,
                            role_usage=dict(sample_role_usage()) or None,
                        )
                    )

                    results[scorer_name] = SampleScore(
                        score=score_result,
                        sample_id=state.sample_id,
                        sample_metadata=state.metadata,
                        scorer=registry_unqualified_name(scorer),
                    )

    # slice off only the newly added events. They are raw except for model
    # calls (scoring keeps error calls), which the scoring transcript condensed
    # into its own attachments; bring both to the state of the sample they join
    scoring_transcript = transcript()
    scored_events = list(scoring_transcript.events[len(resolved_sample.events) :])
    new_events = scored_events
    if attachment_state(sample) == "full":
        new_events = resolve_event_calls(new_events, scoring_transcript.attachments)
    else:
        attachments = dict(sample.attachments)
        if attachment_state(sample) == "condensed":
            new_events = escape_literal_event_refs(new_events, attachments)
        call_refs = attachment_refs_from_object(new_events)
        for hash, value in scoring_transcript.attachments.items():
            if hash in call_refs and attachments.setdefault(hash, value) != value:
                raise AttachmentKeyConflictError(
                    f"Attachment key {hash} is already stored with different content."
                )
        sample.attachments = attachments

    if tamper_evident is not None:
        await tamper_evident.write_sample(
            sample.id,
            sample.epoch,
            latest.rescore if latest else None,
            results,
            resolve_event_calls(scored_events, scoring_transcript.attachments),
        )

    sample.model_usage = sample_model_usage()
    sample.role_usage = sample_role_usage()
    sample.model_fallbacks = sample_model_fallbacks() or None
    sample.scores = _get_updated_scores(sample, results, action=action)
    sample.events = _get_updated_events(sample, new_events, action=action)

    # return the actual sample scorers and scorer names that
    # were used to generate this set of scores
    return results, scorer_names


TRUST_LOG_OPT_IN = (
    "To trust the log, pass trust_log=True (inspect log recover: --trust-log); "
    "this imports the log's task file and runs its code, so do it only for logs "
    "you trust."
)
"""Closing advice of untrusted-log metric errors for recompute, edit and recovery."""

SCORE_OPT_IN = (
    "To score without the log's metrics, pass metrics= (inspect score: --metric). "
    "If you trust the log, rescore with its own scorers instead (inspect score "
    "without --scorer)."
)
"""Closing advice of untrusted-log metric errors when rescoring with the caller's scorers."""

LogMetricDefinitions = (
    list[EvalMetricDefinition | dict[str, list[EvalMetricDefinition]]]
    | dict[str, list[EvalMetricDefinition]]
)


class LogTaskFileImport:
    """The trust decision and task-file import for one recompute, recovery or rescore.

    Shared by the metric resolvers of one operation (scorer metrics and
    task-level metrics), so the task file is imported at most once per
    operation and reported once.
    """

    def __init__(
        self,
        log: EvalLog,
        *,
        trust_log: bool,
        import_task_file: bool = True,
        opt_in: str | None = TRUST_LOG_OPT_IN,
        dependency_advice: str | None = None,
    ) -> None:
        """Create the tracker.

        Args:
            log: Log whose metrics are being rebuilt.
            trust_log: Whether the log may choose code: import the task file
                for unregistered metrics, and rebuild metric options without
                restriction.
            import_task_file: With `trust_log`, whether to import the task
                file for unregistered metrics. `False` is for rescoring with
                the log's own scorers, which trusts options but fails on a
                missing metric as it always has.
            opt_in: Closing advice of untrusted-log errors, naming an option
                the caller actually has (`None` for no advice).
            dependency_advice: Advice appended to the error for an object
                nested in metric options that is not registered (the task
                file is not imported for those).
        """
        self.trust_log = trust_log
        self.import_task_file = import_task_file
        self.opt_in = opt_in
        self.dependency_advice = dependency_advice
        self.task_file = log.eval.task_file
        self.task_path = Path(self.task_file).absolute() if self.task_file else None
        self.imported = False

    def import_metrics_file(self, name: str) -> bool:
        """Import the task file to load metric `name`, if trusted and not yet done.

        Returns:
            Whether the task file has been imported.
        """
        if self.imported:
            return True
        if (
            not self.trust_log
            or not self.import_task_file
            or self.task_path is None
            or not self.task_path.exists()
        ):
            return False
        load_file_tasks(self.task_path)
        self.imported = True
        record = escape_control_characters(
            f"Imported task file {self.task_path} (recorded in the log) to load "
            f"metric '{name}'."
        )
        print_record(record)
        logger.info(record)
        return True

    def missing_metric_error(self, name: str, used_by: str) -> RegistryNameNotFound:
        message = f"Metric '{name}' ({used_by}) is not registered."
        if self.task_file:
            message += (
                f" If it is defined in the task file ('{self.task_file}'), import "
                "that module first."
            )
        else:
            message += " Install or import the module that defines it first."
        if not self.trust_log and self.opt_in:
            message += f" {self.opt_in}"
        return RegistryNameNotFound(message, registry_type="metric", name=name)


def ensure_metrics_registered(
    definitions: Iterable[tuple[EvalMetricDefinition, str]],
    task_import: LogTaskFileImport,
) -> None:
    """Import the task file for unregistered metrics, when trusted to.

    Only runs when `task_import` may import the task file, which must happen
    before anything is built. Otherwise metrics are found missing as they are
    built, in order, so an earlier failure decides the outcome.

    Each definition comes with the label used in the error ("used by scorer
    'my_scorer'" or "a task-level metric"). Metric registry dicts nested in
    options are checked too.

    Raises:
        RegistryNameNotFound: A metric is still not registered after the
            import (a `LookupError`).
    """
    if not (task_import.trust_log and task_import.import_task_file):
        return
    missing = [
        (name, used_by)
        for definition, used_by in definitions
        for name in _metric_names(definition)
        if registry_lookup("metric", name) is None
    ]
    if missing and task_import.import_metrics_file(missing[0][0]):
        missing = [m for m in missing if registry_lookup("metric", m[0]) is None]
    if missing:
        raise task_import.missing_metric_error(*missing[0])


def _metric_names(definition: EvalMetricDefinition) -> list[str]:
    """Names of the metric and the metrics nested in its options.

    Walks the options the way `registry_arg()` resolves them: a mapping of
    arguments is never itself a registry dict, and a model dict is passed to
    the model as is.
    """
    names = [definition.name]

    def walk_args(args: dict[str, Any]) -> None:
        for value in args.values():
            walk(value)

    def walk(value: Any) -> None:
        if is_registry_dict(value):
            if value["type"] == "metric":
                names.append(value["name"])
            walk_args(value["params"])
        elif is_model_dict(value):
            return
        elif isinstance(value, dict):
            walk_args(value)
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item)

    walk_args(definition.options or {})
    return names


def _flatten_metric_definitions(
    metrics: LogMetricDefinitions,
) -> list[EvalMetricDefinition]:
    if isinstance(metrics, dict):
        return [md for mds in metrics.values() for md in mds]
    flat: list[EvalMetricDefinition] = []
    for item in metrics:
        if isinstance(item, dict):
            flat.extend(md for mds in item.values() for md in mds)
        else:
            flat.append(item)
    return flat


def _metrics_from_definitions(
    metrics: LogMetricDefinitions, task_import: LogTaskFileImport, used_by: str
) -> list[Metric | dict[str, list[Metric]]] | dict[str, list[Metric]]:
    def build(metric: EvalMetricDefinition) -> Metric:
        return metric_from_log(metric, task_import=task_import, used_by=used_by)

    if isinstance(metrics, dict):
        return {key: [build(md) for md in mds] for key, mds in metrics.items()}
    result: list[Metric | dict[str, list[Metric]]] = []
    for item in metrics:
        if isinstance(item, dict):
            result.append({key: [build(md) for md in mds] for key, mds in item.items()})
        else:
            result.append(build(item))
    return result


def metrics_from_log_header(
    log: EvalLog, *, task_import: LogTaskFileImport | None = None
) -> list[Metric | dict[str, list[Metric]]] | dict[str, list[Metric]] | None:
    """Rebuild the log's task-level metrics (`eval.metrics`).

    Args:
        log: Log to read.
        task_import: Trust decision for this operation (default: untrusted).

    Raises:
        LookupError: A metric is not registered.
        DisallowedRegistryArg: Untrusted metric options name a model or a
            non-metric registry object.
    """
    if not log.eval.metrics:
        return None
    task_import = task_import or LogTaskFileImport(log, trust_log=False)
    ensure_metrics_registered(
        (
            (md, "a task-level metric")
            for md in _flatten_metric_definitions(log.eval.metrics)
        ),
        task_import,
    )
    return _metrics_from_definitions(
        log.eval.metrics, task_import, "a task-level metric"
    )


def metric_from_log(
    metric: EvalMetricDefinition,
    *,
    task_import: LogTaskFileImport | None = None,
    used_by: str = "a metric",
) -> Metric:
    """Rebuild one metric definition from a log.

    Untrusted (the default) options may construct only metrics and reducers.
    `used_by` labels the metric in a missing-metric error.
    """
    trusted = task_import is not None and task_import.trust_log
    try:
        return cast(
            Metric,
            create_registry_object(
                "metric",
                metric.name,
                metric.options or {},
                allowed_types=None if trusted else LOG_METRIC_OPTION_TYPES,
            ),
        )
    except DisallowedRegistryArg as ex:
        ex.advice = task_import.opt_in if task_import else TRUST_LOG_OPT_IN
        raise
    except RegistryNameNotFound as ex:
        if ex.registry_type == "metric" and ex.name is not None and task_import:
            # the metric itself, or one nested in its options
            raise task_import.missing_metric_error(ex.name, used_by) from ex
        message = (
            f"Metric '{metric.name}' needs an object that is not registered "
            f"({ex}). Install the package that defines it, or import the module "
            "that defines it, first."
        )
        if task_import and task_import.dependency_advice:
            message = f"{message} {task_import.dependency_advice}"
        raise RegistryNameNotFound(message) from ex


def reducers_from_log_header(log: EvalLog) -> list[ScoreReducer] | None:
    return create_reducers(log.eval.config.epochs_reducer)


def log_model_record(log: EvalLog) -> str | None:
    """Record line for scoring with the log's model at the base URL it records.

    Returns `None` when the log records no base URL.
    """
    if log.eval.model_base_url is None:
        return None
    return escape_control_characters(
        f"Scoring model {log.eval.model} from the log, "
        f"base URL {redact_url(log.eval.model_base_url)}."
    )


def _canonical_metric_def(
    definition: EvalMetricDefinition,
) -> tuple[str, dict[str, Any]]:
    registered = registry_lookup("metric", definition.name)
    canonical_name = (
        registry_info(registered).name if registered is not None else definition.name
    )
    return (canonical_name, definition.options or {})


def _canonical_metric_defs(metrics: LogMetricDefinitions | None) -> Any:
    if metrics is None:
        return None
    if isinstance(metrics, dict):
        return {
            key: [_canonical_metric_def(md) for md in mds]
            for key, mds in metrics.items()
        }
    return [
        {key: [_canonical_metric_def(md) for md in mds] for key, mds in item.items()}
        if isinstance(item, dict)
        else _canonical_metric_def(item)
        for item in metrics
    ]


def resolve_scorers(
    log: EvalLog,
    scorer: str | None = None,
    scorer_args: dict[str, Any] | None = None,
    *,
    resolve_metrics: bool = True,
) -> list[Scorer]:
    """
    Create a list of Scorer objects from an evaluation log.

    Scorer names recorded in the log are looked up in the registry only, never
    as paths. A recorded name or bare `scorer` name the registry cannot build
    falls back to importing the log's task file. Recorded scorers that a
    Hugging Face task built from its `eval.yaml` are rebuilt with the same rules.

    When `resolve_metrics` is `True` (the default), non-HF scorers whose
    recorded per-scorer metrics differ from their defaults (and from task-level
    `log.eval.metrics`) have those metrics restored via `scorer_with()`,
    importing the log's task file if needed to load unregistered metrics.

    Args:
        log: EvalLog object containing evaluation configuration and results
        scorer: Scorer name (simple name or file.py@name).
        scorer_args: Dictionary of scorer arguments
        resolve_metrics: Whether to restore recorded per-scorer metric overrides
            onto rebuilt non-HF scorers.

    Returns:
        list[Scorer]: List of initialized scorers
    """
    # resolve the scorer path
    task_path = Path(log.eval.task_file) if log.eval.task_file else None

    # If there is an explicit scorer
    if scorer:
        return [
            scorer_from_spec(
                spec=ScorerSpec(scorer=scorer),
                task_path=task_path,
                **(scorer_args or {}),
            )
        ]
    recorded_args = (
        [score.options or {} for score in log.eval.scorers]
        if log.eval.scorers is not None
        else [score.params for score in log.results.scores]
        if log.results
        else []
    )
    redacted_servers = redacted_mcp_server_names(recorded_args)
    if redacted_servers:
        names = ", ".join(dict.fromkeys(redacted_servers))
        raise PrerequisiteError(
            f"The scorers of '{log.eval.task}' can't be rebuilt from its log: the "
            f"credentials of their MCP servers are redacted ({names}). Pass the "
            "scorer to score with its arguments instead."
        )

    if log.eval.scorers is not None:
        task_import = LogTaskFileImport(log, trust_log=True, import_task_file=True)
        task_metrics_canonical = (
            _canonical_metric_defs(log.eval.metrics)
            if log.eval.metrics is not None
            else None
        )
        resolved: list[Scorer] = []
        for score in log.eval.scorers:
            is_hf = (score.metadata or {}).get(HF_SCORER_METADATA) is True
            rebuilt = (
                hf_scorer_from_log(log.eval.task, score.name, score.options or {})
                if is_hf
                else scorer_from_log_name(
                    score.name, task_path, **(score.options or {})
                )
            )
            if resolve_metrics and not is_hf and score.metrics is not None:
                recorded_canonical = _canonical_metric_defs(score.metrics)
                # Skip when metrics came from task-level `log.eval.metrics`
                # (which `score_async()` handles under its own trust/override
                # rules) or already match the rebuilt scorer's defaults.
                if (
                    task_metrics_canonical is None
                    or recorded_canonical != task_metrics_canonical
                ) and recorded_canonical != _canonical_metric_defs(
                    resolve_eval_scorer_metrics(as_scorer_spec(rebuilt).metrics)
                ):
                    used_by = f"used by scorer '{score.name}'"
                    ensure_metrics_registered(
                        (
                            (md, used_by)
                            for md in _flatten_metric_definitions(score.metrics)
                        ),
                        task_import,
                    )
                    rebuilt = scorer_with(
                        rebuilt,
                        metrics=_metrics_from_definitions(
                            score.metrics, task_import, used_by
                        ),
                    )
            resolved.append(rebuilt)
        return resolved

    # Otherwise, perhaps we can re-create them from the results
    return (
        [
            scorer_from_log_name(score.name, task_path, **score.params)
            for score in log.results.scores
        ]
        if log.results
        else []
    )


def named_scorers_from_log_header(
    log: EvalLog, scorers: list[Scorer]
) -> list[Scorer] | dict[str, Scorer]:
    """Scorers rebuilt from the log header, keyed by score name if it records any.

    `scorers` are those `resolve_scorers()` rebuilt from this log's header, in
    header order. They are returned as a dict keyed by their score names when the
    header records names, so rescoring keeps them, and unchanged
    otherwise.
    """
    score_names = score_names_from_log_header(log)
    if score_names is None:
        return scorers
    return dict(zip(score_names, scorers, strict=True))


def resolve_scorers_info(
    log: EvalLog, *, task_import: LogTaskFileImport | None = None
) -> list[ScorerInfo]:
    """Build ScorerInfo objects from an evaluation log for metrics recomputation.

    Args:
        log: Log to read.
        task_import: Trust decision for this operation (default: untrusted).

    Raises:
        LookupError: A scorer metric is not registered.
        DisallowedRegistryArg: Untrusted metric options name a model or a
            non-metric registry object.
    """
    if log.eval.scorers is None:
        return []

    task_import = task_import or LogTaskFileImport(log, trust_log=False)
    ensure_metrics_registered(
        (
            (md, f"used by scorer '{s.name}'")
            for s in log.eval.scorers
            if s.metrics
            for md in _flatten_metric_definitions(s.metrics)
        ),
        task_import,
    )

    # s.metrics holds EvalMetricDefinition entries (serialized name + options).
    # ScorerInfo needs callable Metric instances since eval_results invokes them
    # via call_metric().
    return [
        ScorerInfo(
            name=s.name,
            metrics=_metrics_from_definitions(
                s.metrics, task_import, f"used by scorer '{s.name}'"
            )
            if s.metrics
            else [],
            params=s.options or {},
            metadata=s.metadata or {},
        )
        for s in log.eval.scorers
    ]


def _score_name(eval_scorer: EvalScorer) -> str | None:
    """Score name recorded on a log header scorer, if any.

    Raises `ValueError` if the recorded name is empty, which no scoring run writes.
    """
    if eval_scorer.score_name == "":
        raise ValueError(
            f"Invalid score name recorded for scorer '{eval_scorer.name}': ''"
        )
    return eval_scorer.score_name


def score_names_from_log_header(log: EvalLog) -> list[str] | None:
    """Score name of each log header scorer, or `None` if the header records none.

    Returning `None` for logs without recorded names leaves their metrics
    recomputation unchanged.
    """
    if log.eval.scorers is None or all(
        _score_name(eval_scorer) is None for eval_scorer in log.eval.scorers
    ):
        return None
    return _header_score_names(log.eval.scorers)


def _header_score_names(eval_scorers: list[EvalScorer]) -> list[str]:
    """Score name of each log header scorer: recorded, or generated in header order.

    Generated names avoid every recorded name as well as the names before them: a
    recorded name is the one its scores carry, while a scorer without one may have
    recorded no scores at all (a `--no-score` eval rescored under its own name).

    Raises `ValueError` if a recorded name is invalid or the names aren't unique.
    """
    recorded = [_score_name(eval_scorer) for eval_scorer in eval_scorers]
    reserved = [score_name for score_name in recorded if score_name is not None]
    score_names: list[str] = []
    for eval_scorer, score_name in zip(eval_scorers, recorded, strict=True):
        score_names.append(
            score_name
            if score_name is not None
            else unique_scorer_name(eval_scorer.name, [*reserved, *score_names])
        )
    duplicates = sorted({name for name in score_names if score_names.count(name) > 1})
    if duplicates:
        raise ValueError(
            f"Log header records duplicate score names: {', '.join(duplicates)}."
        )
    return score_names


def _scoring_ran(sample: EvalSample) -> bool | None:
    """Whether a scoring pass shows in `sample`'s events, or None when it has none.

    A scorer that runs opens a span of its own, as shard merging looks for, even
    when it returns no score. A pass that applied no scorer to the sample because
    its monitor state was missing says so in an event instead.
    """
    if not sample.events:
        return None
    return any(
        (isinstance(event, SpanBeginEvent) and event.type == SCORER_SPAN_TYPE)
        or (
            isinstance(event, InfoEvent)
            and isinstance(event.data, dict)
            and "not_scored" in event.data
        )
        for event in sample.events
    )


def _never_scored(sample_scoring_ran: list[bool | None]) -> bool:
    """Whether the samples show that no scoring pass was applied to the log.

    True only when every sample had events to read and none shows a pass. With no
    samples, or one without events, there is nothing to tell from, and the answer
    is False so that no scorer definition is dropped on a guess.
    """
    return bool(sample_scoring_ran) and all(ran is False for ran in sample_scoring_ran)


def _held_no_scores(log: EvalLog, sample_held_scores: list[bool]) -> bool:
    """Whether `log` held no scores before this run, as after an eval run without scoring.

    Appending recorded names to such a log replaces its header, as appending to a
    log without results does: its scorers never ran, and replaying them next to
    the recorded names would add an empty result before the new scores. Whether
    each sample held scores is recorded as it is read, so loaded and streamed
    samples are treated alike. An append that applies no scorers keeps the header,
    as an empty list does.
    """
    return not (log.results and log.results.scores) and not any(sample_held_scores)


def _existing_score_names(log: EvalLog, header: list[EvalScorer]) -> set[str]:
    """Names a new score can't take when appending to `log`.

    The names the header records, the name and scorer of each result (which cover
    scores without a scorer and dict-valued scores), and the score names on
    loaded samples. A header scorer without a recorded name reserves nothing by
    itself: its scores, if any, are on the results or samples, so a scorer that
    never scored (a `--no-score` eval) leaves its name free. Streamed samples are
    checked as each is scored.
    """
    existing: set[str] = set()
    for eval_scorer in header:
        score_name = _score_name(eval_scorer)
        if score_name is not None:
            existing.add(score_name)
    if log.results is not None:
        for eval_score in log.results.scores:
            existing.update((eval_score.name, eval_score.scorer))
    for sample in log.samples or []:
        existing.update(sample.scores or {})
    return existing


def _generated_score_names(scorers: list[Scorer], existing: set[str]) -> list[str]:
    """Generated score names for `scorers`, chosen once and unique among `existing`."""
    score_names: list[str] = []
    for scorer in scorers:
        score_names.append(unique_scorer_name(scorer, [*existing, *score_names]))
    return score_names


def _validate_score_names(score_names: list[str], existing: set[str]) -> None:
    """Reject caller-chosen score names that can't be recorded unambiguously.

    Runs before any sample is scored, so a bad name fails before scoring work.
    """
    invalid = [
        repr(score_name)
        for score_name in score_names
        if not isinstance(score_name, str) or not score_name
    ]
    if invalid:
        raise ValueError(
            f"Score names must be non-empty strings: {', '.join(invalid)}."
        )
    clashes = [score_name for score_name in score_names if score_name in existing]
    if clashes:
        raise ValueError(
            f"Score names already in the log: {', '.join(clashes)}. "
            "Choose other names or use action='overwrite'."
        )
