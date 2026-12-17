import os
import sys
from pathlib import Path
from unittest.mock import patch
from zipfile import BadZipFile

import anyio
import boto3
import pytest

from inspect_ai._util.asyncfiles import (
    AsyncFilesystem,
    bind_async_filesystem,
    get_async_filesystem,
)
from inspect_ai.log._log import EvalSampleSummary
from inspect_ai.log._recorders.buffer import filestore
from inspect_ai.log._recorders.buffer.filestore import (
    Manifest,
    SampleBufferFilestore,
    SampleManifest,
    SampleSegment,
    SampleSegmentEntry,
    Segment,
    SegmentFile,
    segments_for_sample_cursor,
)
from inspect_ai.log._recorders.buffer.types import (
    AttachmentData,
    CallPoolData,
    EventData,
    MessagePoolData,
    SampleData,
)


def _manifest(segs: list[Segment], sample_segs: list[SampleSegmentEntry]) -> Manifest:
    return Manifest(
        metrics=[],
        samples=[
            SampleManifest(
                summary=EvalSampleSummary(id="s", epoch=0, input="i", target="t"),
                segments=sample_segs,
            )
        ],
        segments=segs,
    )


def test_segments_for_sample_cursor_returns_all_when_cursor_is_minus_one() -> None:
    # Real ids start at 1 (SQL AUTOINCREMENT), so test data uses 1..3.
    segs = [
        Segment(id=i, last_event_id=i + 1, last_attachment_id=i + 1) for i in range(3)
    ]
    m = _manifest(segs, [0, 1, 2])
    sample = m.samples[0]
    out = segments_for_sample_cursor(
        m,
        sample,
        after_event_id=-1,
        after_attachment_id=-1,
        after_message_pool_id=-1,
        after_call_pool_id=-1,
    )
    assert [s["id"] for s in out] == [0, 1, 2]


def test_segments_for_sample_cursor_returns_all_when_cursor_is_none() -> None:
    segs = [
        Segment(id=i, last_event_id=i + 1, last_attachment_id=i + 1) for i in range(3)
    ]
    m = _manifest(segs, [0, 1, 2])
    sample = m.samples[0]
    out = segments_for_sample_cursor(
        m,
        sample,
        after_event_id=None,
        after_attachment_id=None,
        after_message_pool_id=None,
        after_call_pool_id=None,
    )
    assert [s["id"] for s in out] == [0, 1, 2]


def test_segments_for_sample_cursor_prunes_by_event_id() -> None:
    # All cursors set high enough that only the event-id dimension gates.
    segs = [
        Segment(id=0, last_event_id=5, last_attachment_id=0),
        Segment(id=1, last_event_id=10, last_attachment_id=0),
        Segment(id=2, last_event_id=15, last_attachment_id=0),
    ]
    m = _manifest(segs, [0, 1, 2])
    sample = m.samples[0]
    out = segments_for_sample_cursor(
        m,
        sample,
        after_event_id=10,
        after_attachment_id=100,
        after_message_pool_id=100,
        after_call_pool_id=100,
    )
    # Only segment 2 has last_event_id > 10; others have no dimension above
    # any cursor so the OR-filter excludes them.
    assert [s["id"] for s in out] == [2]


def test_segments_for_sample_cursor_or_logic_across_cursor_types() -> None:
    # Segment 0 qualifies via the attachment dimension only; segment 1 has
    # no dimension above any cursor and is excluded.
    segs = [
        Segment(id=0, last_event_id=5, last_attachment_id=100),
        Segment(id=1, last_event_id=5, last_attachment_id=5),
    ]
    m = _manifest(segs, [0, 1])
    sample = m.samples[0]
    out = segments_for_sample_cursor(
        m,
        sample,
        after_event_id=10,
        after_attachment_id=50,
        after_message_pool_id=50,
        after_call_pool_id=50,
    )
    assert [s["id"] for s in out] == [0]


@pytest.mark.parametrize(
    "empty_pool_id",
    [
        pytest.param(0, id="legacy-default"),
        # The schema default is 0; -1 covers writers that adopt an explicit
        # sentinel in the future. The floor handles both.
        pytest.param(-1, id="explicit-no-data"),
    ],
)
def test_segments_for_sample_cursor_excludes_empty_pool_segments(
    empty_pool_id: int,
) -> None:
    # Regression for the streaming viewer infinite-loop bug. A segment
    # with no pool entries leaves the pool fields at the writer's
    # "no items of this type" sentinel (0 in the current schema). The
    # initial client cursor is -1, so without the floor at 0 the filter
    # evaluates `0 > -1 = True` and pins every empty-pool segment in
    # the response. Combined with `max-segments=25` the viewer loops on
    # the first 25 segments forever.
    segs = [
        Segment(
            id=0,
            last_event_id=10,
            last_attachment_id=10,
            last_message_pool_id=empty_pool_id,
            last_call_pool_id=empty_pool_id,
        ),
        Segment(
            id=1,
            last_event_id=20,
            last_attachment_id=20,
            last_message_pool_id=empty_pool_id,
            last_call_pool_id=empty_pool_id,
        ),
    ]
    m = _manifest(segs, [0, 1])
    out = segments_for_sample_cursor(
        m,
        m.samples[0],
        after_event_id=20,
        after_attachment_id=20,
        after_message_pool_id=-1,
        after_call_pool_id=-1,
    )
    assert out == []


def test_segments_for_sample_cursor_returns_in_id_order() -> None:
    # Manifest stores segments out of insertion order; consumers concatenate
    # results so id order must be preserved regardless.
    segs = [
        Segment(id=2, last_event_id=3, last_attachment_id=0),
        Segment(id=0, last_event_id=1, last_attachment_id=0),
        Segment(id=1, last_event_id=2, last_attachment_id=0),
    ]
    m = _manifest(segs, [0, 1, 2])
    sample = m.samples[0]
    out = segments_for_sample_cursor(
        m,
        sample,
        after_event_id=-1,
        after_attachment_id=-1,
        after_message_pool_id=-1,
        after_call_pool_id=-1,
    )
    assert [s["id"] for s in out] == [0, 1, 2]


def test_segments_for_sample_cursor_ignores_segments_not_in_sample() -> None:
    segs = [
        Segment(id=i, last_event_id=i + 1, last_attachment_id=i + 1) for i in range(3)
    ]
    m = _manifest(segs, [0, 2])  # sample excludes segment 1
    sample = m.samples[0]
    out = segments_for_sample_cursor(
        m,
        sample,
        after_event_id=-1,
        after_attachment_id=-1,
        after_message_pool_id=-1,
        after_call_pool_id=-1,
    )
    assert [s["id"] for s in out] == [0, 2]


def test_segments_for_sample_cursor_uses_sample_segment_maxima() -> None:
    # Another co-batched sample advanced; this sample did not.
    segs = [
        Segment(
            id=226,
            last_event_id=1835,
            last_attachment_id=139345,
            last_message_pool_id=411,
            last_call_pool_id=798,
        )
    ]
    m = _manifest(
        segs,
        [
            SampleSegment(
                id=226,
                last_event_id=1835,
                last_attachment_id=133425,
                last_message_pool_id=376,
                last_call_pool_id=728,
            )
        ],
    )

    out = segments_for_sample_cursor(
        m,
        m.samples[0],
        after_event_id=1835,
        after_attachment_id=133425,
        after_message_pool_id=376,
        after_call_pool_id=728,
    )

    assert out == []


def test_segments_for_sample_cursor_includes_sample_segment_when_any_dimension_advances() -> (
    None
):
    segs = [
        Segment(
            id=10,
            last_event_id=12,
            last_attachment_id=13,
            last_message_pool_id=99,
            last_call_pool_id=15,
        )
    ]
    m = _manifest(
        segs,
        [
            SampleSegment(
                id=10,
                last_event_id=12,
                last_attachment_id=13,
                last_message_pool_id=99,
                last_call_pool_id=15,
            )
        ],
    )

    out = segments_for_sample_cursor(
        m,
        m.samples[0],
        after_event_id=12,
        after_attachment_id=13,
        after_message_pool_id=98,
        after_call_pool_id=15,
    )

    assert [s["id"] for s in out] == [10]


def test_segments_for_sample_cursor_handles_mixed_legacy_and_sample_segment_entries() -> (
    None
):
    segs = [
        Segment(id=3, last_event_id=300, last_attachment_id=0),
        Segment(id=1, last_event_id=100, last_attachment_id=0),
        Segment(id=2, last_event_id=200, last_attachment_id=0),
    ]
    m = _manifest(
        segs,
        [
            SampleSegment(id=3, last_event_id=3, last_attachment_id=0),
            1,
            SampleSegment(id=1, last_event_id=1, last_attachment_id=0),
            SampleSegment(id=2, last_event_id=2, last_attachment_id=0),
        ],
    )

    out = segments_for_sample_cursor(
        m,
        m.samples[0],
        after_event_id=0,
        after_attachment_id=0,
        after_message_pool_id=0,
        after_call_pool_id=0,
    )

    assert [s["id"] for s in out] == [1, 2, 3]


def test_segments_for_sample_cursor_skips_sample_segment_with_missing_global_segment() -> (
    None
):
    # Cursor metadata is useless without a physical segment zip to return.
    m = _manifest(
        [],
        [SampleSegment(id=99, last_event_id=1, last_attachment_id=0)],
    )

    out = segments_for_sample_cursor(
        m,
        m.samples[0],
        after_event_id=0,
        after_attachment_id=0,
        after_message_pool_id=0,
        after_call_pool_id=0,
    )

    assert out == []


def _rows(i: int) -> SampleData:
    return SampleData(
        events=[EventData(id=i, sample_id="s", epoch=0, event_id=str(i), event={})],
        attachments=[
            AttachmentData(id=i, sample_id="s", epoch=0, hash=str(i), content="a")
        ],
        message_pool=[
            MessagePoolData(id=i, sample_id="s", epoch=0, msg_id=str(i), data="m")
        ],
        call_pool=[CallPoolData(id=i, sample_id="s", epoch=0, hash=str(i), data="c")],
    )


@pytest.fixture
def buffer_log(tmp_path: Path) -> Path:
    log = tmp_path / "sample.eval"
    writer = SampleBufferFilestore(str(log))
    segments = [
        Segment(
            id=i,
            last_event_id=i,
            last_attachment_id=i,
            last_message_pool_id=i,
            last_call_pool_id=i,
        )
        for i in (1, 2, 3)
    ]
    # Mixed legacy and per-sample entries, deliberately out of order.
    writer.write_manifest(_manifest(segments, [3, segments[0], 2]))
    for i in (1, 2, 3):
        writer.write_segment(i, [SegmentFile(id="s", epoch=0, data=_rows(i))])
    return log


async def test_async_sample_data_matches_sync(buffer_log: Path) -> None:
    store = SampleBufferFilestore(buffer_log.as_uri(), create=False)
    assert await store.get_sample_data_async("s", 0) == store.get_sample_data("s", 0)
    assert await store.get_sample_data_async("s", 1) is None
    assert await store.read_manifest_async() == store.read_manifest()
    with patch.object(
        AsyncFilesystem,
        "read_file",
        side_effect=AssertionError("read entire local zip"),
    ):
        assert await store.read_segment_data_async(1, "s", 0) == _rows(1)

    cursors = dict(
        after_event_id=1,
        after_attachment_id=2,
        after_message_pool_id=3,
        after_call_pool_id=0,
    )
    data = await store.get_sample_data_async("s", 0, **cursors)
    assert data == store.get_sample_data("s", 0, **cursors)
    assert data is not None
    assert [e.id for e in data.events] == [2, 3]
    assert [a.id for a in data.attachments] == [3]
    assert data.message_pool == []
    assert [c.id for c in data.call_pool] == [1, 2, 3]

    empty = await store.get_sample_data_async("s", 0, 3, 3, 3, 3)
    assert (
        empty
        == store.get_sample_data("s", 0, 3, 3, 3, 3)
        == SampleData(events=[], attachments=[])
    )


async def test_async_sample_data_bounds_reads_and_preserves_order(
    buffer_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SampleBufferFilestore("memory://logs/sample.eval", create=False)
    directory = buffer_log.parent / ".buffer" / buffer_log.stem
    monkeypatch.setattr(filestore, "_MAX_CONCURRENT_SEGMENTS", 2)
    shared = AsyncFilesystem()
    second_done = anyio.Event()
    completed: list[str] = []
    active = peak = 0

    async def read(path: str) -> bytes:
        nonlocal active, peak
        name = Path(path).name
        if name == "manifest.json":
            return (directory / name).read_bytes()
        active += 1
        peak = max(active, peak)
        await anyio.lowlevel.checkpoint()
        if name == "segment.1.zip":
            await second_done.wait()
        contents = (directory / name).read_bytes()
        if name == "segment.2.zip":
            second_done.set()
        completed.append(name)
        active -= 1
        return contents

    monkeypatch.setattr(shared, "read_file", read)
    with bind_async_filesystem(shared), anyio.fail_after(5):
        data = await store.get_sample_data_async("s", 0)
        assert get_async_filesystem() is shared

    assert peak == 2
    assert completed.index("segment.2.zip") < completed.index("segment.1.zip")
    assert data is not None
    assert [e.id for e in data.events] == [1, 2, 3]


@pytest.mark.parametrize("cleanup_error", [False, True])
async def test_missing_segment_cancels_siblings(
    buffer_log: Path, monkeypatch: pytest.MonkeyPatch, cleanup_error: bool
) -> None:
    store = SampleBufferFilestore(str(buffer_log), create=False)
    started = anyio.Event()
    cancelled = anyio.Event()

    async def read(
        id: int, sample_id: str | int, epoch_id: int, fs: AsyncFilesystem
    ) -> SampleData:
        if id == 1:
            await started.wait()
            raise FileNotFoundError
        if id == 2:
            started.set()
            try:
                await anyio.sleep_forever()
            except anyio.get_cancelled_exc_class():
                cancelled.set()
                if cleanup_error:
                    raise RuntimeError("cleanup failed") from None
                raise
        return _rows(id)

    monkeypatch.setattr(store, "read_segment_data_async", read)
    with anyio.fail_after(5):
        if cleanup_error:
            with pytest.raises(RuntimeError, match="cleanup failed"):
                await store.get_sample_data_async("s", 0)
        else:
            assert await store.get_sample_data_async("s", 0) is None
    assert cancelled.is_set()


async def test_async_sample_data_missing_manifest_and_corrupt_segment(
    tmp_path: Path,
) -> None:
    store = SampleBufferFilestore(str(tmp_path / "sample.eval"))
    assert await store.get_sample_data_async("s", 0) is None
    store.write_manifest(
        _manifest([Segment(id=1, last_event_id=1, last_attachment_id=0)], [1])
    )
    (tmp_path / ".buffer" / "sample" / "segment.1.zip").write_bytes(b"corrupt")
    with pytest.raises(BadZipFile):
        await store.get_sample_data_async("s", 0)


async def test_async_sample_data_empty_segments(tmp_path: Path) -> None:
    store = SampleBufferFilestore(str(tmp_path / "sample.eval"))
    store.write_manifest(_manifest([], []))
    assert (
        await store.get_sample_data_async("s", 0)
        == store.get_sample_data("s", 0)
        == SampleData(events=[], attachments=[])
    )


async def test_async_manifest_preserves_s3_access_point() -> None:
    bucket = "arn:aws:s3:us-west-1:123456789012:accesspoint/logs"
    store = SampleBufferFilestore(f"s3://{bucket}/run.eval", create=False)
    requests: list[dict[str, str]] = []

    class Body:
        def read(self) -> bytes:
            return b"{}"

        def close(self) -> None:
            pass

    class AsyncBody:
        async def read(self) -> bytes:
            return b"{}"

        def close(self) -> None:
            pass

    class Client:
        def get_object(self, **kwargs: str) -> dict[str, Body]:
            requests.append(kwargs)
            return {"Body": Body()}

    class AsyncClient:
        async def get_object(self, **kwargs: str) -> dict[str, AsyncBody]:
            requests.append(kwargs)
            return {"Body": AsyncBody()}

    async def async_client(self: AsyncFilesystem) -> AsyncClient:
        return AsyncClient()

    with (
        patch.object(AsyncFilesystem, "s3_client", lambda self: Client()),
        patch.object(AsyncFilesystem, "s3_client_async", async_client),
    ):
        assert await store.read_manifest_async() == Manifest()
    assert requests == [{"Bucket": bucket, "Key": ".buffer/run/manifest.json"}]


@pytest.mark.parametrize("name", ["run#1", "run?1", "/slash/run", "//slash/run"])
async def test_async_manifest_reads_the_s3_key_it_wrote(
    mock_s3: None, name: str
) -> None:
    store = SampleBufferFilestore(f"s3://test-bucket/{name}.eval")
    manifest = _manifest([Segment(id=1, last_event_id=1, last_attachment_id=0)], [1])
    store.write_manifest(manifest)
    assert await store.read_manifest_async() == manifest


async def test_async_manifest_reads_a_buffer_under_a_double_slash_s3_location(
    mock_s3: None,
) -> None:
    manifest = _manifest([Segment(id=1, last_event_id=1, last_attachment_id=0)], [1])
    boto3.client("s3").put_object(
        Bucket="test-bucket",
        Key="/old-buffer/.buffer/run/manifest.json",
        Body=manifest.model_dump_json().encode(),
    )
    store = SampleBufferFilestore("s3://test-bucket//old-buffer/run.eval", create=False)
    assert await store.read_manifest_async() == manifest


async def test_async_manifest_reads_through_the_s3fs_endpoint(
    mock_s3: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    s3fs_conf = {"endpoint_url": os.environ["AWS_ENDPOINT_URL"]}
    monkeypatch.setitem(sys.modules["fsspec.config"].conf, "s3", s3fs_conf)
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    store = SampleBufferFilestore("s3://test-bucket/run.eval")
    manifest = _manifest([Segment(id=1, last_event_id=1, last_attachment_id=0)], [1])
    store.write_manifest(manifest)
    assert await store.read_manifest_async() == manifest


async def test_async_manifest_reads_through_the_s3fs_profile(
    mock_s3: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config"
    config.write_text(
        "[default]\nendpoint_url = http://127.0.0.1:1\n"
        f"[profile writer]\nendpoint_url = {os.environ['AWS_ENDPOINT_URL']}\n"
        # a named profile takes no credentials from the environment
        "aws_access_key_id = unused_id_mock_s3\n"
        "aws_secret_access_key = unused_key_mock_s3\n"
    )
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.delenv("AWS_ENDPOINT_URL")
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    s3fs_conf = {"profile": "writer"}
    monkeypatch.setitem(sys.modules["fsspec.config"].conf, "s3", s3fs_conf)
    store = SampleBufferFilestore("s3://test-bucket/profile/run#1.eval")
    manifest = _manifest([Segment(id=1, last_event_id=1, last_attachment_id=0)], [1])
    store.write_manifest(manifest)
    assert await store.read_manifest_async() == manifest


async def test_async_manifest_reads_through_s3fs_with_requester_pays(
    mock_s3: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    s3fs_conf = {"requester_pays": True}
    monkeypatch.setitem(sys.modules["fsspec.config"].conf, "s3", s3fs_conf)
    store = SampleBufferFilestore("s3://test-bucket/requester-pays/run.eval")
    manifest = _manifest([Segment(id=1, last_event_id=1, last_attachment_id=0)], [1])
    store.write_manifest(manifest)

    async def native_read(self: AsyncFilesystem, filename: str) -> bytes:
        raise AssertionError("the native client sends no RequestPayer")

    with patch.object(AsyncFilesystem, "read_file", native_read):
        assert await store.read_manifest_async() == manifest
