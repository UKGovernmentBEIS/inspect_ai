from typing import NamedTuple

from inspect_ai.util._span import current_agent_span_id, current_span_id


class ExecContext(NamedTuple):
    """Inspect IDs current when a sandbox exec starts.

    Fields are `None` outside a sample or outside any span.
    """

    sample_uuid: str | None
    eval_id: str | None
    run_id: str | None
    epoch: int | None
    span_id: str | None
    """The innermost span; for a tool's exec, the tool span."""
    agent_span_id: str | None
    """The nearest enclosing agent span."""


def current_exec_context() -> ExecContext:
    """Return the Inspect IDs for an exec started in the current context."""
    from inspect_ai.log._samples import sample_active

    sample = sample_active()
    return ExecContext(
        sample_uuid=sample.sample_uuid if sample is not None else None,
        eval_id=sample.eval_id if sample is not None else None,
        run_id=sample.run_id if sample is not None else None,
        epoch=sample.epoch if sample is not None else None,
        span_id=current_span_id(),
        agent_span_id=current_agent_span_id(),
    )
