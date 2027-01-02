"""A sample's checkpoint lineage, and the one check of a resume against it.

Tamper-evident logs. The lineage is the checkpoints a sample's earlier
attempts recorded, oldest first. A retry in the same process checks a resume
against what its ``TaskLogger`` wrote or restored (``CheckpointLineage``);
``inspect log tamper-check`` checks it against the store's records.
"""

from collections.abc import Sequence
from typing import Literal, NamedTuple


class LineageEntry(NamedTuple):
    checkpoint_id: int
    digest: str
    confirmed: bool
    """Whether the commit is known to have happened."""


ResumeProblem = Literal["mismatch", "rollback", "unknown"]


def check_resume(
    lineage: Sequence[LineageEntry | None], checkpoint_id: int, digest: str
) -> ResumeProblem | None:
    """Check the checkpoint a resume restores against the lineage.

    Args:
       lineage: The entries, oldest first. None stands for an earlier eval
          whose records the checker cannot read.
       checkpoint_id: The restored checkpoint's id.
       digest: The restored checkpoint file's digest.

    Returns:
       None if the restored checkpoint is the latest confirmed one or later.
       "mismatch" if no entry has its id and digest. "rollback" if a
       confirmed entry comes after it: also when storage lost that
       checkpoint, since no record tells a lost file from a deleted one.
       "unknown" if records the checker cannot read could decide it. A
       confirmed entry after the last match gives "rollback" even with
       unreadable records between them.
    """
    matches = [
        index
        for index, entry in enumerate(lineage)
        if entry is not None
        and (entry.checkpoint_id, entry.digest) == (checkpoint_id, digest)
    ]
    if not matches:
        return "unknown" if None in lineage else "mismatch"
    later = lineage[matches[-1] + 1 :]
    if any(entry.confirmed for entry in later if entry is not None):
        return "rollback"
    if None in later:
        return "unknown"
    return None


class _Entry(NamedTuple):
    entry: LineageEntry
    host_snapshot_id: str | None
    """For a checkpoint the logger wrote (None for one it restored)."""


class CheckpointLineage:
    """The checkpoints one ``TaskLogger`` wrote or restored, by sample.

    Kept across the logger's task retries, so an immediate retry checks a
    resume as ``retry_on_error`` does. A sample the logger has neither
    written nor restored has no lineage: its first resume is recorded and
    not checked.
    """

    def __init__(self) -> None:
        self._samples: dict[str, list[_Entry]] = {}

    def check(
        self, sample: str, checkpoint_id: int, digest: str
    ) -> ResumeProblem | None:
        """Check a resume of ``sample`` (``<sample-id>.<epoch>``); None for a first resume."""
        entries = self._samples.get(sample)
        if entries is None:
            return None
        return check_resume([e.entry for e in entries], checkpoint_id, digest)

    def written(
        self, sample: str, checkpoint_id: int, digest: str, host_snapshot_id: str
    ) -> None:
        """Add a checkpoint the sample recorded, not yet confirmed."""
        self._samples.setdefault(sample, []).append(
            _Entry(LineageEntry(checkpoint_id, digest, False), host_snapshot_id)
        )

    def committed(self, sample: str, checkpoint_id: int, host_snapshot_id: str) -> None:
        """Confirm the commit of the checkpoint the sample recorded last with these ids."""
        entries = self._samples.get(sample, [])
        for index in reversed(range(len(entries))):
            entry, host = entries[index]
            if (entry.checkpoint_id, host) == (checkpoint_id, host_snapshot_id):
                entries[index] = _Entry(entry._replace(confirmed=True), host)
                return

    def restored(self, sample: str, checkpoint_id: int, digest: str) -> None:
        """Add a checkpoint the sample restored (it was committed)."""
        self._samples.setdefault(sample, []).append(
            _Entry(LineageEntry(checkpoint_id, digest, True), None)
        )
