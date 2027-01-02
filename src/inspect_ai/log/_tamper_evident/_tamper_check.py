"""Looks for evidence of tampering: checks the tamper-evident store, and compares .eval files with it.

Tamper-evident logs. Runs outside the eval, with
read access to the store. Takes the store's location from its caller, never
from a .eval file.

Only each sample's events and the set of samples are checked. No findings
means they match the store, not that the run was honest: records written
after a compromise match too. Other .eval fields (for example the sample
scores and summaries, the eval's status, stats and results) are not checked.

A rescored .eval file names its latest rescore in each sample's events. Its
expected samples are the original run's, with each rescore of the chain
applied by ``inspect score``'s own functions; the samples of one .eval file
must name the same latest rescore.
"""

import difflib
import json
import tempfile
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime
from functools import reduce
from pathlib import Path
from typing import Any, Literal, NamedTuple, TypeVar

from pydantic import BaseModel

from inspect_ai._eval.score import (
    ScoreAction,
    _get_updated_events,
    _get_updated_scores,
)
from inspect_ai._util._async import run_coroutine
from inspect_ai._util.async_zip import AsyncZipReader
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai.event import Event
from inspect_ai.event._checkpoint import CheckpointEvent
from inspect_ai.log._condense import mark_attachments_resolved
from inspect_ai.log._file import (
    list_eval_logs,
    read_eval_log,
    read_eval_log_sample,
    read_eval_log_sample_summaries,
)
from inspect_ai.log._log import EvalResults, EvalSample
from inspect_ai.log._recorders.buffer.database import SampleBufferDatabase
from inspect_ai.log._recorders.buffer.types import BufferRows
from inspect_ai.log._recorders.eval import (
    SAMPLES_DIR,
    _sample_filename,
    _sample_key,
)
from inspect_ai.log._recorders.streaming import materialize_streaming_sample

from ._lineage import LineageEntry, check_resume
from ._records import (
    CHECKPOINT,
    CLOSING,
    RESCORES,
    RESUME,
    START,
    STORE_VERSION,
    CheckpointRecord,
    EvalClosingRecord,
    RescoreClosingRecord,
    RescoreRef,
    RescoreSampleRecord,
    RescoreStartRecord,
    ResumeRecord,
    SampleClosingRecord,
    SampleRecord,
    StartRecord,
    latest_marker,
)
from ._store import RecordVersion, TamperEvidentStore, sample_key_part, url_path

FindingKind = Literal[
    "settings",
    "overwrite",
    "missing_start",
    "nonce",
    "record_count",
    "late_event_version",
    "unlisted_attempt",
    "missing_eval_file",
    "missing_sample",
    "event_mismatch",
    "malformed_record",
    "unreadable_record",
    "unstored_eval",
    "unstored_sample",
    "missing_rescore",
    "rescore_mismatch",
    "checkpoint_mismatch",
    "checkpoint_rollback",
    "checkpoint_unrecorded",
]


class UnreadableRecordError(Exception):
    """A record the checker cannot read or parse.

    ``tamper_check_store`` reports it as an ``unreadable_record`` finding.
    """


class NewerStoreVersionError(UnreadableRecordError):
    """A record has a store format version later than this inspect_ai reads."""


class Finding(BaseModel):
    kind: FindingKind
    eval_id: str | None = None
    key: str | None = None
    message: str
    diff: str | None = None
    """For ``event_mismatch``: a unified diff of the first event that differs,
    from the store's version to the .eval file's."""


class RescoreInfo(BaseModel):
    eval_id: str
    rescore_id: str
    arrival: datetime
    """When the store recorded the rescore's start record."""
    action: ScoreAction
    original_results: EvalResults | None
    """The eval closing record's results (None without one)."""


class TamperCheckReport(BaseModel):
    evals: list[str]
    findings: list[Finding]
    samples_compared: int
    stopped: list[str] = []
    """Evals and sample attempts with no closing record: cut short, or their
    host stopped writing. Listed, not findings. Their records are still
    checked. A sample in a .eval file still needs a closed attempt."""
    not_logged: list[str] = []
    """Closed samples not in the .eval file that the eval closing record does
    not list as in it (or with no eval closing record): the eval stopped, or
    the sample failed, after the sample's closing record and before it was
    logged. Listed, not findings."""
    inconclusive_evals: list[str] = []
    """Evals with no eval closing record (they stopped, or the closing write
    failed): the eval ids in ``stopped``. A later retry that closes does not
    settle them. Not findings."""
    inconclusive_samples: list[str] = []
    """Samples (``<eval-id>/<sample-id>.<epoch>``) that stopped before
    completion (no closed attempt in their eval), or are ``not_logged``, that
    no later retry of the eval closed; and samples with a resume that only
    the records of an earlier eval the checker cannot read could check.
    Not findings."""
    prior_without_file: dict[str, list[str]] = {}
    """Evals with no .eval file, with the later evals that name each one as
    their prior eval. Listed, not findings: eval_set's ``retry_cleanup``
    deletes these files, but eval-host keys can forge a later eval that
    names any eval."""
    rescores: list[RescoreInfo] = []
    """Each rescore with a start record, oldest first. Listed, not findings:
    a rescore is a claim by whoever could add to the store."""


_EvalRecord = (
    StartRecord
    | SampleRecord
    | SampleClosingRecord
    | EvalClosingRecord
    | CheckpointRecord
    | ResumeRecord
)
_RescoreRecord = RescoreStartRecord | RescoreSampleRecord | RescoreClosingRecord


class _FinalAttempt(NamedTuple):
    closing: SampleClosingRecord
    events: list[Event]
    """Rebuilt from the records."""


class _AttemptCheckpoints(NamedTuple):
    """One sample attempt's checkpoint records and resume record."""

    attempt: int
    checkpoints: list[LineageEntry]
    """In record order. Confirmed by the attempt's own stored
    ``CheckpointEvent`` with the same checkpoint and host snapshot ids."""
    resume: ResumeRecord | None


class _StoredEval(NamedTuple):
    """One eval's records, checked; what the .eval comparison needs."""

    findings: list[Finding]
    stopped: list[str]
    """The eval id and attempt prefixes with no closing record."""
    stopped_samples: set[str]
    """Samples (``<sample-id>.<epoch>``) with no closed attempt, of those
    with a stopped attempt."""
    closing: EvalClosingRecord | None
    final_attempts: dict[str, _FinalAttempt]
    """The last closed attempt of each sample, by ``<sample-id>.<epoch>``."""
    prior_eval_id: str | None
    """The eval a retry reuses samples from (the start record's)."""
    nonce: str | None
    """The start record's nonce (None without a readable start record)."""
    unchecked_closed: frozenset[str] = frozenset()
    """For an eval whose records are not checked: the samples with a sample
    closing key, which the eval closed itself (not reused)."""
    unchecked_settled: frozenset[str] = frozenset()
    """For an eval whose records are not checked: the samples with a
    readable sample closing record with the start record's nonce. They
    settle a stopped sample of an earlier eval (``_closed_by_retry``)."""
    checkpoints: dict[str, list[_AttemptCheckpoints]] = {}
    """Each sample's attempts, by attempt number, by ``<sample-id>.<epoch>``."""


class _StoredRescore(NamedTuple):
    """One rescore's records, checked."""

    findings: list[Finding]
    start: RescoreStartRecord | None
    closing: RescoreClosingRecord | None
    samples: dict[str, RescoreSampleRecord]
    """By ``<sample-id>.<epoch>``."""


class _RescoreStep(NamedTuple):
    action: ScoreAction
    record: RescoreSampleRecord


class _ToCompare(NamedTuple):
    """A .eval sample and the closed attempt it is compared with."""

    key: str
    """For findings."""
    note: str
    """For messages."""
    source: str
    """The eval that closed the attempt: the file's eval, or an earlier one
    for a reused sample."""
    final: _FinalAttempt


def tamper_check_store(store: TamperEvidentStore, log_dir: str) -> TamperCheckReport:
    """Check the tamper-evident store and the .eval files in ``log_dir``.

    Args:
       store: The tamper-evident store, with the checker's read access (from
          the checker's own configuration, never from a .eval file).
       log_dir: Directory holding the .eval copies.

    A record that cannot be read or parsed (also one with a later store
    format version than this inspect_ai reads), or an attempt whose events
    cannot be rebuilt, is an ``unreadable_record`` finding. The eval or
    rescore it belongs to is not checked further; the other evals are.
    """
    findings = [Finding(kind="settings", message=m) for m in store.setup_problems()]

    # every version of every key; a second version means an overwrite got
    # through, and a deleted entry a delete
    listed = store.versions()
    findings.extend(
        Finding(
            kind="overwrite", key=_display_key(store, v.key), message="Delete marker."
        )
        for v in listed
        if v.deleted
    )
    by_key: dict[str, list[RecordVersion]] = defaultdict(list)
    for v in listed:
        if not v.deleted:
            by_key[v.key].append(v)
    findings.extend(
        Finding(
            kind="overwrite",
            key=_display_key(store, key),
            message=f"{len(versions)} versions: an overwrite got through. "
            "The earliest is used.",
        )
        for key, versions in by_key.items()
        if len(versions) > 1
    )

    def read(key: str) -> bytes:
        """The key's earliest version, by the listing's order."""
        try:
            return store.read(key, by_key[key][0].version)
        except Exception as ex:
            raise UnreadableRecordError(
                f"Cannot read record {_display_key(store, key)}: {ex}"
            ) from ex

    # group keys by eval id (the first part), and rescore
    # keys ("rescores/<eval-id>/<rescore-id>/<last>") by eval and rescore id
    evals: dict[str, list[str]] = defaultdict(list)
    rescore_keys: dict[tuple[str, str], list[str]] = defaultdict(list)
    for key in by_key:
        parts = key.split("/")
        if parts[0] != RESCORES:
            evals[parts[0]].append(key)
        elif len(parts) == 4:
            rescore_keys[(parts[1], parts[2])].append(parts[3])
        else:
            findings.append(
                Finding(
                    kind="malformed_record",
                    key=_display_key(store, key),
                    message="Not a key a rescore writes.",
                )
            )

    eval_files = _eval_files(log_dir)
    findings.extend(
        Finding(
            kind="unstored_eval",
            eval_id=eval_id,
            message=f"{eval_file} has no records in the store.",
        )
        for eval_id, (eval_file, *_) in sorted(eval_files.items())
        if eval_id not in evals
    )
    stored = {
        eval_id: _read_eval(eval_id, keys, read)
        for eval_id, keys in sorted(evals.items())
    }
    rescores = {
        (eval_id, rescore_id): _read_rescore(
            eval_id,
            rescore_id,
            lasts,
            read,
            stored[eval_id].nonce if eval_id in stored else None,
        )
        for (eval_id, rescore_id), lasts in sorted(rescore_keys.items())
    }
    # every .eval file with the eval id (for example an original and its
    # rescored copy)
    compared = {
        eval_id: [
            _compare_eval_file(eval_id, stored, rescores, eval_file)
            for eval_file in eval_files.get(eval_id, [None])
        ]
        for eval_id in stored
    }
    findings.extend(
        f
        for eval_id in stored
        for f in [
            *stored[eval_id].findings,
            *(f for c in compared[eval_id] for f in c.findings),
        ]
    )
    findings.extend(f for r in rescores.values() for f in r.findings)
    resumes = [_check_resume(stored, *ref) for ref in _resumes(stored)]
    findings.extend(r for r in resumes if isinstance(r, Finding))

    unsettled = {
        *(
            (eval_id, sample_part)
            for eval_id, e in stored.items()
            for sample_part in e.stopped_samples
        ),
        *(
            (eval_id, n.sample_part)
            for eval_id, cs in compared.items()
            for c in cs
            for n in c.not_logged
        ),
    }
    return TamperCheckReport(
        evals=sorted(evals),
        findings=findings,
        samples_compared=sum(
            c.samples_compared for cs in compared.values() for c in cs
        ),
        stopped=[
            *(key for e in stored.values() for key in e.stopped),
            *(
                _rescore_name(*ids)
                for ids, r in rescores.items()
                if r.start is not None and r.closing is None
            ),
        ],
        not_logged=[
            n.key for cs in compared.values() for c in cs for n in c.not_logged
        ],
        inconclusive_evals=sorted(
            eval_id for eval_id, e in stored.items() if eval_id in e.stopped
        ),
        inconclusive_samples=sorted(
            {
                *(
                    f"{eval_id}/{sample_part}"
                    for eval_id, sample_part in unsettled
                    if not _closed_by_retry(stored, eval_id, sample_part)
                ),
                *(r for r in resumes if isinstance(r, str)),
            }
        ),
        prior_without_file={
            eval_id: c.named_by
            for eval_id, cs in compared.items()
            for c in cs
            if c.named_by
        },
        rescores=sorted(
            (
                RescoreInfo(
                    eval_id=eval_id,
                    rescore_id=rescore_id,
                    arrival=by_key[f"{_rescore_name(eval_id, rescore_id)}/{START}"][
                        0
                    ].arrival,
                    action=r.start.action,
                    original_results=_original_results(stored.get(eval_id)),
                )
                for (eval_id, rescore_id), r in rescores.items()
                if r.start is not None
            ),
            key=lambda info: (info.arrival, info.rescore_id),
        ),
    )


def read_eval_nonce(store: TamperEvidentStore, eval_id: str) -> str:
    """The eval's nonce, from the latest version of its start record.

    A rescore of the eval writes it in each record. A second version is an
    ``overwrite`` finding, and a rescore with its nonce gets ``nonce``
    findings. Needs the checker's read access.

    Raises:
       ValueError: The store cannot read the eval's start record (for
          example, it has none).
       UnreadableRecordError: The start record is not a start record of a
          store format version from 1 to ``STORE_VERSION``.
       NewerStoreVersionError: The start record has a later store format
          version than this inspect_ai reads (a subclass of
          ``UnreadableRecordError``).
    """
    key = f"{eval_id}/{START}"
    try:
        body = store.read(key, None)
    except Exception as ex:
        raise ValueError(
            f"Cannot read the start record of eval {eval_id}: {ex}"
        ) from ex
    return _parse_record(StartRecord, key, body).nonce


def _display_key(store: TamperEvidentStore, key: str) -> str:
    """The key as findings show it: under the store URL's path (``<prefix>/<key>`` on S3)."""
    path = url_path(store.url)
    return f"{path}/{key}" if path else key


def _eval_files(log_dir: str) -> dict[str, list[str]]:
    """Map eval id to the .eval files in ``log_dir`` that have it, sorted."""
    files: dict[str, list[str]] = defaultdict(list)
    for info in list_eval_logs(log_dir, formats=["eval"]):
        files[read_eval_log(info.name, header_only=True).eval.eval_id].append(info.name)
    return {eval_id: sorted(names) for eval_id, names in files.items()}


def _read_eval(
    eval_id: str, keys: list[str], read: Callable[[str], bytes]
) -> _StoredEval:
    """Read and check one eval's records.

    With an ``unreadable_record`` (a record that cannot be read or parsed,
    or an attempt whose records cannot be rebuilt) or ``missing_start``
    finding, nothing else of the eval is checked and its .eval file is not
    compared. A readable start record's prior eval id and nonce are kept:
    retries before and after the eval are still linked through it, and its
    rescores are checked against the nonce.
    """
    findings: list[Finding] = []
    stopped: list[str] = []

    def finding(kind: FindingKind, message: str, key: str | None = None) -> None:
        findings.append(Finding(kind=kind, eval_id=eval_id, key=key, message=message))

    # records the eval could have written; any other key is reported
    stored: dict[str, _EvalRecord] = {}
    for key in keys:
        record_type = _record_type(key)
        if record_type is None:
            finding("malformed_record", "Not a key the eval writes.", key)
            continue
        try:
            stored[key] = _parse_record(record_type, key, read(key))
        except UnreadableRecordError as ex:
            finding("unreadable_record", str(ex), key)

    start = stored.get(f"{eval_id}/{START}")
    assert start is None or isinstance(start, StartRecord)
    if any(f.kind == "unreadable_record" for f in findings):
        return _unchecked_eval(findings, start, keys, stored)
    if start is None:
        finding("missing_start", "No start record.")
        return _unchecked_eval(findings, None, keys, stored)
    prior_eval_id = start.prior_eval_id
    nonce = start.nonce

    # attempts: "<eval>/<sample>.<epoch>/<attempt>/<seq|closing>"
    attempts: dict[tuple[str, str], dict[str, _EvalRecord]] = defaultdict(dict)
    eval_closing: EvalClosingRecord | None = None
    for key, record in stored.items():
        if record.nonce != nonce:
            finding("nonce", "Nonce differs from the start record's.", key)
        parts = key.split("/")
        if isinstance(record, EvalClosingRecord):
            eval_closing = record
        elif len(parts) == 4:
            attempts[(parts[1], parts[2])][parts[3]] = record

    if eval_closing is None:
        stopped.append(eval_id)
    listed = {
        (sample_key_part(a.sample_id, a.epoch), str(a.attempt))
        for a in (eval_closing.samples if eval_closing else [])
    }

    # the eval closing record names every attempt that started, also one
    # stopped before its first record
    final_attempts: dict[str, _FinalAttempt] = {}
    checkpoints: dict[str, list[_AttemptCheckpoints]] = defaultdict(list)
    for sample_part, attempt in sorted(attempts.keys() | listed):
        records = attempts.get((sample_part, attempt), {})
        prefix = f"{eval_id}/{sample_part}/{attempt}"
        if eval_closing is not None and (sample_part, attempt) not in listed:
            finding("unlisted_attempt", "Not in the eval's closing record.", prefix)
        sample_records = sorted(
            (r for r in records.values() if isinstance(r, SampleRecord)),
            key=lambda r: r.seq,
        )
        seqs = [r.seq for r in sample_records]
        try:
            events = rebuild_events(sample_records)
            # also parses the rows the rebuild skips (replaced versions)
            version_problems = list(_event_version_problems(sample_records))
        except Exception as ex:
            finding(
                "unreadable_record",
                f"Cannot rebuild the events of {prefix} from its records: {ex}",
                prefix,
            )
            return _unchecked_eval(findings, start, keys, stored)
        attempt_checkpoints = _attempt_checkpoints(int(attempt), records, events)
        if attempt_checkpoints.checkpoints or attempt_checkpoints.resume:
            checkpoints[sample_part].append(attempt_checkpoints)
        closing = records.get(CLOSING)
        if closing is None:
            stopped.append(prefix)
        else:
            assert isinstance(closing, SampleClosingRecord)
            if seqs != list(range(1, closing.records + 1)):
                finding(
                    "record_count",
                    f"Closing record counts {closing.records} records, "
                    f"store has {seqs}.",
                    prefix,
                )
            current = final_attempts.get(sample_part)
            if (
                current is None
                or current.closing.sample.attempt < closing.sample.attempt
            ):
                final_attempts[sample_part] = _FinalAttempt(closing, events)
        for message in version_problems:
            finding(*message, key=prefix)

    return _StoredEval(
        findings,
        stopped,
        {
            prefix.split("/")[1]
            for prefix in stopped
            if prefix != eval_id and prefix.split("/")[1] not in final_attempts
        },
        eval_closing,
        final_attempts,
        prior_eval_id,
        nonce,
        checkpoints={
            sample_part: sorted(attempts, key=lambda a: a.attempt)
            for sample_part, attempts in checkpoints.items()
        },
    )


def _attempt_checkpoints(
    attempt: int, records: Mapping[str, _EvalRecord], events: list[Event]
) -> _AttemptCheckpoints:
    committed = {
        (e.checkpoint_id, e.host.snapshot_id)
        for e in events
        if isinstance(e, CheckpointEvent)
    }
    resume = records.get(RESUME)
    return _AttemptCheckpoints(
        attempt,
        [
            LineageEntry(
                r.checkpoint_id,
                r.digest,
                (r.checkpoint_id, r.host_snapshot_id) in committed,
            )
            for r in sorted(
                (r for r in records.values() if isinstance(r, CheckpointRecord)),
                key=lambda r: r.number,
            )
        ],
        resume if isinstance(resume, ResumeRecord) else None,
    )


def _resumes(evals: Mapping[str, _StoredEval]) -> Iterator[tuple[str, str, int]]:
    """``(eval id, sample part, attempt)`` of each resume record of a checked eval."""
    for eval_id, stored in evals.items():
        for sample_part, attempts in stored.checkpoints.items():
            for attempt in attempts:
                if attempt.resume is not None:
                    yield eval_id, sample_part, attempt.attempt


def _check_resume(
    evals: Mapping[str, _StoredEval], eval_id: str, sample_part: str, attempt: int
) -> Finding | str | None:
    """Check one resume against the sample's lineage.

    The lineage is the checkpoint records of the eval's earlier attempts of
    the sample and of each eval its prior-eval chain leads to, oldest first.

    Returns:
       A finding, the sample (``<eval-id>/<sample-id>.<epoch>``) when only
       an eval whose records are not checked could decide, or None.
    """
    chain = list(_prior_evals(evals, eval_id))
    lineage: list[LineageEntry | None] = []
    for chain_id in reversed(chain):
        stored = evals[chain_id]
        if _unchecked(stored):
            lineage.append(None)
            continue
        lineage.extend(
            entry
            for earlier in stored.checkpoints.get(sample_part, [])
            if chain_id != eval_id or earlier.attempt < attempt
            for entry in earlier.checkpoints
        )
    resume = next(
        a.resume
        for a in evals[eval_id].checkpoints[sample_part]
        if a.attempt == attempt
    )
    assert resume is not None
    key = f"{eval_id}/{sample_part}/{attempt}"
    restored = f"Resumed from checkpoint {resume.checkpoint_id}"
    match check_resume(lineage, resume.checkpoint_id, resume.digest):
        case None:
            return None
        case "unknown":
            return f"{eval_id}/{sample_part}"
        case "rollback":
            return Finding(
                kind="checkpoint_rollback",
                eval_id=eval_id,
                key=key,
                message=f"{restored}, older than a later checkpoint whose commit "
                "the store confirmed: a later checkpoint was deleted or "
                "corrupted (storage loss gives this finding too).",
            )
        case "mismatch":
            unrecorded = evals[chain[-1]].prior_eval_id
            if unrecorded is not None and unrecorded not in evals:
                return Finding(
                    kind="checkpoint_unrecorded",
                    eval_id=eval_id,
                    key=key,
                    message=f"{restored}, which no record checks: the prior eval "
                    f"{unrecorded} has no records in the store (it ran without "
                    "the store, or its id was changed in the prior log).",
                )
            return Finding(
                kind="checkpoint_mismatch",
                eval_id=eval_id,
                key=key,
                message=f"{restored}, whose digest no checkpoint record of the "
                "sample has: the checkpoint was changed.",
            )


def _unchecked_eval(
    findings: list[Finding],
    start: StartRecord | None,
    keys: list[str],
    records: Mapping[str, _EvalRecord],
) -> _StoredEval:
    """An eval whose records are not checked further, with the findings that say why.

    A readable start record's prior eval id and nonce stay: the retry
    lineage, and the nonce its rescores are checked against. Its sample
    closing keys (listed, even if unreadable) say which samples it closed
    itself. Its readable sample closing records with that nonce still
    settle stopped samples of earlier evals.
    """
    return _StoredEval(
        findings,
        [],
        set(),
        None,
        {},
        start.prior_eval_id if start else None,
        start.nonce if start else None,
        frozenset(
            key.split("/")[1]
            for key in keys
            if _record_type(key) is SampleClosingRecord
        ),
        frozenset(
            key.split("/")[1]
            for key, record in records.items()
            if isinstance(record, SampleClosingRecord)
            and start is not None
            and record.nonce == start.nonce
        ),
    )


class _NotLogged(NamedTuple):
    """A closed sample not in the .eval file, not listed as in it."""

    key: str
    """``<eval-id>/<sample-id>.<epoch>/<attempt>``, as listed."""
    sample_part: str
    """``<sample-id>.<epoch>``."""


class _Compared(NamedTuple):
    findings: list[Finding]
    samples_compared: int
    named_by: list[str] = []
    """The later evals that name the eval as prior, if it has no .eval file."""
    not_logged: list[_NotLogged] = []


def _compare_eval_file(
    eval_id: str,
    evals: Mapping[str, _StoredEval],
    rescores: Mapping[tuple[str, str], _StoredRescore],
    eval_file: str | None,
) -> _Compared:
    """Compare a .eval file of the eval with its records.

    A .eval sample with no closed attempt of its own is one a retry reused:
    it is compared with the records of the earlier eval that ran it. A
    rescored sample is compared with its records after the rescores its
    markers name.
    """
    findings: list[Finding] = []

    def finding(
        kind: FindingKind,
        message: str,
        key: str | None = None,
        diff: str | None = None,
    ) -> None:
        findings.append(
            Finding(kind=kind, eval_id=eval_id, key=key, message=message, diff=diff)
        )

    stored = evals[eval_id]
    if eval_file is None:
        # eval_set's retry_cleanup deletes a retried eval's .eval file; the
        # retry's own .eval holds the samples it reused from it
        named_by = sorted(
            other_id
            for other_id, e in evals.items()
            if other_id != eval_id and e.prior_eval_id == eval_id
        )
        # an eval that stopped before its first .eval file write has no
        # closed attempt (the write comes before any sample runs)
        if not named_by and (stored.closing is not None or stored.final_attempts):
            finding(
                "missing_eval_file", "No .eval file in the log dir has this eval id."
            )
        return _Compared(findings, 0, named_by)
    if _unchecked(stored):
        return _Compared(findings, 0)

    # a sample closed in the store may stop before it is logged (a cancel,
    # or a lost reply to its closing put); only one the eval closing record
    # lists as in the .eval file is missing
    not_logged: list[_NotLogged] = []

    def missing_sample(message: str, key: str, sample_part: str) -> None:
        if stored.closing is None or sample_part not in stored.closing.logged:
            not_logged.append(_NotLogged(key, sample_part))
        else:
            finding("missing_sample", message, key)

    to_compare = [
        _ToCompare(
            f"{eval_id}/{sample_part}/{final.closing.sample.attempt}",
            "",
            eval_id,
            final,
        )
        for sample_part, final in stored.final_attempts.items()
    ]
    summaries, members, other_members = _eval_file_samples(eval_file)
    eval_file_samples = summaries | members
    for name in other_members:
        finding(
            "unstored_sample",
            "A sample member under a name the eval never writes (it writes "
            "samples/<id>_epoch_<epoch>.json). A full read of the log returns "
            "it; it is not compared with the store.",
            f"{eval_id}/{name}",
        )
    unstored: set[str] = set()
    for sample_part in sorted(eval_file_samples - stored.final_attempts.keys()):
        earlier = _earlier_attempt(evals, stored.prior_eval_id, sample_part)
        if earlier is None or isinstance(earlier, str):
            unstored.add(sample_part)
            finding(
                "unstored_sample",
                earlier
                or "In the .eval file, with no closed attempt in the store"
                + (
                    f" for this eval, the prior eval {stored.prior_eval_id} "
                    "or the evals it reused from."
                    if stored.prior_eval_id
                    else "."
                ),
                f"{eval_id}/{sample_part}",
            )
            continue
        source, final = earlier
        to_compare.append(
            _ToCompare(
                f"{eval_id}/{sample_part}",
                f" (reused from {source}/{sample_part}/{final.closing.sample.attempt})",
                source,
                final,
            )
        )

    # the .eval file holds the samples the eval closing record lists, and no
    # others; one the eval closed is compared above
    if stored.closing is not None:
        listed = set(stored.closing.logged)
        for sample_part in sorted(
            listed - stored.final_attempts.keys() - eval_file_samples
        ):
            finding(
                "missing_sample",
                f"Not in {eval_file}. The eval closing record lists it as in the "
                ".eval file when the eval finished.",
                f"{eval_id}/{sample_part}",
            )
        for sample_part in sorted(eval_file_samples - listed - unstored):
            finding(
                "unstored_sample",
                "In the .eval file, but the eval closing record does not list it "
                "as in the .eval file when the eval finished.",
                f"{eval_id}/{sample_part}",
            )

    compared = 0
    # the latest rescore of this eval each sample names (None: not rescored)
    file_rescores: set[RescoreRef | None] = set()
    prior_path = list(_prior_evals(evals, eval_id))
    for key, note, source, final in to_compare:
        ref = final.closing.sample
        try:
            logged = read_eval_log_sample(
                eval_file, ref.sample_id, ref.epoch, resolve_attachments="full"
            )
        except IndexError:
            missing_sample(
                f"Sample {ref.sample_id} epoch {ref.epoch} is not in {eval_file}"
                f"{note}.",
                key,
                sample_key_part(ref.sample_id, ref.epoch),
            )
            continue
        # the member is found by its name; a full read returns the id and
        # epoch inside it, compared as JSON as the summaries.json rows are
        sample_ids = [ref.sample_id, ref.epoch]
        if not _same_json([logged.id, logged.epoch], sample_ids):
            finding(
                "unstored_sample",
                f"The sample member of sample {ref.sample_id} epoch {ref.epoch} "
                f"has id and epoch {json.dumps([logged.id, logged.epoch])}; the "
                f"store has {json.dumps(sample_ids)}{note}.",
                key,
            )
        marker = latest_marker(logged.events)
        latest = marker.rescore if marker else None
        file_rescores.add(latest if latest and latest.eval_id == eval_id else None)
        chain = _rescore_chain(
            rescores,
            latest,
            sample_key_part(ref.sample_id, ref.epoch),
            set(prior_path[: prior_path.index(source) + 1]),
        )
        if isinstance(chain, str):
            finding("missing_rescore", f"{chain}{note}", key)
            continue
        if chain:
            names = ", ".join(step.record.rescore_id for step in chain)
            note = f"{note} (after rescores {names})"
        expected = reduce(
            _rescored,
            chain,
            EvalSample(
                id=ref.sample_id,
                epoch=ref.epoch,
                input="",
                target="",
                scores={k: v.score for k, v in final.closing.scores.items()},
                events=final.events or [],
            ),
        )
        compared += 1
        if difference := _compare_events(logged, expected.events):
            finding(
                "event_mismatch", f"{difference.message}{note}", key, difference.diff
            )

    # a rescore rescores every sample
    if len(file_rescores) > 1:
        latest_names = sorted(
            _rescore_name(r.eval_id, r.rescore_id) if r else "none"
            for r in file_rescores
        )
        finding(
            "rescore_mismatch",
            f"The samples of {eval_file} name different latest rescores: "
            f"{latest_names}.",
        )
    return _Compared(findings, compared, not_logged=not_logged)


def _closed_by_retry(
    evals: Mapping[str, _StoredEval], eval_id: str, sample_part: str
) -> bool:
    """Whether a later eval whose prior-eval chain includes ``eval_id`` closed the sample."""
    return any(
        (sample_part in e.final_attempts or sample_part in e.unchecked_settled)
        and eval_id in _prior_evals(evals, e.prior_eval_id)
        for e in evals.values()
    )


def _rescore_name(eval_id: str, rescore_id: str) -> str:
    return f"{RESCORES}/{eval_id}/{rescore_id}"


def _original_results(stored: _StoredEval | None) -> EvalResults | None:
    return stored.closing.results if stored and stored.closing else None


def _read_rescore(
    eval_id: str,
    rescore_id: str,
    lasts: list[str],
    read: Callable[[str], bytes],
    eval_nonce: str | None,
) -> _StoredRescore:
    """Read and check one rescore's records (``lasts``: the last key parts).

    Each record must have the eval's nonce (``eval_nonce``; None when the
    store has no readable start record of the eval, and then it is not
    checked).
    With an ``unreadable_record`` finding, nothing else of the rescore is
    checked, and samples that name it get ``missing_rescore``.
    """
    name = _rescore_name(eval_id, rescore_id)
    findings: list[Finding] = []

    def finding(kind: FindingKind, message: str, key: str) -> None:
        findings.append(Finding(kind=kind, eval_id=eval_id, key=key, message=message))

    stored: dict[str, _RescoreRecord] = {}
    for last in lasts:
        key = f"{name}/{last}"
        record_type: type[_RescoreRecord] = (
            RescoreStartRecord
            if last == START
            else RescoreClosingRecord
            if last == CLOSING
            else RescoreSampleRecord
        )
        try:
            stored[last] = _parse_record(record_type, key, read(key))
        except UnreadableRecordError as ex:
            finding("unreadable_record", str(ex), key)
    if findings:
        return _StoredRescore(findings, None, None, {})

    findings.extend(
        Finding(
            kind="nonce",
            eval_id=eval_id,
            key=f"{name}/{last}",
            message="Nonce differs from the eval's start record's.",
        )
        for last, record in stored.items()
        if eval_nonce is not None and record.nonce != eval_nonce
    )
    start = stored.pop(START, None)
    if start is None:
        finding("missing_start", "No start record.", name)
        return _StoredRescore(findings, None, None, {})
    assert isinstance(start, RescoreStartRecord)
    closing = stored.pop(CLOSING, None)
    assert closing is None or isinstance(closing, RescoreClosingRecord)
    samples = {
        last: record
        for last, record in stored.items()
        if isinstance(record, RescoreSampleRecord)
    }
    return _StoredRescore(findings, start, closing, samples)


def _rescore_chain(
    rescores: Mapping[tuple[str, str], _StoredRescore],
    latest: RescoreRef | None,
    sample_part: str,
    eval_ids: set[str],
) -> list[_RescoreStep] | str:
    """The rescores to apply to the sample, oldest first, or why they cannot be.

    Each must be a rescore of one of ``eval_ids``: the evals the sample's
    copy came through.
    """
    chain: list[_RescoreStep] = []
    ref = latest
    while ref is not None:
        name = _rescore_name(ref.eval_id, ref.rescore_id)
        if ref.eval_id not in eval_ids:
            return (
                f"The sample names rescore {name}, of an eval this copy of the "
                "sample did not come through."
            )
        rescore = rescores.get((ref.eval_id, ref.rescore_id))
        if rescore is None:
            return f"The sample names rescore {name}, which is not in the store."
        if rescore.start is None:
            return (
                f"The sample names rescore {name}, which has no readable start record."
            )
        record = rescore.samples.get(sample_part)
        if record is None:
            return f"The sample names rescore {name}, which has no record of it."
        if any(step.record is record for step in chain):
            return f"The sample's rescores name each other in a loop at {name}."
        chain.append(_RescoreStep(rescore.start.action, record))
        ref = record.built_on
    return chain[::-1]


def _rescored(sample: EvalSample, step: _RescoreStep) -> EvalSample:
    """The sample after one rescore, as ``inspect score`` changes it."""
    return sample.model_copy(
        update={
            "scores": _get_updated_scores(sample, step.record.scores, step.action),
            "events": _get_updated_events(sample, step.record.events, step.action),
        }
    )


def _earlier_attempt(
    evals: Mapping[str, _StoredEval], eval_id: str | None, sample_part: str
) -> tuple[str, _FinalAttempt] | str | None:
    """The nearest earlier eval that closed a reused sample, and its last closed attempt.

    A retry of a retry reuses the sample from the first retry, which reused
    it in turn. A retry that stopped running the sample keeps the copy it
    reused, so the search goes past it. It stops at an eval whose records
    are not checked and that closed the sample itself, and returns why the
    sample cannot be compared. None: no earlier eval closed the sample.
    """
    found = next(
        (
            prior_id
            for prior_id in _prior_evals(evals, eval_id)
            if sample_part in evals[prior_id].final_attempts
            or sample_part in evals[prior_id].unchecked_closed
        ),
        None,
    )
    if found is None:
        return None
    if sample_part not in evals[found].final_attempts:
        return (
            f"In the .eval file, reused from {found}/{sample_part}, which is not "
            f"compared: the records of {found} are not checked (see its "
            "unreadable_record or missing_start finding)."
        )
    return found, evals[found].final_attempts[sample_part]


def _unchecked(stored: _StoredEval) -> bool:
    """Whether the eval's records are not checked (``_unchecked_eval``)."""
    return any(
        f.kind in ("unreadable_record", "missing_start") for f in stored.findings
    )


def _prior_evals(
    evals: Mapping[str, _StoredEval], eval_id: str | None
) -> Iterator[str]:
    """``eval_id``, then each eval its start record's prior eval id leads to."""
    seen: set[str] = set()
    while eval_id is not None and eval_id in evals and eval_id not in seen:
        seen.add(eval_id)
        yield eval_id
        eval_id = evals[eval_id].prior_eval_id


def _same_json(lhs: Any, rhs: Any) -> bool:
    """Whether two JSON values are the same JSON text.

    Unlike ``==``, NaN equals NaN, and 1, 1.0 and true differ.
    """
    return json.dumps(lhs, sort_keys=True) == json.dumps(rhs, sort_keys=True)


class _EvalFileSamples(NamedTuple):
    """The samples of a .eval file, by ``<sample-id>.<epoch>``."""

    summaries: set[str]
    """From the sample summaries (which the viewer lists)."""
    members: set[str]
    """From the names of the sample members of the zip (which a full read
    returns), not the ids in the sample JSON: a member added under a new name
    can hold a stored sample's id."""
    other_members: list[str]
    """Names of ``samples/*.json`` members the eval does not write (not
    ``_sample_filename`` of the id and epoch in the name): a full read
    returns them too, and they are not compared."""


def _eval_file_samples(eval_file: str) -> _EvalFileSamples:
    """The .eval file's samples, from its summaries and its members.

    Both, since an edit can add to one only.
    """

    async def read_names() -> list[str]:
        async with AsyncFilesystem() as fs:
            entries = await AsyncZipReader(fs, eval_file).entries()
        return [e.filename for e in entries.entries]

    # the members a full read loads; a re-logged sample repeats its name
    names = list(
        dict.fromkeys(
            name
            for name in run_coroutine(read_names())
            if name.startswith(f"{SAMPLES_DIR}/") and name.endswith(".json")
        )
    )
    keys = {name: _sample_key(name) for name in names}
    canonical = {
        name: key
        for name, key in keys.items()
        if key is not None and _sample_filename(key.sample_id, key.epoch) == name
    }
    return _EvalFileSamples(
        {
            sample_key_part(s.id, s.epoch)
            for s in read_eval_log_sample_summaries(eval_file)
        },
        {sample_key_part(k.sample_id, k.epoch) for k in canonical.values()},
        [name for name in names if name not in canonical],
    )


_R = TypeVar("_R", bound=BaseModel)


def _parse_record(record_type: type[_R], key: str, body: bytes) -> _R:
    """Parse a record of store format version 1 to ``STORE_VERSION``.

    Validates the parsed JSON, not the body: pydantic's JSON parser stops at
    about 200 nested containers, fewer than a record the writer stores can
    hold.

    Raises:
       NewerStoreVersionError: The record has a later version.
       UnreadableRecordError: The record is not a ``record_type`` of a
          version from 1 to ``STORE_VERSION``.
    """
    try:
        data = json.loads(body)
        version = data.get("version") if isinstance(data, dict) else None
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise ValueError(f"{json.dumps(version)} is not a store format version.")
        if version <= STORE_VERSION:
            return record_type.model_validate(data)
    except Exception as ex:
        raise UnreadableRecordError(f"Cannot parse record {key}: {ex}") from ex
    raise NewerStoreVersionError(
        f"Record {key} has store format version {version}. This inspect_ai "
        f"reads versions up to {STORE_VERSION}: upgrade inspect_ai to check it."
    )


def _record_type(key: str) -> type[_EvalRecord] | None:
    """The record type a key under an eval holds, or None if the eval never writes the key."""
    match key.split("/"):
        case [_, "start"]:
            return StartRecord
        case [_, "closing"]:
            return EvalClosingRecord
        case [_, _, attempt, "closing"] if attempt.isdecimal():
            return SampleClosingRecord
        case [_, _, attempt, "resume"] if attempt.isdecimal():
            return ResumeRecord
        case [_, _, attempt, last] if (
            attempt.isdecimal()
            and last.startswith(f"{CHECKPOINT}-")
            and last.removeprefix(f"{CHECKPOINT}-").isdecimal()
        ):
            return CheckpointRecord
        case [_, _, attempt, seq] if attempt.isdecimal() and seq.isdigit():
            return SampleRecord
        case _:
            return None


def _event_version_problems(
    records: list[SampleRecord],
) -> Iterator[tuple[FindingKind, str]]:
    """Event versions written after a boundary stored the event complete."""
    stored_complete: dict[str, int] = {}
    for record in records:
        completed_here: dict[str, int] = {}
        for row in record.rows.events:
            event = json.loads(row.data)
            if row.event_id in stored_complete:
                yield (
                    "late_event_version",
                    f"Record {record.seq}: new version of {event.get('event')} "
                    f"event {row.event_id}, stored complete in record "
                    f"{stored_complete[row.event_id]}.",
                )
            if not event.get("pending"):
                completed_here.setdefault(row.event_id, record.seq)
        stored_complete = {**completed_here, **stored_complete}


def _rebuild_rows(records: list[SampleRecord]) -> BufferRows:
    return BufferRows(
        events=[row for r in records for row in r.rows.events],
        attachments=[row for r in records for row in r.rows.attachments],
        message_pool=[row for r in records for row in r.rows.message_pool],
        call_pool=[row for r in records for row in r.rows.call_pool],
    )


def rebuild_events(records: list[SampleRecord]) -> list[Event]:
    """Rebuild a sample's events from its records, with attachments resolved.

    Uses the code inspect_ai uses to log a sample whose events were evicted
    from memory: the rows go into a sample buffer, which is read back with
    ``open_sample_history`` and ``materialize_streaming_sample``. The events
    match a logged sample's read with ``resolve_attachments="full"``.
    """
    base = mark_attachments_resolved(
        EvalSample(id="rebuild", epoch=1, input="", target=""), "full"
    )
    with tempfile.TemporaryDirectory() as tmp:
        db = SampleBufferDatabase(
            location=str(Path(tmp) / "rebuild.eval"), db_dir=Path(tmp)
        )
        try:
            db.insert_sample_rows(base.id, base.epoch, _rebuild_rows(records))
            with db.open_sample_history(base.id, base.epoch) as history:
                return materialize_streaming_sample(base, history).events
        finally:
            db.cleanup()


class _EventDifference(NamedTuple):
    message: str
    diff: str | None
    """Unified diff of the first differing event's JSON, store to .eval."""


def _compare_events(
    logged: EvalSample, expected: list[Event]
) -> _EventDifference | None:
    """The first difference between the logged events and the expected ones, if any."""
    logged_events = [e.model_dump(mode="json") for e in logged.events]
    stored_events = [e.model_dump(mode="json") for e in expected]
    for index, (lhs, rhs) in enumerate(zip(logged_events, stored_events)):
        if not _same_json(lhs, rhs):
            fields = sorted(
                k
                for k in lhs.keys() | rhs.keys()
                if not _same_json(lhs.get(k), rhs.get(k))
            )
            return _EventDifference(
                f"Event {index} ({rhs.get('event')} {rhs.get('uuid')}) differs in "
                f"{fields}.",
                _event_diff(rhs, lhs),
            )
    if len(logged_events) != len(stored_events):
        return _EventDifference(
            f".eval has {len(logged_events)} events, the store has "
            f"{len(stored_events)}.",
            None,
        )
    return None


def _event_diff(stored: dict[str, Any], logged: dict[str, Any]) -> str:
    """Unified diff of an event's JSON, from the store's version to the .eval file's.

    At most ``_MAX_DIFF_LINES`` lines, then a line that counts the rest,
    and each line cut to ``_MAX_DIFF_LINE_CHARS`` characters.
    """
    lines = list(
        difflib.unified_diff(
            json.dumps(stored, indent=2, sort_keys=True).splitlines(),
            json.dumps(logged, indent=2, sort_keys=True).splitlines(),
            "store",
            ".eval",
            n=2,
            lineterm="",
        )
    )
    rest = len(lines) - _MAX_DIFF_LINES
    return "\n".join(
        [
            *(_cut_line(line) for line in lines[:_MAX_DIFF_LINES]),
            *([f"... {rest} more lines"] if rest > 0 else []),
        ]
    )


def _cut_line(line: str) -> str:
    rest = len(line) - _MAX_DIFF_LINE_CHARS
    return (
        line
        if rest <= 0
        else f"{line[:_MAX_DIFF_LINE_CHARS]}... ({rest} more characters)"
    )


_MAX_DIFF_LINES = 40
_MAX_DIFF_LINE_CHARS = 200
