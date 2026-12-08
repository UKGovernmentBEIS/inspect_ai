from ._context import ExecContext

SAMPLE_UUID_LABEL = "inspect.sample_uuid"
EVAL_ID_LABEL = "inspect.eval_id"
RUN_ID_LABEL = "inspect.run_id"
EPOCH_LABEL = "inspect.epoch"


def sample_container_labels(context: ExecContext) -> dict[str, str]:
    """Return the container labels for a sample's sandbox, or none outside a sample.

    A correlator reads them by the container ID in a kernel event, which joins
    the event to the sample without trusting anything in the container.

    Args:
        context: Inspect IDs current when the sandbox starts.
    """
    if context.sample_uuid is None:
        return {}
    labels = {SAMPLE_UUID_LABEL: context.sample_uuid}
    if context.eval_id is not None:
        labels[EVAL_ID_LABEL] = context.eval_id
    if context.run_id is not None:
        labels[RUN_ID_LABEL] = context.run_id
    if context.epoch is not None:
        labels[EPOCH_LABEL] = str(context.epoch)
    return labels
