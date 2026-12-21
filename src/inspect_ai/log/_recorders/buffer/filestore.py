import errno
import hashlib
import os
import re
import stat
import tempfile
import weakref
from collections.abc import Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass
from functools import partial
from io import BytesIO
from logging import getLogger
from pathlib import Path
from typing import IO, TYPE_CHECKING, Annotated, Any, Literal, TypeAlias
from urllib.parse import urlparse
from zipfile import ZipFile

import anyio
from pydantic import BaseModel, ConfigDict, Field
from typing_extensions import NotRequired, TypedDict, override

from inspect_ai._display.core.display import TaskDisplayMetric
from inspect_ai._util._async import tg_collect, unwrap_exception_group
from inspect_ai._util.asyncfiles import (
    AsyncFilesystem,
    is_s3_filename,
    s3_bucket_and_key,
)
from inspect_ai._util.constants import DEFAULT_LOG_SHARED, EVAL_LOG_FORMAT
from inspect_ai._util.file import FileSystem, basename, dirname, filesystem, open_file
from inspect_ai._util.json import to_json_safe, to_json_str_safe
from inspect_ai._util.nofollow import open_dir, same_entry, write_via_temp
from inspect_ai._util.zipfile import zipfile_compress_kwargs
from inspect_ai.log._file import read_eval_log_async

from ..._log import EvalSampleSummary
from .types import (
    SampleBuffer,
    SampleData,
    Samples,
    TranscriptEventSink,
    parse_sample_metadata,
)

if TYPE_CHECKING:
    from .history import SampleHistory


logger = getLogger(__name__)


class Segment(TypedDict):
    # Not a BaseModel: a manifest holds tens of thousands of these, and each
    # model is two GC-tracked objects where a dict of scalars is tracked none.
    id: int
    last_event_id: int
    last_attachment_id: int
    # Absent in manifests written before #3681. Pydantic fills the default on
    # validation, so a legacy manifest is rewritten with them present; only
    # hand-built segments can lack the keys, hence .get() at the read sites.
    last_message_pool_id: NotRequired[Annotated[int, Field(default=0)]]
    last_call_pool_id: NotRequired[Annotated[int, Field(default=0)]]


# A segment scoped to one sample's contribution. Identical shape, so this is an
# alias: narrow the union below on `isinstance(x, dict)`, never on SampleSegment
# -- isinstance against a TypedDict raises TypeError.
SampleSegment: TypeAlias = Segment

# Manifests written before #4207 store a bare segment id here instead.
SampleSegmentEntry: TypeAlias = int | SampleSegment


class SegmentFile(BaseModel):
    id: str | int
    epoch: int
    data: SampleData


class SampleManifest(BaseModel):
    summary: EvalSampleSummary
    segments: list[SampleSegmentEntry] = Field(default_factory=list)
    metadata_hash: str | None = None
    store_hash: str | None = None
    """The final store's hash, once the sample completed (written by newer versions)."""


class Manifest(BaseModel):
    model_config = ConfigDict(ser_json_inf_nan="constants")

    metrics: list[TaskDisplayMetric] = Field(default_factory=list)
    samples: list[SampleManifest] = Field(default_factory=list)
    segments: list[Segment] = Field(default_factory=list)


def _find_sample(
    manifest: Manifest, id: str | int, epoch: int
) -> SampleManifest | None:
    # `Sample.id` is `int | str` and the type as written round-trips through
    # the manifest, so the manifest may carry either form. URL handlers always
    # pass `id` as `str`; compare in string form so both directions match.
    id_str = str(id)
    return next(
        (
            s
            for s in manifest.samples
            if str(s.summary.id) == id_str and s.summary.epoch == epoch
        ),
        None,
    )


def sample_segment_id(segment: SampleSegmentEntry) -> int:
    return segment if isinstance(segment, int) else segment["id"]


def sample_segment_cursor(
    segment: SampleSegmentEntry, segments_by_id: dict[int, Segment]
) -> Segment | None:
    if isinstance(segment, dict):
        return segment
    return segments_by_id.get(segment)


def segments_for_sample_cursor(
    manifest: Manifest,
    sample: SampleManifest,
    *,
    after_event_id: int | None,
    after_attachment_id: int | None,
    after_message_pool_id: int | None,
    after_call_pool_id: int | None,
) -> list[Segment]:
    """Return segments for `sample` that can contain data newer than the cursors.

    OR-logic across cursor types: a segment qualifies if any of its
    last_*_id values exceeds the corresponding cursor. Over-inclusive
    by design; individual items must be post-filtered by the caller.
    Legacy integer entries fall back to global segment maxima. That preserves
    compatibility but can over-include old co-batched manifests.

    Cursors are floored at 0 because SQL AUTOINCREMENT ids start at 1,
    so a cursor of `None`, `-1`, or `0` are equivalent: "no items of
    this type seen". A segment whose `last_*_id` is `0` (the writer's
    "no items of this type in this segment" sentinel; pool dimensions
    default to `0` per the Segment schema) then evaluates `0 > 0 = False`
    and drops out. Without the floor the initial client cursor of `-1`
    keeps every empty-pool segment qualifying forever, and the
    streaming viewer loops within `max-segments`.
    """
    after_event = max(0, after_event_id or 0)
    after_attachment = max(0, after_attachment_id or 0)
    after_message_pool = max(0, after_message_pool_id or 0)
    after_call_pool = max(0, after_call_pool_id or 0)

    segments_by_id = {s["id"]: s for s in manifest.segments}
    matching: list[Segment] = []
    seen_ids: set[int] = set()
    for sample_segment in sample.segments:
        segment_id = sample_segment_id(sample_segment)
        if segment_id in seen_ids:
            continue
        segment = segments_by_id.get(segment_id)
        if segment is None:
            continue
        cursor = segment if isinstance(sample_segment, int) else sample_segment
        if (
            cursor["last_event_id"] > after_event
            or cursor["last_attachment_id"] > after_attachment
            or cursor.get("last_message_pool_id", 0) > after_message_pool
            or cursor.get("last_call_pool_id", 0) > after_call_pool
        ):
            seen_ids.add(segment_id)
            matching.append(segment)

    return sorted(matching, key=lambda s: s["id"])


@dataclass(frozen=True)
class _SampleCursor:
    after_event_id: int | None
    after_attachment_id: int | None
    after_message_pool_id: int | None
    after_call_pool_id: int | None

    def segments(
        self, manifest: Manifest | None, id: str | int, epoch: int
    ) -> list[Segment] | None:
        if manifest is None:
            return None
        sample = _find_sample(manifest, id, epoch)
        if sample is None:
            return None
        return segments_for_sample_cursor(
            manifest,
            sample,
            after_event_id=self.after_event_id,
            after_attachment_id=self.after_attachment_id,
            after_message_pool_id=self.after_message_pool_id,
            after_call_pool_id=self.after_call_pool_id,
        )

    def merge(self, parts: Iterable[SampleData]) -> SampleData:
        # A segment qualifies if *any* cursor advanced. Drop already-seen
        # rows independently for each of the four tables.
        data = merge_sample_data(parts)
        events = self.after_event_id if self.after_event_id is not None else -1
        attachments = (
            self.after_attachment_id if self.after_attachment_id is not None else -1
        )
        messages = (
            self.after_message_pool_id if self.after_message_pool_id is not None else -1
        )
        calls = self.after_call_pool_id if self.after_call_pool_id is not None else -1
        data.events = [e for e in data.events if e.id > events]
        data.attachments = [a for a in data.attachments if a.id > attachments]
        data.message_pool = [m for m in data.message_pool if m.id > messages]
        data.call_pool = [c for c in data.call_pool if c.id > calls]
        return data


@dataclass(frozen=True)
class SegmentLocation:
    """Location of a segment zip and the member to read from it."""

    id: int
    path: str
    member_name: str


@dataclass(frozen=True)
class PendingSampleSegments:
    """Segments + manifest metadata needed to fulfill a pending-sample query."""

    segments: list[SegmentLocation]
    has_more: bool
    complete: bool


# Match the control CLI's segment limit, leaving room for other requests
# in AsyncFilesystem's shared 50-connection S3 pool.
_MAX_CONCURRENT_SEGMENTS = 32

MANIFEST = "manifest.json"
SAMPLE_METADATA_IN_SUMMARY = "summary"
SAMPLE_STORE_EMPTY = "empty"


def _is_s3_tagging_denied(ex: Exception) -> bool:
    """Whether a failed S3 write was rejected for lacking object-tagging permission.

    Tagging an object on write (the ``x-amz-tagging`` header) requires
    ``s3:PutObjectTagging`` in addition to ``s3:PutObject``. s3fs maps an S3
    ``AccessDenied`` to ``PermissionError`` and preserves the underlying botocore
    error (which names the denied action, e.g. ``PutObjectTagging``) on the
    exception chain. Match either signal without taking a botocore dependency.
    """
    seen: set[int] = set()
    cur: BaseException | None = ex
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, PermissionError):
            return True
        text = str(cur).lower()
        if "accessdenied" in text or "tagging" in text:
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def uses_pinned_buffer_directory(fs: FileSystem) -> bool:
    """Whether shared uploads write relative to an open run directory."""
    return os.name == "posix" and fs.is_local()


class SampleBufferFilestore(SampleBuffer):
    def __init__(
        self,
        location: str,
        *,
        create: bool = True,
        update_interval: int = DEFAULT_LOG_SHARED,
    ) -> None:
        self._fs = filesystem(location)
        self._dir = f"{sample_buffer_filestore_dir(location, self._fs)}{self._fs.sep}"
        self._posix = uses_pinned_buffer_directory(self._fs)
        self._create = create
        self._local: _PosixBufferDirectory | None = None
        self.update_interval = update_interval

        # Tag the ephemeral buffer objects synced to S3 (see _write_bytes for the
        # permission fallback).
        self._write_fs_options: dict[str, Any] = (
            {"s3_additional_kwargs": {"Tagging": "inspect-ephemeral=true"}}
            if urlparse(location).scheme == "s3"
            else {}
        )

        if create and not self._posix:
            self._fs.mkdir(self._dir, exist_ok=True)

            # place a file in the dir to force it to be created
            self._write_bytes(f"{self._dir}.keep", b"")

    def _local_directory(self) -> "_PosixBufferDirectory":
        if self._local is None:
            try:
                self._local = _PosixBufferDirectory(
                    Path(self._dir), create=self._create
                )
            except OSError as ex:
                if ex.errno in (errno.ENOTDIR, errno.ELOOP):
                    raise SharedBufferUnavailable(
                        f"Shared buffer requires real directories at {self._dir}: {ex}"
                    ) from ex
                if ex.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
                    raise SharedBufferUnavailable(
                        f"Cannot access shared buffer directory {self._dir}: {ex}"
                    ) from ex
                raise
        return self._local

    def verify_sync_directory(self) -> None:
        """Check that the pinned POSIX run directory is in place before an upload."""
        if self._posix:
            self._local_directory().verify()

    def _write_bytes(self, path: str, data: bytes) -> None:
        """Write bytes to the filestore, tagging S3 objects as ephemeral.

        S3 buffer objects are written with an ``inspect-ephemeral`` tag so they
        can be expired by an S3 lifecycle rule. Tagging on write requires the
        ``s3:PutObjectTagging`` permission in addition to ``s3:PutObject``; if a
        tagged write is denied for lacking it, disable tagging for the remainder
        of this session and retry untagged so shared-log sync keeps working (the
        objects simply won't be lifecycle-expirable by tag).
        """
        if self._posix:
            self._local_directory().write(path.removeprefix(self._dir), data)
            return
        try:
            with open_file(path, "wb", fs_options=self._write_fs_options) as f:
                f.write(data)
        except Exception as ex:
            if not self._write_fs_options or not _is_s3_tagging_denied(ex):
                raise
            logger.warning(
                "S3 object tagging denied when writing shared buffer objects "
                "(missing s3:PutObjectTagging?); continuing untagged for the rest "
                "of this session. Tag-based S3 lifecycle expiration will not apply "
                "to this run's buffer objects. (%s)",
                ex,
            )
            self._write_fs_options = {}
            with open_file(path, "wb") as f:
                f.write(data)

    def write_manifest(self, manifest: Manifest) -> None:
        # Machine-read only, so no indentation. Set here rather than in
        # to_json_safe, whose bytes are hashed for the eval-set task identifier.
        self._write_bytes(self._manifest_file(), to_json_safe(manifest, indent=None))

    def write_segment(self, id: int, files: list[SegmentFile]) -> None:
        # write the file locally
        with tempfile.NamedTemporaryFile(mode="wb", delete=False) as segment_file:
            name = segment_file.name
            with ZipFile(segment_file, mode="w", **zipfile_compress_kwargs) as zip:
                for sf in files:
                    zip.writestr(
                        segment_file_name(sf.id, sf.epoch),
                        to_json_str_safe(sf.data),
                    )
            segment_file.flush()
            os.fsync(segment_file.fileno())

        try:
            with open(name, "rb") as zf:
                self._write_bytes(f"{self._dir}{segment_name(id)}", zf.read())
        finally:
            os.unlink(name)

    def write_sample_metadata(
        self, id: str | int, epoch: int, metadata_hash: str, metadata: bytes
    ) -> None:
        self._write_bytes(
            self._sample_sidecar_file("metadata", id, epoch, metadata_hash), metadata
        )

    def write_sample_store(
        self, id: str | int, epoch: int, store_hash: str, store: bytes
    ) -> None:
        self._write_bytes(
            self._sample_sidecar_file("store", id, epoch, store_hash), store
        )

    def read_manifest(self) -> Manifest | None:
        if self._local is not None:
            return self._local.read_manifest()
        # `open_file` expands '?' and '*' in a key on some fsspec releases
        try:
            with self._fs.fs.open(self._manifest_file(), "rb") as f:
                contents = f.read()
                return Manifest.model_validate_json(contents)
        except FileNotFoundError:
            return None

    async def read_manifest_async(
        self, fs: AsyncFilesystem | None = None
    ) -> Manifest | None:
        """Read the manifest, returning None if the buffer disappeared."""
        if self._local is not None:
            return self._local.read_manifest()
        try:
            contents = await self._read_file(self._manifest_file(), fs)
        except FileNotFoundError:
            return None
        return Manifest.model_validate_json(contents)

    def read_segment_data(
        self, id: int, sample_id: str | int, epoch_id: int
    ) -> SampleData:
        segment_file = f"{self._dir}{segment_name(id)}"
        with self._fs.fs.open(segment_file, "rb") as f:
            return segment_sample_data(f, sample_id, epoch_id)

    async def read_segment_data_async(
        self,
        id: int,
        sample_id: str | int,
        epoch_id: int,
        fs: AsyncFilesystem | None = None,
    ) -> SampleData:
        """Read one sample's rows from a segment zip."""
        # A local zip can seek straight to the member without reading the
        # other samples batched into the segment.
        if self._fs.is_local():
            return self.read_segment_data(id, sample_id, epoch_id)
        contents = await self._read_file(f"{self._dir}{segment_name(id)}", fs)
        return segment_sample_data(BytesIO(contents), sample_id, epoch_id)

    def read_sample_metadata(
        self,
        id: str | int,
        epoch: int,
        manifest: Manifest | None = None,
    ) -> dict[str, Any] | None:
        manifest = manifest or self.read_manifest()
        if manifest is None:
            return None
        sample = _find_sample(manifest, id, epoch)
        if sample is None or sample.metadata_hash is None:
            return None
        if sample.metadata_hash == SAMPLE_METADATA_IN_SUMMARY:
            return sample.summary.metadata
        try:
            with self._fs.fs.open(
                self._sample_sidecar_file("metadata", id, epoch, sample.metadata_hash),
                "rb",
            ) as f:
                contents = f.read()
            actual_hash = hashlib.sha256(contents).hexdigest()
            if actual_hash != sample.metadata_hash:
                raise ValueError(
                    f"sample metadata hash mismatch for id={id} epoch={epoch}"
                )
            return parse_sample_metadata(contents, id=id, epoch=epoch)
        except (FileNotFoundError, ValueError) as ex:
            logger.warning(
                "Unable to read sample metadata for id=%s epoch=%s: %s",
                id,
                epoch,
                ex,
            )
            return None

    def read_sample_store(
        self,
        id: str | int,
        epoch: int,
        manifest: Manifest | None = None,
    ) -> dict[str, Any] | None:
        manifest = manifest or self.read_manifest()
        if manifest is None:
            return None
        sample = _find_sample(manifest, id, epoch)
        if sample is None or sample.store_hash is None:
            return None
        if sample.store_hash == SAMPLE_STORE_EMPTY:
            return {}
        try:
            with self._fs.fs.open(
                self._sample_sidecar_file("store", id, epoch, sample.store_hash), "rb"
            ) as f:
                contents = f.read()
            if hashlib.sha256(contents).hexdigest() != sample.store_hash:
                raise ValueError(
                    f"sample store hash mismatch for id={id} epoch={epoch}"
                )
            return parse_sample_metadata(contents, id=id, epoch=epoch, field="store")
        except (FileNotFoundError, ValueError) as ex:
            logger.warning(
                "Unable to read sample store for id=%s epoch=%s: %s", id, epoch, ex
            )
            return None

    def iter_sample_segments(
        self,
        id: str | int,
        epoch: int,
        manifest: Manifest,
    ) -> Iterator[tuple[int, SampleData]]:
        """Yield (segment_id, data) for each segment of a sample.

        Segments that fail to read (missing, corrupt) are logged as
        warnings and skipped.

        Args:
            id: Sample id.
            epoch: Sample epoch.
            manifest: The parsed manifest (avoids re-reading it per call).

        Yields:
            Tuples of (segment_id, SampleData) for each successfully read
            segment, in segment-id order.
        """
        sample = _find_sample(manifest, id, epoch)
        if sample is None:
            return

        sample_segment_ids = {sample_segment_id(segment) for segment in sample.segments}
        for segment in sorted(manifest.segments, key=lambda s: s["id"]):
            segment_id = segment["id"]
            if segment_id not in sample_segment_ids:
                continue
            try:
                data = self.read_segment_data(segment_id, id, epoch)
                yield (segment_id, data)
            except Exception as ex:
                logger.warning(f"Skipping segment {segment_id}: {ex}")

    @override
    def cleanup(self) -> None:
        directory = self._local
        if self._posix and self._create and directory is None:
            return  # A queued writer has never published anything.
        if cleanup_sample_buffer_filestore(self._dir, self._fs, directory=directory):
            self._local = None

    @classmethod
    @override
    def running_tasks(cls, log_dir: str) -> list[str] | None:
        buffer_dir = Path(sample_buffer_dir(log_dir))
        if buffer_dir.exists():
            return [
                f"{path.name}.{EVAL_LOG_FORMAT}"
                for path in buffer_dir.iterdir()
                if path.is_dir()
            ]
        else:
            return None

    @override
    def get_samples(
        self, etag: str | None = None
    ) -> Samples | Literal["NotModified"] | None:
        # get the etag on the filestore
        try:
            info = self._fs.info(self._manifest_file())
            fs_etag = info.etag or f"{info.mtime}{info.size}"
        except FileNotFoundError:
            return None

        # if the etag matches then return not modified
        if etag == fs_etag:
            return "NotModified"

        # read the manifest
        manifest = self.read_manifest()
        if manifest is None:
            return None

        # provide samples + etag from the manifest
        return Samples(
            samples=[sm.summary for sm in manifest.samples],
            metrics=manifest.metrics,
            refresh=self.update_interval,
            etag=fs_etag,
        )

    @override
    def get_sample_data(
        self,
        id: str | int,
        epoch: int,
        after_event_id: int | None = None,
        after_attachment_id: int | None = None,
        after_message_pool_id: int | None = None,
        after_call_pool_id: int | None = None,
    ) -> SampleData | None:
        cursor = _SampleCursor(
            after_event_id=after_event_id,
            after_attachment_id=after_attachment_id,
            after_message_pool_id=after_message_pool_id,
            after_call_pool_id=after_call_pool_id,
        )
        segments = cursor.segments(self.read_manifest(), id, epoch)
        if segments is None:
            return None

        try:
            return cursor.merge(
                self.read_segment_data(segment["id"], id, epoch) for segment in segments
            )
        except FileNotFoundError:
            # The sample may have completed since we read the manifest.
            return None

    @override
    async def get_sample_data_async(
        self,
        id: str | int,
        epoch: int,
        after_event_id: int | None = None,
        after_attachment_id: int | None = None,
        after_message_pool_id: int | None = None,
        after_call_pool_id: int | None = None,
    ) -> SampleData | None:
        cursor = _SampleCursor(
            after_event_id=after_event_id,
            after_attachment_id=after_attachment_id,
            after_message_pool_id=after_message_pool_id,
            after_call_pool_id=after_call_pool_id,
        )
        async with AsyncFilesystem() as fs:
            segments = cursor.segments(await self.read_manifest_async(fs), id, epoch)
            if segments is None:
                return None

            limiter = anyio.CapacityLimiter(_MAX_CONCURRENT_SEGMENTS)

            async def read(segment: Segment) -> SampleData:
                async with limiter:
                    return await self.read_segment_data_async(
                        segment["id"], id, epoch, fs
                    )

            # A missing segment cancels sibling reads. Keep concurrent errors
            # visible even if the missing segment failed first.
            with unwrap_exception_group():
                try:
                    parts = await tg_collect(
                        (partial(read, segment) for segment in segments),
                        exception_group=True,
                    )
                except* FileNotFoundError:
                    parts = None

            return cursor.merge(parts) if parts is not None else None

    @override
    def get_sample_metadata(self, id: str | int, epoch: int) -> dict[str, Any] | None:
        return self.read_sample_metadata(id, epoch)

    @override
    def get_sample_store(self, id: str | int, epoch: int) -> dict[str, Any] | None:
        return self.read_sample_store(id, epoch)

    @override
    def sample_event_count(self, id: str | int, epoch: int) -> int:
        raise NotImplementedError("Sample history is only available for buffer DBs")

    @override
    def sample_has_event(self, id: str | int, epoch: int, event_id: str) -> bool:
        raise NotImplementedError("Sample history is only available for buffer DBs")

    @override
    def export_transcript_events(
        self, id: str | int, epoch: int, transcript_store: TranscriptEventSink
    ) -> int:
        raise NotImplementedError("Sample history is only available for buffer DBs")

    @override
    def open_sample_history_tail(
        self,
        id: str | int,
        epoch: int,
        n: int,
    ) -> AbstractContextManager["SampleHistory"]:
        raise NotImplementedError("Sample history is only available for buffer DBs")

    @override
    def open_sample_history_from(
        self,
        id: str | int,
        epoch: int,
        start: int,
        limit: int | None = None,
    ) -> AbstractContextManager["SampleHistory"]:
        raise NotImplementedError("Sample history is only available for buffer DBs")

    @override
    def open_sample_history(
        self,
        id: str | int,
        epoch: int,
    ) -> AbstractContextManager["SampleHistory"]:
        raise NotImplementedError("Sample history is only available for buffer DBs")

    def get_pending_segments(
        self,
        id: str | int,
        epoch: int,
        *,
        after_event_id: int | None = None,
        after_attachment_id: int | None = None,
        after_message_pool_id: int | None = None,
        after_call_pool_id: int | None = None,
        max_segments: int | None = None,
        tail: bool = False,
    ) -> PendingSampleSegments | None:
        """Return segment locations + metadata for a pending-sample query.

        Returns None when the manifest is missing or the requested sample is
        not in the manifest. With `max_segments >= 0`, the result is truncated
        and `has_more` is set; otherwise all eligible segments are returned
        and `has_more` is False.

        With `tail=True`, the truncation takes the last `max_segments` segments
        instead of the first; `has_more` is always False so a "show recent then
        follow" caller can drop in mid-stream without cursor management.
        """
        manifest = self.read_manifest()
        if manifest is None:
            return None

        sample = _find_sample(manifest, id, epoch)
        if sample is None:
            return None

        all_segments = segments_for_sample_cursor(
            manifest,
            sample,
            after_event_id=after_event_id,
            after_attachment_id=after_attachment_id,
            after_message_pool_id=after_message_pool_id,
            after_call_pool_id=after_call_pool_id,
        )
        if max_segments is not None and max_segments >= 0:
            segments = (
                all_segments[-max_segments:] if tail else all_segments[:max_segments]
            )
        else:
            segments = all_segments
        has_more = False if tail else len(segments) < len(all_segments)

        member_name = segment_file_name(sample.summary.id, sample.summary.epoch)
        locations = [
            SegmentLocation(
                id=seg["id"],
                path=f"{self._dir}{segment_name(seg['id'])}",
                member_name=member_name,
            )
            for seg in segments
        ]
        return PendingSampleSegments(
            segments=locations,
            has_more=has_more,
            complete=sample.summary.completed or False,
        )

    async def _read_file(self, path: str, fs: AsyncFilesystem | None) -> bytes:
        if fs is not None:
            return await fs.read_file(path)
        async with AsyncFilesystem() as afs:
            return await afs.read_file(path)

    def _manifest_file(self) -> str:
        return f"{self._dir}{MANIFEST}"

    def _sample_sidecar_file(
        self,
        kind: Literal["metadata", "store"],
        id: str | int,
        epoch: int,
        content_hash: str,
    ) -> str:
        """Build a sidecar path only from the canonical digests used on disk."""
        if not re.fullmatch(r"[0-9a-f]{64}", content_hash):
            raise ValueError(f"Invalid SHA-256 digest for sample {kind}")
        key = to_json_str_safe([str(id), epoch]).encode("utf-8")
        digest = hashlib.sha256(key).hexdigest()
        return f"{self._dir}{kind}.{digest}.{content_hash}.json"


async def cleanup_sample_buffer_filestores(log_dir: str) -> None:
    # read log buffer dirs (bail if there is no buffer_dir)
    fs = filesystem(log_dir)
    buffer_dir = sample_buffer_dir(log_dir, fs)
    local_posix = uses_pinned_buffer_directory(fs)
    try:
        log_buffers = [
            buffer for buffer in fs.ls(buffer_dir) if buffer.type == "directory"
        ]
    except FileNotFoundError:
        return

    # for each buffer dir, confirm there is a running .eval file
    # (remove the buffer dir if there is no .eval or the eval is finished)
    for log_buffer in log_buffers:
        try:
            name = (
                Path(log_buffer.name).name if local_posix else basename(log_buffer.name)
            )
            log_file = f"{log_dir}{fs.sep}{name}.{EVAL_LOG_FORMAT}"
            log_header = await read_eval_log_async(log_file, header_only=True)
            if log_header.status != "started":
                cleanup_sample_buffer_filestore(log_buffer.name, fs)

        except FileNotFoundError:
            cleanup_sample_buffer_filestore(log_buffer.name, fs)

    if local_posix:
        # A writer may already have the empty parent open to create its run.
        return

    # remove the .buffer dir if it's empty
    try:
        if len(fs.ls(buffer_dir)) == 0:
            fs.rm(buffer_dir, recursive=True)
    except FileNotFoundError:
        pass


def cleanup_sample_buffer_filestore(
    buffer_dir: str, fs: FileSystem, *, directory: "_PosixBufferDirectory | None" = None
) -> bool:
    try:
        if uses_pinned_buffer_directory(fs):
            with suppress(FileNotFoundError, SharedBufferUnavailable):
                if directory is None:
                    directory = _PosixBufferDirectory(
                        Path(fs.fs._strip_protocol(buffer_dir)), create=False
                    )
                directory.cleanup()
        elif fs.is_s3():
            if fs.fs.split_path(buffer_dir)[1].startswith("/"):
                # s3fs `find` drops the '/' and would list another run's buffer
                logger.warning(
                    "Shared buffer at %s was not removed: its S3 key starts with '/'.",
                    buffer_dir,
                )
                return False
            # s3fs `rm` expands `?` and `*` in the literal buffer path
            bucket = fs.fs.split_path(buffer_dir)[0]
            keys = [fs.fs.split_path(path)[1] for path in fs.fs.find(buffer_dir)]
            for i in range(0, len(keys), 1000):
                objects = [{"Key": key} for key in keys[i : i + 1000]]
                out = fs.fs.call_s3(
                    "delete_objects",
                    Bucket=bucket,
                    Delete={"Objects": objects, "Quiet": True},
                )
                if out.get("Errors"):
                    raise OSError(f"S3 delete failed: {out['Errors'][0]}")
            fs.fs.invalidate_cache(buffer_dir)
        else:
            fs.rm(buffer_dir, recursive=True)
    except Exception as ex:
        logger.warning("Error cleaning up shared buffer at %s: %s", buffer_dir, ex)
        return False
    return True


def segment_sample_data(
    segment: IO[bytes], sample_id: str | int, epoch: int
) -> SampleData:
    """One sample's rows from a segment zip (its ``<id>_<epoch>.json`` member).

    Pure parsing; callers own the I/O and the error policy. Raises
    ``KeyError`` when the segment holds no member for the sample, and the
    zip, decompression and validation errors of malformed data.
    """
    with ZipFile(segment, mode="r") as zip:
        with zip.open(segment_file_name(sample_id, epoch), "r") as sf:
            return SampleData.model_validate_json(sf.read())


def merge_sample_data(parts: Iterable[SampleData]) -> SampleData:
    """Concatenate one sample's per-segment rows, in the order given."""
    merged = SampleData(events=[], attachments=[], message_pool=[], call_pool=[])
    for part in parts:
        merged.events.extend(part.events)
        merged.attachments.extend(part.attachments)
        merged.message_pool.extend(part.message_pool)
        merged.call_pool.extend(part.call_pool)
    return merged


def segment_name(id: int) -> str:
    return f"segment.{id}.zip"


def segment_file_name(id: str | int, epoch: int) -> str:
    return f"{id}_{epoch}.json"


def sample_buffer_dir(log_dir: str, fs: FileSystem | None = None) -> str:
    fs = fs or filesystem(log_dir)
    if uses_pinned_buffer_directory(fs):
        return str(Path(fs.fs._strip_protocol(log_dir)) / ".buffer")
    if is_s3_filename(log_dir):
        # s3fs writes the buffer and AsyncFilesystem reads it, so give them
        # one key: s3fs keeps slashes at the start of a key that it drops
        log_dir = "s3://{}/{}".format(*s3_bucket_and_key(log_dir))
    log_dir = log_dir.rstrip("/\\")
    return f"{log_dir}{fs.sep}.buffer"


def sample_buffer_filestore_dir(location: str, fs: FileSystem) -> str:
    """Filestore directory for the log at ``location`` (under the log dir's `.buffer`)."""
    if uses_pinned_buffer_directory(fs):
        log = Path(fs.fs._strip_protocol(location))
        stem = os.path.splitext(log.name)[0]
        if stem in ("", ".", ".."):
            raise ValueError(f"Invalid log name for a shared buffer: {location!r}")
        return str(log.parent / ".buffer" / stem)
    return f"{sample_buffer_dir(dirname(location), fs)}{fs.sep}{os.path.splitext(basename(location))[0]}"


class SharedBufferUnavailable(OSError):
    """The local writer cannot safely use its shared buffer."""


@contextmanager
def _buffer_parent(path: Path, *, create: bool = False) -> Iterator[int]:
    # Allow symlinks in the configured log path, then open .buffer without following one.
    log_dir = path.parent.parent
    if create:
        log_dir.mkdir(parents=True, exist_ok=True)
    root = open_dir(log_dir)
    try:
        if create:
            with suppress(FileExistsError):
                os.mkdir(".buffer", dir_fd=root)
        parent = open_dir(".buffer", parent=root)
        try:
            yield parent
        finally:
            os.close(parent)
    finally:
        os.close(root)


class _PosixBufferDirectory:
    def __init__(self, path: Path, *, create: bool) -> None:
        self.path = path
        with _buffer_parent(path, create=create) as parent:
            if create:
                with suppress(FileExistsError):
                    os.mkdir(path.name, dir_fd=parent)
            self.fd = open_dir(path.name, parent=parent)
        # close() on a database preserves recovery files for later cleanup. A
        # retained writer therefore owns its directory until cleanup or collection.
        weakref.finalize(self, os.close, self.fd)

    def verify(self) -> None:
        try:
            with _buffer_parent(self.path) as parent:
                if self._matches(parent):
                    return
        except OSError as ex:
            if ex.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ESTALE):
                raise
        raise SharedBufferUnavailable(
            f"Shared buffer directory was removed or replaced: {self.path}"
        )

    def _matches(self, parent: int) -> bool:
        return same_entry(parent, self.path.name, self.fd)

    def read_manifest(self) -> Manifest | None:
        def opener(name: str, flags: int) -> int:
            return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)

        try:
            with open(MANIFEST, "rb", opener=opener) as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise SharedBufferUnavailable(
                        f"Expected a regular manifest at {self.path / MANIFEST}"
                    )
                return Manifest.model_validate_json(stream.read())
        except FileNotFoundError:
            return None
        except OSError as ex:
            if ex.errno in (errno.ELOOP, errno.EISDIR):
                raise SharedBufferUnavailable(
                    f"Expected a regular manifest at {self.path / MANIFEST}"
                ) from ex
            raise

    def write(self, name: str, data: bytes) -> None:
        if name in ("", ".", "..") or "/" in name:
            raise ValueError(f"Invalid shared buffer filename: {name!r}")
        mode = 0o666
        with suppress(FileNotFoundError):
            entry = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
            if stat.S_ISREG(entry.st_mode) and entry.st_uid == os.geteuid():
                mode &= entry.st_mode
        write_via_temp(self.fd, name, data, mode)

    def cleanup(self) -> None:
        self.verify()
        # Buffer files are flat. A replacement of the public path must never
        # redirect unlink into another directory.
        readable = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=self.fd)
        try:
            with os.scandir(readable) as entries:
                names = [
                    entry.name
                    for entry in entries
                    if not entry.is_dir(follow_symlinks=False)
                ]
            for name in names:
                with suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=readable)
        finally:
            os.close(readable)
        with _buffer_parent(self.path) as parent:
            if self._matches(parent):
                os.rmdir(self.path.name, dir_fd=parent)
