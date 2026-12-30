from decimal import Decimal
from functools import partial
from logging import getLogger
from typing import IO, Any, get_args

import ijson  # type: ignore
from ijson import IncompleteJSONError
from ijson.backends.python import UnexpectedSymbol  # type: ignore
from pydantic import BaseModel, Field
from pydantic_core import from_json
from typing_extensions import override

from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.atomic_write import atomic_write_bytes
from inspect_ai._util.constants import (
    LOG_SCHEMA_VERSION,
    get_deserializing_context,
)
from inspect_ai._util.error import EvalError
from inspect_ai._util.file import absolute_file_path, file, filesystem, local_path
from inspect_ai._util.json import (
    is_ijson_float_overflow_error,
    is_ijson_int_overflow_error,
    is_ijson_nan_inf_error,
)
from inspect_ai._util.trace import trace_action

from .._condense import condensed_sample_summary, escape_literal_refs
from .._config_update import ConfigUpdate
from .._edit import LogUpdate
from .._log import (
    EvalLog,
    EvalPlan,
    EvalResults,
    EvalSample,
    EvalSampleReductions,
    EvalSampleSummary,
    EvalSpec,
    EvalStats,
    EvalStatus,
    sort_samples,
)
from .._resolve import rebind_sample_timelines, resolve_sample_events_data
from .eval import _s3_bucket_and_key, _write_s3
from .file import FileRecorder, write_local_snapshot
from .recorder import SampleRecordKey, exclude_sample_fields

logger = getLogger(__name__)


class JSONRecorder(FileRecorder):
    @override
    @classmethod
    def handles_location(cls, location: str) -> bool:
        return location.endswith(".json")

    @override
    @classmethod
    def handles_bytes(cls, first_bytes: bytes) -> bool:
        return first_bytes[:1] == b"{"

    @override
    def default_log_buffer(self, sample_count: int, high_throughput: bool) -> int:
        if high_throughput:
            # High-throughput: flush ~10 times over the run
            return max(10, sample_count // 10)
        else:
            # we write the entire file in one shot and the files can
            # get fairly large (> 100MB) so we are a bit more sparing
            # for remote filesystem writes
            if self.is_local():
                return 10
            else:
                return 100

    class JSONLogFile(BaseModel):
        file: str
        data: EvalLog
        # whether a flush has written the destination file (so a discard of a
        # never-finished log knows to remove it)
        written: bool = False
        # Per-sample summaries cached as samples are logged. Computing a
        # summary is expensive for large samples (thin_data runs
        # textwrap.shorten / JSON size probes over full-size fields), and
        # `sample_summaries` is polled by the control channel — recomputing
        # over the whole in-memory log on every request stalls the event loop.
        summaries: list[EvalSampleSummary] = Field(default_factory=list)
        # the latest record per (id, epoch), so the common append and the
        # per-sample lookup (`buffered_sample`, called for every planned key
        # by a seeded retry's reuse sweep) stay O(1) and only a re-log of an
        # existing key pays for superseding it in the ordered lists
        samples_by_key: dict[SampleRecordKey, EvalSample] = Field(default_factory=dict)

    def __init__(
        self,
        log_dir: str,
        suffix: str = ".json",
        fs_options: dict[str, Any] | None = None,
    ):
        # call super
        super().__init__(log_dir, suffix, fs_options)

        # each eval has a unique key (created from run_id and task name/version)
        # which we use to track the output path, accumulated data, and event counter
        self.data: dict[str, JSONRecorder.JSONLogFile] = {}

    @override
    async def log_init(self, eval: EvalSpec, location: str | None = None) -> str:
        # initialize file log for this eval
        # compute an absolute path if it's a relative ref
        # (so that the writes go to the correct place even
        # if the working directory is switched for a task)
        file = location or absolute_file_path(self._log_file_path(eval))

        # compute an absolute path if it's a relative ref
        # (so that the writes go to the correct place even
        # if the working directory is switched for a task)
        self.data[self._log_file_key(eval)] = JSONRecorder.JSONLogFile(
            file=file, data=EvalLog(eval=eval)
        )

        # attempt to
        return file

    @override
    def destination_written(self, eval: EvalSpec) -> bool:
        log = self.data.get(self._log_file_key(eval))
        if log is None:
            raise RuntimeError(
                f"No log in progress for eval {eval.eval_id} "
                "(finished, discarded, or never initialised)"
            )
        return log.written

    @override
    async def log_start(self, eval: EvalSpec, plan: EvalPlan) -> None:
        log = self.data[self._log_file_key(eval)]
        log.data.plan = plan

    @override
    async def log_sample(
        self, eval: EvalSpec, sample: EvalSample, *, write_through: bool = False
    ) -> None:
        # write_through is ignored: the .json format holds the whole log in
        # memory for its lifetime by design, so there is no cheaper local
        # tier to write into (no regression, no benefit).
        log = self.data[self._log_file_key(eval)]
        if log.data.samples is None:
            log.data.samples = []
        # a re-log of the same (id, epoch) supersedes the earlier record — a
        # requeued sample's re-run, or a retry re-running a prior attempt's
        # errored sample that seeded this log — matching the .eval readers'
        # last-entry-wins rule rather than listing the sample twice
        key = SampleRecordKey(str(sample.id), sample.epoch)
        if key in log.samples_by_key:
            log.data.samples = [
                s
                for s in log.data.samples
                if SampleRecordKey(str(s.id), s.epoch) != key
            ]
            log.summaries = [
                s for s in log.summaries if SampleRecordKey(str(s.id), s.epoch) != key
            ]
        log.samples_by_key[key] = sample
        log.data.samples.append(sample)
        log.summaries.append(condensed_sample_summary(sample))

    @override
    async def sample_summaries(self, eval: EvalSpec) -> list[EvalSampleSummary] | None:
        log = self.data.get(self._log_file_key(eval))
        if log is None:
            return None
        return list(log.summaries)

    @override
    async def buffered_sample(
        self,
        eval: EvalSpec,
        id: str | int,
        epoch: int,
        *,
        exclude_fields: set[str] | None = None,
    ) -> EvalSample | None:
        # The whole in-memory log (full samples, events included) is retained
        # until log_finish, so this is gap-free and ahead of disk for the entire
        # run — the counterpart to sample_summaries for whole samples.
        log = self.data.get(self._log_file_key(eval))
        if log is None:
            return None
        sample = log.samples_by_key.get(SampleRecordKey(str(id), epoch))
        if sample is None:
            return None
        # a seeded prior record is stored condensed (log_seed re-logs
        # condense_sample output) with its model-event inputs pooled in
        # events_data; serve it resolved, as the .eval recorder's read and this
        # recorder's log_finish do, so the reuse sweep's callbacks and the
        # control channel see populated ModelEvent.input. A live completion is
        # stored whole and passes through unchanged (no events_data to resolve)
        return rebind_sample_timelines(
            resolve_sample_events_data(exclude_sample_fields(sample, exclude_fields))
        )

    @override
    async def log_config_update(self, eval: EvalSpec, update: ConfigUpdate) -> None:
        # accumulate on the in-memory log; it hits disk at the next flush /
        # log_finish like everything else in this format (weaker crash
        # durability than .eval, consistent with the format's general story)
        log = self.data[self._log_file_key(eval)]
        if log.data.config_updates is None:
            log.data.config_updates = []
        log.data.config_updates.append(update)

    @override
    async def log_finish(
        self,
        eval: EvalSpec,
        status: EvalStatus,
        stats: EvalStats,
        results: EvalResults | None,
        reductions: list[EvalSampleReductions] | None,
        error: EvalError | None = None,
        header_only: bool = False,
        invalidated: bool = False,
        log_updates: list[LogUpdate] | None = None,
        config_updates: list[ConfigUpdate] | None = None,
        total_samples: int | None = None,
    ) -> EvalLog:
        await self.close_seed_source(eval)
        log = self.data[self._log_file_key(eval)]
        log.data.status = status
        log.data.stats = stats
        log.data.results = results
        log.data.invalidated = invalidated
        log.data.log_updates = log_updates
        # None means "not supplied" — keep the updates accumulated mid-run
        if config_updates is not None:
            log.data.config_updates = config_updates
        # same "not supplied" convention as config_updates
        if total_samples is not None:
            log.data.total_samples = total_samples
        log.data.recompute_tags_and_metadata()
        if error:
            log.data.error = error
        if reductions:
            log.data.reductions = reductions
        await self.write_log(log.file, log.data)
        log.data.location = log.file

        # stop tracking this data
        del self.data[self._log_file_key(eval)]

        # resolve condensed events data (input_refs/call_refs -> input/call)
        # so callers see fully populated ModelEvent.input fields
        if log.data.samples:
            log.data.samples = [
                rebind_sample_timelines(resolve_sample_events_data(s))
                for s in log.data.samples
            ]

        # return the log
        return log.data

    @override
    async def log_prune(self, eval: EvalSpec, keys: set[SampleRecordKey]) -> None:
        log = self.data[self._log_file_key(eval)]

        def pruned(id: str | int, epoch: int) -> bool:
            return SampleRecordKey(str(id), epoch) in keys

        log.data.samples = [
            s for s in (log.data.samples or []) if not pruned(s.id, s.epoch)
        ]
        log.summaries = [s for s in log.summaries if not pruned(s.id, s.epoch)]
        log.samples_by_key = {
            key: sample for key, sample in log.samples_by_key.items() if key not in keys
        }

    @override
    async def log_discard(
        self, eval: EvalSpec, *, keep_destination: bool = False
    ) -> None:
        await self.close_seed_source(eval)
        log = self.data.pop(self._log_file_key(eval), None)
        # `written` only becomes true via this process's own flush, and
        # TaskLogger.init() never passes a pre-existing location to log_init,
        # so the rm below can only remove a file this attempt itself wrote.
        # TODO: sync fsspec rm blocks the event loop on remote log dirs; route
        # through AsyncFilesystem if it ever grows an rm helper (to_thread
        # over remote fsspec can deadlock — see AGENTS.md).
        if log is not None and log.written and not keep_destination:
            try:
                self.fs.rm(log.file)
            except FileNotFoundError:
                pass

    @override
    async def flush(self, eval: EvalSpec) -> None:
        log = self.data[self._log_file_key(eval)]
        # intermediate snapshot: skip fsync (see _write_log_impl)
        await self._write_log_impl(log.file, log.data, fsync=False)
        log.written = True

    @override
    @classmethod
    async def read_log(
        cls,
        location: str,
        header_only: bool = False,
        exclude_fields: set[str] | None = None,
    ) -> EvalLog:
        fs = filesystem(location)

        if header_only:
            # Fast path: header only
            try:
                log = _read_header_streaming(location)
                if fs.is_s3():
                    file_info = fs.info(location)
                    log.etag = file_info.etag
                return log
            # The Python JSON serializer supports NaN and Inf, however
            # this isn't technically part of the JSON spec. The json-stream
            # library shares this limitation, so if we fail with an
            # invalid character (or Unexpected symbol) then we move on and and parse w/ pydantic
            # (which does support NaN and Inf by default)
            except (ValueError, IncompleteJSONError, UnexpectedSymbol) as ex:
                if is_ijson_nan_inf_error(ex):
                    pass
                else:
                    raise ValueError(f"Unable to read log file: {location}") from ex

        # full reads (and fallback to streaming reads if they encounter invalid json characters)
        if fs.is_s3():
            # read content and get ETag such that they always match
            content, etag = await _s3_read_with_etag(location)
            raw_data = from_json(content)
        else:
            with file(location, "r") as f:
                raw_data = from_json(f.read())
            etag = None

        log = _parse_json_log(raw_data, header_only)
        log.location = location
        if etag:
            log.etag = etag

        return log

    @override
    @classmethod
    async def read_log_bytes(
        cls, log_bytes: IO[bytes], header_only: bool = False
    ) -> EvalLog:
        if header_only and log_bytes.seekable():
            # Stream the header as read_log does, stopping at the samples
            # array rather than reading the whole log into memory. The
            # header is parsed in two passes and the NaN/Inf fallback
            # re-reads from the start, so a non-seekable stream takes the
            # full read below.
            try:
                return _read_header_streaming_from(log_bytes, location="")
            except (ValueError, IncompleteJSONError, UnexpectedSymbol) as ex:
                if not is_ijson_nan_inf_error(ex):
                    raise
                log_bytes.seek(0)
        log = _parse_json_log(from_json(log_bytes.read()), header_only)
        # a stream has no location; don't keep one parsed from its content
        log.location = ""
        return log

    @override
    @classmethod
    async def write_log(
        cls,
        location: str,
        log: EvalLog,
        if_match_etag: str | None = None,
        header_only: bool = False,
    ) -> str | None:
        return await cls._write_log_impl(
            location, log, if_match_etag, header_only, fsync=True
        )

    @classmethod
    async def _write_log_impl(
        cls,
        location: str,
        log: EvalLog,
        if_match_etag: str | None = None,
        header_only: bool = False,
        *,
        fsync: bool,
    ) -> str | None:
        """Write the log, controlling durability of the local write.

        The public ``write_log`` always passes ``fsync=True`` (a caller
        writing a log expects it durable); intermediate ``flush()`` passes
        ``fsync=False`` for a skippable snapshot (see
        ``write_local_snapshot``).
        """
        if header_only:
            # header_only contract: do not let sample-level state from the
            # in-memory log reach disk. JSON has no in-place header swap, so
            # read the on-disk samples and reductions and graft them onto
            # the in-memory header before serializing. If the file doesn't
            # exist yet, clear samples / reductions so the result is truly
            # header-only.
            log = await cls._merge_disk_samples_for_header_only(location, log)

        fs = filesystem(location)
        # Standard write
        # get log as bytes (serialized on the event loop: the pydantic
        # log object may be mutated by concurrent coroutines, whereas
        # the resulting bytes are immutable and safe to hand to a thread)
        log_bytes = _json_log_bytes(log)

        if fs.is_s3():
            bucket, key = _s3_bucket_and_key(location)
            async with AsyncFilesystem() as async_fs:
                if if_match_etag is not None:
                    return await _write_s3(
                        async_fs,
                        bucket,
                        key,
                        log_bytes,
                        if_match_etag,
                        location,
                        logger,
                    )
                with trace_action(logger, "Log Write", location):
                    etag = await async_fs.write_file(location, log_bytes)
                if etag is None:
                    raise RuntimeError("S3 upload completed without returning an ETag")
                return etag

        with trace_action(logger, "Log Write", location):
            if fs.is_local():
                await write_local_snapshot(
                    location,
                    fsync,
                    partial(atomic_write_bytes, local_path(location), log_bytes, fsync),
                )
            else:
                with file(location, "wb") as f:
                    f.write(log_bytes)

        return None

    @classmethod
    async def _merge_disk_samples_for_header_only(
        cls, location: str, log: EvalLog
    ) -> EvalLog:
        """Return a copy of `log` whose samples come from the on-disk file.

        If the target doesn't exist, returns a copy with samples and
        reductions cleared so the resulting write is genuinely header-only.
        """
        fs = filesystem(location)
        if not fs.exists(location):
            return log.model_copy(
                update={"samples": None, "reductions": None}, deep=False
            )
        existing = await cls.read_log(location, header_only=False)
        return log.model_copy(
            update={
                "samples": existing.samples,
                "reductions": existing.reductions,
            },
            deep=False,
        )


def _read_json_log_stream(stream: IO[bytes]) -> EvalLog:
    """A whole ``.json`` log parsed from ``stream`` as the recorder parses it.

    Unlike :func:`inspect_ai.log.read_eval_log`, this adds nothing at read
    time: no sample-event resolution and no ``dataset.sample_ids`` filled
    in from the samples. An edit that rewrites the file must not persist
    those additions; the path-based header edit likewise grafts samples
    read by the recorder itself.
    """
    log = _parse_json_log(from_json(stream.read()), header_only=False)
    # a stream has no location; don't keep one parsed from its content
    log.location = ""
    return log


def _json_log_bytes(log: EvalLog) -> bytes:
    """The on-disk ``.json`` form of ``log``, as the recorder writes it.

    Samples are sorted (in place, as they can arrive out of order) and a
    resolved sample's literal reference text becomes attachments, since
    samples are written as they are. Callers that replace a ``.json`` log
    without going through the recorder — the viewer's rooted edit — use
    this so the file they persist is the recorder's format, byte for byte.
    """
    from inspect_ai.log._file import eval_log_json

    if log.samples:
        sort_samples(log.samples)
        samples = [escape_literal_refs(sample) for sample in log.samples]
        if any(a is not b for a, b in zip(samples, log.samples)):
            log = log.model_copy(update={"samples": samples})
    return eval_log_json(log)


def _validate_version(ver: int) -> None:
    if ver > LOG_SCHEMA_VERSION:
        raise ValueError(f"Unable to read version {ver} of log format.")


def _parse_json_log(raw_data: Any, header_only: bool) -> EvalLog:
    """Parse raw JSON data into an EvalLog, validating version and pruning if header_only."""
    log = EvalLog.model_validate(raw_data, context=get_deserializing_context())

    # fail for unknown version
    _validate_version(log.version)

    # set the version to the schema version we'll be returning
    log.version = LOG_SCHEMA_VERSION

    # prune if header_only
    if header_only:
        # exclude samples
        log.samples = None

        # prune sample reductions
        if log.results is not None:
            log.results.sample_reductions = None
            log.reductions = None

    return log


async def _s3_read_with_etag(
    location: str,
) -> tuple[str, str]:
    """
    Read S3 file content and get ETag in a single operation.

    Returns:
        (content, etag) - etag is guaranteed to match content
    """
    bucket, key = _s3_bucket_and_key(location)

    async with AsyncFilesystem() as async_fs:
        s3_client = await async_fs.s3_client_async()
        response = await s3_client.get_object(Bucket=bucket, Key=key)
        content = await response["Body"].read()
        content = content.decode("utf-8")
        etag = response["ETag"].strip('"')  # S3 returns ETag with quotes

        return content, etag


def _scan_header_keys(f: IO[bytes]) -> tuple[int | None, str]:
    """Stream a JSON eval log's top-level keys, stopping at ``samples``.

    Reads only as far as the start of the (potentially huge) ``samples`` array
    and returns ``(version, last_header_field)`` — the log version and the name
    of the last header field seen. The second pass stops re-parsing once it has
    consumed ``last_header_field``, so it never has to materialize ``samples``.
    Consumes ``f``; callers re-parsing the same handle must ``seek(0)`` after.
    """
    version: int | None = None
    last_header_field = "stats"

    for prefix, event, value in ijson.parse(f):
        if (prefix, event) == ("version", "number"):
            version = value
        elif event == "map_key" and prefix == "":
            # Stop at the top-level `samples` key, which can be enormous. Break
            # *before* recording it: `samples` must not become last_header_field
            # or the second pass would have to materialize the whole array to
            # reach it. last_header_field stays the last real header field.
            if value == "samples":
                break
            last_header_field = value

    return version, last_header_field


def _read_header_values(
    f: IO[bytes], last_header_field: str, use_float: bool
) -> dict[str, Any]:
    """Parse top-level fields up to ``last_header_field``, stopping before samples."""
    values: dict[str, Any] = {}
    for k, v in ijson.kvitems(f, "", use_float=use_float):
        values[k] = v
        if k == last_header_field:
            break
    return values


def _decimals_to_float(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {k: _decimals_to_float(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decimals_to_float(v) for v in value]
    return value


def _read_header_streaming(log_file: str) -> EvalLog:
    with file(log_file, "rb") as f:
        return _read_header_streaming_from(f, location=log_file)


def _read_header_streaming_from(f: IO[bytes], location: str) -> EvalLog:
    # Do low-level parsing to get the version number and also
    # detect the presence of results or error sections
    version, last_header_field = _scan_header_keys(f)

    if version is None:
        raise ValueError("Unable to read version of log format.")

    _validate_version(version)
    version = LOG_SCHEMA_VERSION

    # Rewind the file to the beginning to re-parse the contents of fields
    f.seek(0)
    try:
        values = _read_header_values(f, last_header_field, use_float=True)
    except (ValueError, IncompleteJSONError) as ex:
        # ijson's C backend rejects numbers beyond int64 or a double when
        # use_float=True. Without it, integers of any size parse exactly
        # and other numbers parse as Decimal.
        if not (is_ijson_int_overflow_error(ex) or is_ijson_float_overflow_error(ex)):
            raise
        f.seek(0)
        values = _decimals_to_float(
            _read_header_values(f, last_header_field, use_float=False)
        )

    invalidated = False
    status: EvalStatus | None = None
    eval: EvalSpec | None = None
    plan: EvalPlan | None = None
    results: EvalResults | None = None
    stats: EvalStats | None = None
    error: EvalError | None = None
    log_updates: list[LogUpdate] | None = None
    config_updates: list[ConfigUpdate] | None = None
    total_samples: int | None = None
    for k, v in values.items():
        if k == "status":
            assert v in get_args(EvalStatus)
            status = v
        elif k == "invalidated":
            invalidated = v
        elif k == "eval":
            eval = EvalSpec.model_validate(v, context=get_deserializing_context())
        elif k == "plan":
            plan = EvalPlan.model_validate(v, context=get_deserializing_context())
        elif k == "results":
            results = EvalResults.model_validate(v)
        elif k == "stats":
            stats = EvalStats.model_validate(v)
        elif k == "error":
            error = EvalError.model_validate(v)
        elif k == "log_updates":
            log_updates = [LogUpdate.model_validate(u) for u in v]
        elif k == "config_updates":
            config_updates = [ConfigUpdate.model_validate(u) for u in v]
        elif k == "total_samples":
            if v is not None:
                assert isinstance(v, int), "'total_samples' must be an int or null"
            total_samples = v

    assert status, "Must encounter a 'status'"
    assert eval, "Must encounter a 'eval'"
    assert plan, "Must encounter a 'plan'"
    assert stats, "Must encounter a 'stats'"

    return EvalLog(
        eval=eval,
        plan=plan,
        results=results,
        stats=stats,
        status=status,
        invalidated=invalidated,
        log_updates=log_updates,
        config_updates=config_updates,
        version=version,
        error=error,
        total_samples=total_samples,
        location=location,
    )
