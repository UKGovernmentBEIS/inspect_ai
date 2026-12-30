"""Tests for the inspect view server."""

import asyncio
import contextlib
import importlib
import json
import logging
import math
import os
import threading
import time
import urllib.parse
import zipfile
from io import BytesIO
from pathlib import Path
from typing import IO, Any, AsyncIterator, ContextManager, Generator, TextIO, cast

import anyio
import fastapi.testclient
import fsspec  # type: ignore
import httpx
import pytest
from starlette.requests import Request
from starlette.testclient import TestClient
from test_helpers.utils import skip_if_trio, symlink_or_skip

import inspect_ai._eval.evalset
import inspect_ai._eval.task.resolved
import inspect_ai._util.file
import inspect_ai._view.common
import inspect_ai.dataset
import inspect_ai.log
import inspect_ai.log._bundle
import inspect_ai.log._file
import inspect_ai.log._recorders.buffer.filestore
import inspect_ai.model
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.event_loop_monitor import event_loop_monitor
from inspect_ai._util.file import filesystem
from inspect_ai._util.json import to_json_safe
from inspect_ai._view import fastapi_server
from inspect_ai._view.common import (
    get_direct_url,
    get_log_bytes,
    normalize_uri,
    read_eval_set_info_async,
    stream_log_bytes,
)
from inspect_ai._view.fastapi_server import AccessPolicy, FileMappingPolicy
from inspect_ai.event import ScoreEvent
from inspect_ai.log import list_eval_logs_async
from inspect_ai.log._file import async_filesystem
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.scorer import Score

FRONTEND_REQUEST_HEADERS = {
    fastapi_server.VIEW_REQUEST_HEADER: fastapi_server.VIEW_REQUEST_HEADER_VALUE,
    "Sec-Fetch-Dest": "empty",
}

# ═══════════════════════════════════════════════════════════════════════════
# Test client wrapper
# ═══════════════════════════════════════════════════════════════════════════


class SimpleResponse:
    def __init__(
        self,
        status_code: int,
        content: bytes,
        headers: dict[str, str],
    ) -> None:
        self.status_code = status_code
        self.content = content
        self.headers = {k.lower(): v for k, v in headers.items()}

    def json(self) -> Any:
        return json.loads(self.content)

    @property
    def text(self) -> str:
        return self.content.decode("utf-8")

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(
                f"HTTP {self.status_code}: {self.content[:200].decode('utf-8', errors='replace')}"
            )


class ViewTestClient:
    def __init__(self, log_dir: Path) -> None:
        self.log_dir = log_dir
        app = fastapi_server.view_server_app(default_dir=str(log_dir))
        self._tc = fastapi.testclient.TestClient(app)
        self._tc.__enter__()

    def request(
        self,
        method: str,
        path: str,
        headers: dict[str, str] | None = None,
        json: Any = None,
    ) -> SimpleResponse:
        kwargs: dict[str, Any] = {"headers": headers or {}}
        if json is not None:
            kwargs["json"] = json
        resp = self._tc.request(method, path, **kwargs)
        return SimpleResponse(resp.status_code, resp.content, dict(resp.headers))

    def frontend_request(
        self,
        method: str,
        path: str,
        headers: dict[str, str] | None = None,
        json: Any = None,
    ) -> SimpleResponse:
        return self.request(
            method,
            path,
            headers={**FRONTEND_REQUEST_HEADERS, **(headers or {})},
            json=json,
        )

    def log_path(self, filename: str) -> str:
        return str(self.log_dir / filename)

    def log_url(self, endpoint: str, filename: str) -> str:
        return f"/{endpoint}/{self.log_path(filename)}"

    def close(self) -> None:
        self._tc.__exit__(None, None, None)


# ═══════════════════════════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════════════════════════


def write_eval_log(base_dir: Path, filename: str, status: str = "success") -> str:
    """Write a minimal eval log to ``base_dir/filename``. Return full path.

    Defaults to a finished log (``status="success"``); tests exercising
    in-progress behavior should pass ``status="started"`` explicitly.
    """
    full_path = str(base_dir / filename)
    eval_log = inspect_ai.log.EvalLog(
        status=status,  # type: ignore[arg-type]
        eval=inspect_ai.log.EvalSpec(
            created="2025-01-01T00:00:00Z",
            task="task",
            task_id="task_id",
            dataset=inspect_ai.log.EvalDataset(),
            model="model",
            config=inspect_ai.log.EvalConfig(),
        ),
    )
    inspect_ai.log.write_eval_log(eval_log, full_path, "eval")
    return full_path


def _create_sample_buffer(log_path: str) -> None:
    """Create a minimal sample buffer on disk for the given log file."""
    from inspect_ai.log._recorders.buffer.filestore import (
        Manifest,
        SampleBufferFilestore,
        SampleManifest,
        Segment,
        SegmentFile,
    )
    from inspect_ai.log._recorders.buffer.types import EventData, SampleData

    buf = SampleBufferFilestore(log_path, create=True)
    buf.write_segment(
        0,
        [
            SegmentFile(
                id="sample1",
                epoch=0,
                data=SampleData(
                    events=[
                        EventData(
                            id=1,
                            event_id="evt0",
                            sample_id="sample1",
                            epoch=0,
                            event={"message": "hello"},
                        )
                    ],
                    attachments=[],
                ),
            )
        ],
    )
    buf.write_manifest(
        Manifest(
            samples=[
                SampleManifest(
                    summary=inspect_ai.log.EvalSampleSummary(
                        id="sample1",
                        epoch=0,
                        input="test input",
                        target="test target",
                    ),
                    segments=[0],
                )
            ],
            segments=[Segment(id=0, last_event_id=1, last_attachment_id=0)],
        )
    )


def _create_sample_buffer_with_id(log_path: str, sample_id: int | str) -> None:
    """Create a minimal sample buffer that stores `sample_id` as written."""
    from inspect_ai.log._recorders.buffer.filestore import (
        Manifest,
        SampleBufferFilestore,
        SampleManifest,
        Segment,
        SegmentFile,
    )
    from inspect_ai.log._recorders.buffer.types import EventData, SampleData

    buf = SampleBufferFilestore(log_path, create=True)
    buf.write_segment(
        0,
        [
            SegmentFile(
                id=str(sample_id),
                epoch=0,
                data=SampleData(
                    events=[
                        EventData(
                            id=1,
                            event_id="evt0",
                            sample_id=str(sample_id),
                            epoch=0,
                            event={"message": "hello"},
                        )
                    ],
                    attachments=[],
                ),
            )
        ],
    )
    buf.write_manifest(
        Manifest(
            samples=[
                SampleManifest(
                    summary=inspect_ai.log.EvalSampleSummary(
                        id=sample_id,
                        epoch=0,
                        input="test input",
                        target="test target",
                    ),
                    segments=[0],
                )
            ],
            segments=[Segment(id=0, last_event_id=1, last_attachment_id=0)],
        )
    )


def _create_multi_segment_sample_buffer(log_path: str, num_segments: int) -> None:
    """Create a sample buffer with `num_segments` segments.

    Segment `i` carries `last_event_id = i + 1` (SQL AUTOINCREMENT ids
    start at 1) and zero entries on the other dimensions. Empty pool
    dimensions use the writer's `0` sentinel.
    """
    from inspect_ai.log._recorders.buffer.filestore import (
        Manifest,
        SampleBufferFilestore,
        SampleManifest,
        Segment,
        SegmentFile,
    )
    from inspect_ai.log._recorders.buffer.types import EventData, SampleData

    buf = SampleBufferFilestore(log_path, create=True)
    for i in range(num_segments):
        buf.write_segment(
            i,
            [
                SegmentFile(
                    id="sample1",
                    epoch=0,
                    data=SampleData(
                        events=[
                            EventData(
                                id=i + 1,
                                event_id=f"evt{i}",
                                sample_id="sample1",
                                epoch=0,
                                event={"message": f"event {i}"},
                            )
                        ],
                        attachments=[],
                    ),
                )
            ],
        )
    buf.write_manifest(
        Manifest(
            samples=[
                SampleManifest(
                    summary=inspect_ai.log.EvalSampleSummary(
                        id="sample1",
                        epoch=0,
                        input="test input",
                        target="test target",
                    ),
                    segments=list(range(num_segments)),
                )
            ],
            segments=[
                Segment(
                    id=i,
                    last_event_id=i + 1,
                    last_attachment_id=0,
                    last_message_pool_id=0,
                    last_call_pool_id=0,
                )
                for i in range(num_segments)
            ],
        )
    )


def write_eval_log_named(
    base_dir: Path,
    filename: str,
    task: str,
    task_id: str,
    status: inspect_ai.log.EvalStatus = "started",
) -> str:
    """Write eval log with specific task/task_id. Return full path."""
    full_path = str(base_dir / filename)
    eval_log = inspect_ai.log.EvalLog(
        status=status,
        eval=inspect_ai.log.EvalSpec(
            created="2025-01-01T00:00:00Z",
            task=task,
            task_id=task_id,
            dataset=inspect_ai.log.EvalDataset(),
            model="model",
            config=inspect_ai.log.EvalConfig(),
        ),
    )
    inspect_ai.log.write_eval_log(eval_log, full_path, "eval")
    return full_path


# ═══════════════════════════════════════════════════════════════════════════
# Fixture
# ═══════════════════════════════════════════════════════════════════════════


@pytest.fixture
def view_client(tmp_path: Path) -> Generator[ViewTestClient, Any, None]:
    client = ViewTestClient(tmp_path)
    yield client
    client.close()


# ═══════════════════════════════════════════════════════════════════════════
# View server tests (real local paths)
# ═══════════════════════════════════════════════════════════════════════════


def test_api_log(view_client: ViewTestClient) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    write_eval_log(view_client.log_dir, fname)
    resp = view_client.request("GET", view_client.log_url("logs", fname))
    resp.raise_for_status()
    assert resp.json()["eval"]["task"] == "task"


def test_api_app_config(view_client: ViewTestClient) -> None:
    resp = view_client.request("GET", "/app-config")
    resp.raise_for_status()
    config = resp.json()
    assert config["inspect_version"] == inspect_ai.__version__
    # scout is an optional dependency: present as a string when installed,
    # otherwise null.
    assert "scout_version" in config
    assert config["scout_version"] is None or isinstance(config["scout_version"], str)
    # Unset unless the viewer was started with --trust-content/--no-trust-content.
    assert config["trust_content"] is None


@pytest.mark.parametrize("trust_content", [False, True])
def test_api_app_config_trust_content(tmp_path: Path, trust_content: bool) -> None:
    app = fastapi_server.view_server_app(
        default_dir=str(tmp_path), trust_content=trust_content
    )
    with fastapi.testclient.TestClient(app) as client:
        resp = client.get("/app-config")
    resp.raise_for_status()
    assert resp.json()["trust_content"] is trust_content


def test_api_log_info(view_client: ViewTestClient) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    write_eval_log(view_client.log_dir, fname)
    resp = view_client.request("GET", view_client.log_url("log-info", fname))
    resp.raise_for_status()
    info = resp.json()
    assert "size" in info
    assert info["size"] >= 100
    assert "direct_url" not in info


def test_api_log_delete(view_client: ViewTestClient) -> None:
    fname = "2025-01-01T00-00-00+00-00_del_delid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    resp = view_client.frontend_request(
        "DELETE", view_client.log_url("log-delete", fname)
    )
    resp.raise_for_status()
    assert not Path(full_path).exists()


def test_api_log_delete_get_is_side_effect_free(view_client: ViewTestClient) -> None:
    fname = "2025-01-01T00-00-00+00-00_del_delid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    resp = view_client.request("GET", view_client.log_url("log-delete", fname))
    assert resp.status_code == 405
    assert Path(full_path).exists()


@pytest.mark.parametrize("fetch_dest", ["audio", "document", "image", "style", "video"])
def test_api_log_delete_rejects_passive_fetch_destinations(
    view_client: ViewTestClient, fetch_dest: str
) -> None:
    fname = "2025-01-01T00-00-00+00-00_del_delid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    resp = view_client.frontend_request(
        "DELETE",
        view_client.log_url("log-delete", fname),
        headers={"Sec-Fetch-Dest": fetch_dest},
    )
    assert resp.status_code == 403
    assert Path(full_path).exists()


def test_api_log_delete_cross_origin_metadata_still_requires_frontend_header(
    view_client: ViewTestClient,
) -> None:
    fname = "2025-01-01T00-00-00+00-00_del_delid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    resp = view_client.request(
        "DELETE",
        view_client.log_url("log-delete", fname),
        headers={
            "Origin": "https://example.com",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Site": "cross-site",
        },
    )
    assert resp.status_code == 403
    assert Path(full_path).exists()


def test_api_log_edit_requires_frontend_request(view_client: ViewTestClient) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    resp = view_client.request(
        "POST",
        view_client.log_url("log-edit", fname),
        headers={"Sec-Fetch-Dest": "empty"},
        json={
            "edits": [{"type": "tags", "tags_add": ["x"], "tags_remove": []}],
            "provenance": {"author": "alice"},
        },
    )
    assert resp.status_code == 403
    assert inspect_ai.log.read_eval_log(full_path, header_only=True).tags == []


def test_api_log_edit_metadata_null_value_persists(
    view_client: ViewTestClient,
) -> None:
    # End-to-end regression for the "null keys are not being saved"
    # bug. Posts a MetadataEdit with a `null` value through the live
    # log-edit endpoint, then re-reads the eval file from disk and
    # checks the key landed with value None.
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    resp = view_client.frontend_request(
        "POST",
        view_client.log_url("log-edit", fname),
        json={
            "edits": [
                {
                    "type": "metadata",
                    "metadata_set": {"null_key": None, "ok_key": "v"},
                }
            ],
            "provenance": {"author": "alice"},
        },
    )
    resp.raise_for_status()
    body = resp.json()
    assert "null_key" in body["metadata"]
    assert body["metadata"]["null_key"] is None
    assert body["metadata"]["ok_key"] == "v"

    # Verify on disk too.
    persisted = inspect_ai.log.read_eval_log(full_path, header_only=True)
    assert persisted.metadata is not None
    assert "null_key" in persisted.metadata
    assert persisted.metadata["null_key"] is None
    assert persisted.metadata["ok_key"] == "v"


def test_api_log_edit_returns_409_for_in_progress_log(
    view_client: ViewTestClient,
) -> None:
    # The recorder owns a still-running log (status == "started") and
    # is actively appending to it. A viewer-driven header rewrite would
    # race that write loop, so the server refuses edits to such logs
    # with 409 Conflict (distinct from 412 stale-ETag and 400 bad-input
    # so the client can render the right message).
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname, status="started")
    resp = view_client.frontend_request(
        "POST",
        view_client.log_url("log-edit", fname),
        json={
            "edits": [{"type": "tags", "tags_add": ["qa_passed"], "tags_remove": []}],
            "provenance": {"author": "alice"},
        },
    )
    assert resp.status_code == 409
    # Body conveys the reason so the UI can surface it.
    assert "in progress" in resp.text.lower()

    # Crucially, the rejected edit must not have written anything: the
    # on-disk header must still show no log_updates and the original
    # status.
    persisted = inspect_ai.log.read_eval_log(full_path, header_only=True)
    assert persisted.status == "started"
    assert not persisted.log_updates
    assert persisted.tags == []


def test_api_log_edit_tags_roundtrip(view_client: ViewTestClient) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    resp = view_client.frontend_request(
        "POST",
        view_client.log_url("log-edit", fname),
        json={
            "edits": [{"type": "tags", "tags_add": ["qa_passed"], "tags_remove": []}],
            "provenance": {"author": "alice", "reason": "QA complete"},
        },
    )
    resp.raise_for_status()
    body = resp.json()
    assert body["tags"] == ["qa_passed"]
    assert len(body["log_updates"]) == 1
    assert body["log_updates"][0]["provenance"]["author"] == "alice"

    # Re-read the persisted file to confirm the edit was actually written.
    persisted = inspect_ai.log.read_eval_log(full_path, header_only=True)
    assert persisted.tags == ["qa_passed"]
    assert persisted.log_updates is not None
    assert persisted.log_updates[0].provenance.author == "alice"


def test_api_log_edit_noop_returns_unchanged(view_client: ViewTestClient) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    resp = view_client.frontend_request(
        "POST",
        view_client.log_url("log-edit", fname),
        json={
            # Removing a tag that doesn't exist is a no-op.
            "edits": [
                {"type": "tags", "tags_add": [], "tags_remove": ["never_existed"]}
            ],
            "provenance": {"author": "alice"},
        },
    )
    resp.raise_for_status()
    assert resp.json().get("log_updates") is None
    persisted = inspect_ai.log.read_eval_log(full_path, header_only=True)
    assert persisted.log_updates is None


def test_api_log_edit_invalid_tag_returns_400(view_client: ViewTestClient) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    write_eval_log(view_client.log_dir, fname)
    resp = view_client.frontend_request(
        "POST",
        view_client.log_url("log-edit", fname),
        json={
            # Empty tag is rejected by edit_eval_log.
            "edits": [{"type": "tags", "tags_add": ["  "], "tags_remove": []}],
            "provenance": {"author": "alice"},
        },
    )
    assert resp.status_code == 400


def test_api_log_edit_of_a_linked_json_log_returns_400(
    view_client: ViewTestClient,
) -> None:
    # A `.json` log is rewritten whole, which is refused at a symbolic link.
    # An `.eval` log is edited in place, through the link.
    edit = {
        "edits": [{"type": "tags", "tags_add": ["qa_passed"], "tags_remove": []}],
        "provenance": {"author": "alice"},
    }
    eval_name = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    json_name = "2025-01-01T00-00-00+00-00_task_taskid.json"
    real_dir = view_client.log_dir / "real"
    real_eval = Path(write_eval_log(real_dir, eval_name))
    real_json = real_dir / json_name
    inspect_ai.log.write_eval_log(
        inspect_ai.log.read_eval_log(str(real_eval)), str(real_json)
    )
    original = real_json.read_bytes()
    for name in (eval_name, json_name):
        symlink_or_skip(view_client.log_dir / name, real_dir / name)

    resp = view_client.frontend_request(
        "POST", view_client.log_url("log-edit", json_name), json=edit
    )

    assert resp.status_code == 400
    assert resp.json() == {"detail": "This log is a symbolic link."}
    assert (view_client.log_dir / json_name).is_symlink()
    assert real_json.read_bytes() == original

    # the same edit of the regular file is saved
    resp = view_client.frontend_request(
        "POST", view_client.log_url("log-edit", f"real/{json_name}"), json=edit
    )
    resp.raise_for_status()
    persisted = inspect_ai.log.read_eval_log(str(real_json), header_only=True)
    assert persisted.tags == ["qa_passed"]

    resp = view_client.frontend_request(
        "POST", view_client.log_url("log-edit", eval_name), json=edit
    )
    resp.raise_for_status()
    assert (view_client.log_dir / eval_name).is_symlink()
    persisted = inspect_ai.log.read_eval_log(str(real_eval), header_only=True)
    assert persisted.tags == ["qa_passed"]


def test_api_log_edit_missing_provenance_returns_422(
    view_client: ViewTestClient,
) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    write_eval_log(view_client.log_dir, fname)
    resp = view_client.frontend_request(
        "POST",
        view_client.log_url("log-edit", fname),
        json={"edits": [{"type": "tags", "tags_add": ["x"]}]},
    )
    assert resp.status_code == 422


def test_api_log_edit_append_preserves_prior_updates(
    view_client: ViewTestClient,
) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)

    first = view_client.frontend_request(
        "POST",
        view_client.log_url("log-edit", fname),
        json={
            "edits": [{"type": "tags", "tags_add": ["one"], "tags_remove": []}],
            "provenance": {"author": "alice"},
        },
    )
    first.raise_for_status()

    second = view_client.frontend_request(
        "POST",
        view_client.log_url("log-edit", fname),
        json={
            "edits": [{"type": "tags", "tags_add": ["two"], "tags_remove": ["one"]}],
            "provenance": {"author": "bob"},
        },
    )
    second.raise_for_status()
    body = second.json()
    assert body["tags"] == ["two"]
    assert len(body["log_updates"]) == 2
    assert body["log_updates"][1]["provenance"]["author"] == "bob"

    persisted = inspect_ai.log.read_eval_log(full_path, header_only=True)
    assert persisted.tags == ["two"]
    assert persisted.log_updates is not None
    assert len(persisted.log_updates) == 2


def test_api_user_info(view_client: ViewTestClient) -> None:
    resp = view_client.request("GET", "/user-info")
    resp.raise_for_status()
    body = resp.json()
    # The endpoint is best-effort: in CI without git or a configured user,
    # both fields may be omitted. Just assert it's a well-shaped JSON object
    # with no surprise keys, and that any populated fields are strings.
    assert isinstance(body, dict)
    assert set(body.keys()).issubset({"name", "email"})
    for value in body.values():
        assert isinstance(value, str)


def test_api_log_bytes(view_client: ViewTestClient) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    write_eval_log(view_client.log_dir, fname)
    resp = view_client.request(
        "GET", view_client.log_url("log-bytes", fname) + "?start=0&end=99"
    )
    resp.raise_for_status()
    assert len(resp.content) == 100


def test_api_log_download(view_client: ViewTestClient) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    resp = view_client.request("GET", view_client.log_url("log-download", fname))
    resp.raise_for_status()
    assert resp.headers.get("content-type") == "application/octet-stream"
    assert "content-disposition" in resp.headers
    assert ".eval" in resp.headers["content-disposition"]
    assert len(resp.content) == Path(full_path).stat().st_size


def test_api_log_dir(view_client: ViewTestClient) -> None:
    resp = view_client.request(
        "GET", f"/log-dir?log_dir={urllib.parse.quote_plus(str(view_client.log_dir))}"
    )
    resp.raise_for_status()
    assert "log_dir" in resp.json()


def test_api_logs_listing(view_client: ViewTestClient) -> None:
    write_eval_log_named(
        view_client.log_dir, "2025-01-01T00-00-00+00-00_t1_id1.eval", "t1", "id1"
    )
    write_eval_log_named(
        view_client.log_dir, "2025-01-01T00-01-00+00-00_t2_id2.eval", "t2", "id2"
    )
    resp = view_client.request(
        "GET", f"/logs?log_dir={urllib.parse.quote_plus(str(view_client.log_dir))}"
    )
    resp.raise_for_status()
    body = resp.json()
    assert len(body["files"]) == 2
    tasks = {f["task"] for f in body["files"]}
    assert tasks == {"t1", "t2"}


def test_api_logs_listing_log_dir_uri(view_client: ViewTestClient) -> None:
    write_eval_log_named(
        view_client.log_dir, "2025-01-01T00-00-00+00-00_t1_id1.eval", "t1", "id1"
    )
    resp = view_client.request(
        "GET", f"/logs?log_dir={urllib.parse.quote_plus(str(view_client.log_dir))}"
    )
    resp.raise_for_status()
    body = resp.json()
    # The canonical dir URI shares the file names' namespace, so names are
    # dir-prefixed identities (what the viewer's cache scoping relies on).
    assert body["log_dir_uri"]
    for f in body["files"]:
        assert f["name"].startswith(body["log_dir_uri"] + "/")


def test_api_log_headers(view_client: ViewTestClient) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname, status="started")
    encoded = urllib.parse.quote_plus(full_path)
    resp = view_client.request("GET", f"/log-headers?file={encoded}")
    resp.raise_for_status()
    headers = resp.json()
    assert len(headers) == 1
    assert headers[0]["status"] == "started"


def test_api_log_headers_multiple(view_client: ViewTestClient) -> None:
    f1 = write_eval_log_named(
        view_client.log_dir, "2025-01-01T00-00-00+00-00_t1_id1.eval", "t1", "id1"
    )
    f2 = write_eval_log_named(
        view_client.log_dir, "2025-01-01T00-01-00+00-00_t2_id2.eval", "t2", "id2"
    )
    q = f"file={urllib.parse.quote_plus(f1)}&file={urllib.parse.quote_plus(f2)}"
    resp = view_client.request("GET", f"/log-headers?{q}")
    resp.raise_for_status()
    assert len(resp.json()) == 2


def test_api_log_headers_preserves_non_finite_values(
    view_client: ViewTestClient,
) -> None:
    full_path = str(view_client.log_dir / "2025-01-01T00-00-00+00-00_task_taskid.eval")
    eval_log = inspect_ai.log.EvalLog(
        eval=inspect_ai.log.EvalSpec(
            created="2025-01-01T00:00:00Z",
            task="task",
            task_id="task_id",
            dataset=inspect_ai.log.EvalDataset(),
            model="model",
            config=inspect_ai.log.EvalConfig(),
            metadata={"nan": float("nan")},
            task_args={"inf": float("inf"), "neg_inf": float("-inf")},
        ),
        results=inspect_ai.log.EvalResults(
            scores=[inspect_ai.log.EvalScore(name="dicty", scorer="dicty")]
        ),
    )
    eval_log.reductions = [
        inspect_ai.log.EvalSampleReductions(
            scorer="dicty",
            samples=[
                inspect_ai.log.EvalSampleScore(
                    value={"unscored": float("nan"), "scored": 1.0}, sample_id=1
                )
            ],
        )
    ]
    inspect_ai.log.write_eval_log(eval_log, full_path, "eval")

    encoded = urllib.parse.quote_plus(full_path)
    resp = view_client.request("GET", f"/log-headers?file={encoded}")

    resp.raise_for_status()
    header = resp.json()[0]
    assert math.isnan(header["eval"]["metadata"]["nan"])
    assert header["eval"]["task_args"] == {
        "inf": float("inf"),
        "neg_inf": float("-inf"),
    }
    value = header["reductions"][0]["samples"][0]["value"]
    assert math.isnan(value["unscored"])
    assert value["scored"] == 1.0


def test_api_log_headers_forbidden() -> None:
    class NoReadPolicy(AccessPolicy):
        async def can_read(self, request: Request, file: str) -> bool:
            return False

        async def can_delete(self, request: Request, file: str) -> bool:
            return False

        async def can_list(self, request: Request, dir: str) -> bool:
            return False

        async def can_write(self, request: Request, file: str) -> bool:
            return False

    app = fastapi_server.view_server_app(access_policy=NoReadPolicy())
    with fastapi.testclient.TestClient(
        app, raise_server_exceptions=False
    ) as restricted_client:
        response = restricted_client.get(
            "/log-headers", params={"file": "restricted.eval"}
        )

    assert response.status_code == 403
    assert response.json() == {"detail": "Forbidden"}


@pytest.mark.parametrize(
    ["last_eval_time", "expected"],
    [
        pytest.param("-1", ["refresh-evals"], id="refresh"),
        pytest.param("9999999999999", [], id="no-refresh"),
    ],
)
def test_api_events(
    view_client: ViewTestClient, last_eval_time: str, expected: list[str]
) -> None:
    resp = view_client.request("GET", f"/events?last_eval_time={last_eval_time}")
    resp.raise_for_status()
    assert resp.json() == expected


def test_api_events_no_param(view_client: ViewTestClient) -> None:
    resp = view_client.request("GET", "/events")
    resp.raise_for_status()
    assert resp.json() == []


@pytest.fixture
def client_log_messages(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    messages: list[str] = []
    monkeypatch.setattr(
        logging.getLogger(fastapi_server.__name__), "warning", messages.append
    )
    return messages


def test_api_log_message(
    view_client: ViewTestClient, client_log_messages: list[str]
) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    resp = view_client.frontend_request(
        "POST",
        f"/log-message?log_file={urllib.parse.quote_plus(full_path)}&message=hello",
    )
    assert resp.status_code == 204
    assert any("[CLIENT MESSAGE]" in message for message in client_log_messages)


def test_api_log_message_get_is_side_effect_free(
    view_client: ViewTestClient, client_log_messages: list[str]
) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    resp = view_client.request(
        "GET",
        f"/log-message?log_file={urllib.parse.quote_plus(full_path)}&message=hello",
    )
    assert resp.status_code == 405
    assert client_log_messages == []


@pytest.mark.parametrize("fetch_dest", ["audio", "document", "image", "style", "video"])
def test_api_log_message_rejects_passive_fetch_destinations(
    view_client: ViewTestClient,
    client_log_messages: list[str],
    fetch_dest: str,
) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    resp = view_client.frontend_request(
        "POST",
        f"/log-message?log_file={urllib.parse.quote_plus(full_path)}&message=hello",
        headers={"Sec-Fetch-Dest": fetch_dest},
    )
    assert resp.status_code == 403
    assert client_log_messages == []


def test_api_log_message_cross_origin_metadata_still_requires_frontend_header(
    view_client: ViewTestClient, client_log_messages: list[str]
) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    resp = view_client.request(
        "POST",
        f"/log-message?log_file={urllib.parse.quote_plus(full_path)}&message=hello",
        headers={
            "Origin": "https://example.com",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Site": "cross-site",
        },
    )
    assert resp.status_code == 403
    assert client_log_messages == []


def test_api_log_files_full_listing(view_client: ViewTestClient) -> None:
    write_eval_log_named(
        view_client.log_dir, "2025-01-01T00-00-00+00-00_t1_id1.eval", "t1", "id1"
    )
    write_eval_log_named(
        view_client.log_dir, "2025-01-01T00-01-00+00-00_t2_id2.eval", "t2", "id2"
    )
    resp = view_client.request(
        "GET", f"/log-files?log_dir={urllib.parse.quote_plus(str(view_client.log_dir))}"
    )
    resp.raise_for_status()
    body = resp.json()
    assert body["response_type"] == "full"
    assert len(body["files"]) == 2


def test_api_log_files_incremental(view_client: ViewTestClient) -> None:
    write_eval_log_named(
        view_client.log_dir, "2025-01-01T00-00-00+00-00_t1_id1.eval", "t1", "id1"
    )
    resp1 = view_client.request(
        "GET", f"/log-files?log_dir={urllib.parse.quote_plus(str(view_client.log_dir))}"
    )
    resp1.raise_for_status()
    count = len(resp1.json()["files"])

    # Same count, old mtime → incremental
    etag = f"0.0-{count}"
    resp2 = view_client.request(
        "GET",
        f"/log-files?log_dir={urllib.parse.quote_plus(str(view_client.log_dir))}",
        headers={"If-None-Match": etag},
    )
    resp2.raise_for_status()
    assert resp2.json()["response_type"] == "incremental"


def test_api_log_files_count_change_gives_full(view_client: ViewTestClient) -> None:
    write_eval_log_named(
        view_client.log_dir, "2025-01-01T00-00-00+00-00_t1_id1.eval", "t1", "id1"
    )
    etag = "0.0-999"
    resp = view_client.request(
        "GET",
        f"/log-files?log_dir={urllib.parse.quote_plus(str(view_client.log_dir))}",
        headers={"If-None-Match": etag},
    )
    resp.raise_for_status()
    assert resp.json()["response_type"] == "full"


_MERGED_NAME = "2025-01-01T00-00-00+00-00_task_merged"


def _write_sharded_run(
    log_dir: Path,
    shard_mtimes: list[float],
    merged_mtime: float | None,
    merged_status: inspect_ai.log.EvalStatus = "success",
) -> None:
    """Write shards under ``<name>.shards/<k>/`` and optionally the merged log."""
    for k, mtime in enumerate(shard_mtimes):
        shard_dir = log_dir / f"{_MERGED_NAME}.shards" / str(k)
        shard_dir.mkdir(parents=True)
        path = write_eval_log_named(
            shard_dir, f"2025-01-01T00-00-0{k}+00-00_task_s{k}.eval", "task", f"s{k}"
        )
        os.utime(path, (mtime, mtime))
    if merged_mtime is not None:
        path = write_eval_log_named(
            log_dir,
            f"{_MERGED_NAME}.eval",
            "task",
            "merged",
            status=merged_status,
        )
        os.utime(path, (merged_mtime, merged_mtime))


def _listed_task_ids(client: ViewTestClient, log_dir: Path | None = None) -> set[str]:
    resp = client.request(
        "GET",
        f"/logs?log_dir={urllib.parse.quote_plus(str(log_dir or client.log_dir))}",
    )
    resp.raise_for_status()
    return {f["task_id"] for f in resp.json()["files"]}


def test_api_logs_shows_shards_before_merge(view_client: ViewTestClient) -> None:
    _write_sharded_run(view_client.log_dir, [1000, 1001], merged_mtime=None)
    assert _listed_task_ids(view_client) == {"s0", "s1"}


def test_api_logs_hides_merged_shards(view_client: ViewTestClient) -> None:
    _write_sharded_run(view_client.log_dir, [1000, 1001], merged_mtime=2000)
    assert _listed_task_ids(view_client) == {"merged"}


_SHARD_0 = "2025-01-01T00-00-00+00-00_task_s0.eval"


@pytest.mark.parametrize(
    "merged_mtime,recovered_status,expected",
    [
        # a finished recovered log alone hides no shard
        (None, "success", {_SHARD_0, f"{_MERGED_NAME}-recovered.eval"}),
        # only <name>.eval decides, whatever the recovered log's status
        (
            2000,
            "started",
            {f"{_MERGED_NAME}.eval", f"{_MERGED_NAME}-recovered.eval"},
        ),
    ],
)
def test_api_logs_recovered_log_beside_shards_is_ordinary(
    view_client: ViewTestClient,
    merged_mtime: float | None,
    recovered_status: inspect_ai.log.EvalStatus,
    expected: set[str],
) -> None:
    _write_sharded_run(view_client.log_dir, [1000], merged_mtime=merged_mtime)
    recovered = write_eval_log_named(
        view_client.log_dir,
        f"{_MERGED_NAME}-recovered.eval",
        "task",
        "recovered",
        status=recovered_status,
    )
    os.utime(recovered, (3000, 3000))
    log_dir = urllib.parse.quote_plus(str(view_client.log_dir))
    for endpoint in ["logs", "log-files"]:
        resp = view_client.request("GET", f"/{endpoint}?log_dir={log_dir}")
        resp.raise_for_status()
        names = {f["name"].rsplit("/", 1)[-1] for f in resp.json()["files"]}
        assert names == expected, endpoint


def test_api_logs_shows_shard_written_after_merge(
    view_client: ViewTestClient,
) -> None:
    _write_sharded_run(view_client.log_dir, [1000, 3000], merged_mtime=2000)
    assert _listed_task_ids(view_client) == {"merged", "s1"}


def test_api_logs_shards_dir_lists_all_shards(view_client: ViewTestClient) -> None:
    _write_sharded_run(view_client.log_dir, [1000, 1001], merged_mtime=2000)
    shards_dir = view_client.log_dir / f"{_MERGED_NAME}.shards"
    assert _listed_task_ids(view_client, shards_dir) == {"s0", "s1"}


def test_api_logs_show_shards_lists_merged_shards(tmp_path: Path) -> None:
    _write_sharded_run(tmp_path, [1000, 1001], merged_mtime=2000)
    app = fastapi_server.view_server_app(default_dir=str(tmp_path), show_shards=True)
    with fastapi.testclient.TestClient(app) as client:
        for endpoint in ["logs", "log-files"]:
            resp = client.get(
                f"/{endpoint}?log_dir={urllib.parse.quote_plus(str(tmp_path))}"
            )
            resp.raise_for_status()
            task_ids = {f["task_id"] for f in resp.json()["files"]}
            assert task_ids == {"merged", "s0", "s1"}


def test_api_log_files_hides_merged_shards(view_client: ViewTestClient) -> None:
    _write_sharded_run(view_client.log_dir, [1000, 1001], merged_mtime=2000)
    resp = view_client.request(
        "GET", f"/log-files?log_dir={urllib.parse.quote_plus(str(view_client.log_dir))}"
    )
    resp.raise_for_status()
    assert {f["task_id"] for f in resp.json()["files"]} == {"merged"}


def test_api_log_files_merge_with_same_count_gives_full(
    view_client: ViewTestClient,
) -> None:
    # the client listed the single shard (listing mtimes are in ms); the merge
    # replaces it with the merged log, so the count is unchanged but the shard
    # must be removed
    _write_sharded_run(view_client.log_dir, [1000], merged_mtime=2000)
    resp = view_client.request(
        "GET",
        f"/log-files?log_dir={urllib.parse.quote_plus(str(view_client.log_dir))}",
        headers={"If-None-Match": "1000000.0-1"},
    )
    resp.raise_for_status()
    body = resp.json()
    assert body["response_type"] == "full"
    assert {f["task_id"] for f in body["files"]} == {"merged"}


def test_api_log_files_merged_log_deleted_gives_full(
    view_client: ViewTestClient,
) -> None:
    # deleting the merged log un-hides its older shard with the count unchanged
    _write_sharded_run(view_client.log_dir, [1000], merged_mtime=None)
    resp = view_client.request(
        "GET",
        f"/log-files?log_dir={urllib.parse.quote_plus(str(view_client.log_dir))}",
        headers={"If-None-Match": "2000000.0-1"},
    )
    resp.raise_for_status()
    body = resp.json()
    assert body["response_type"] == "full"
    assert {f["task_id"] for f in body["files"]} == {"s0"}


def test_api_log_files_without_shards_stays_incremental(
    view_client: ViewTestClient,
) -> None:
    write_eval_log_named(
        view_client.log_dir, "2025-01-01T00-00-00+00-00_t1_id1.eval", "t1", "id1"
    )
    resp = view_client.request(
        "GET",
        f"/log-files?log_dir={urllib.parse.quote_plus(str(view_client.log_dir))}",
        headers={"If-None-Match": "0.0-1"},
    )
    resp.raise_for_status()
    assert resp.json()["response_type"] == "incremental"


def test_api_logs_shows_shard_with_same_mtime_as_merge(
    view_client: ViewTestClient,
) -> None:
    _write_sharded_run(view_client.log_dir, [1000, 2000], merged_mtime=2000)
    assert _listed_task_ids(view_client) == {"merged", "s1"}


def test_api_logs_shows_shards_of_running_merged_log(
    view_client: ViewTestClient,
) -> None:
    _write_sharded_run(
        view_client.log_dir, [1000, 1001], merged_mtime=2000, merged_status="started"
    )
    assert _listed_task_ids(view_client) == {"merged", "s0", "s1"}


def test_api_logs_rereads_merged_status_when_mtime_changes(
    view_client: ViewTestClient,
) -> None:
    _write_sharded_run(
        view_client.log_dir, [1000], merged_mtime=2000, merged_status="started"
    )
    assert _listed_task_ids(view_client) == {"merged", "s0"}

    # the final merge publishes the merged log as success
    merged = write_eval_log_named(
        view_client.log_dir, f"{_MERGED_NAME}.eval", "task", "merged", "success"
    )
    os.utime(merged, (3000, 3000))
    assert _listed_task_ids(view_client) == {"merged"}


def test_api_logs_shows_shards_of_unreadable_merged_log(
    view_client: ViewTestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_sharded_run(view_client.log_dir, [1000], merged_mtime=None)
    merged = view_client.log_dir / f"{_MERGED_NAME}.eval"
    merged.write_bytes(b"not a zip")
    os.utime(merged, (2000, 2000))
    warnings: list[str] = []
    monkeypatch.setattr(
        inspect_ai._view.common.logger,
        "warning",
        lambda msg, *args, **kwargs: warnings.append(msg),
    )
    resp = view_client.request(
        "GET", f"/logs?log_dir={urllib.parse.quote_plus(str(view_client.log_dir))}"
    )
    resp.raise_for_status()
    names = {f["name"].rsplit("/", 1)[-1] for f in resp.json()["files"]}
    assert "2025-01-01T00-00-00+00-00_task_s0.eval" in names
    assert any("unable to read its status" in w for w in warnings)


@pytest.mark.parametrize(
    "merged_status,shards", [("success", set()), ("started", {"s0", "s1"})]
)
def test_write_log_listing_hides_merged_shards(
    tmp_path: Path, merged_status: inspect_ai.log.EvalStatus, shards: set[str]
) -> None:
    _write_sharded_run(
        tmp_path, [1000, 1001], merged_mtime=2000, merged_status=merged_status
    )
    inspect_ai.log._file.write_log_listing(str(tmp_path))
    listing = json.loads((tmp_path / "listing.json").read_text())
    task_ids = {name.rsplit("_", 1)[-1].removesuffix(".eval") for name in listing}
    assert task_ids == {"merged"} | shards


def test_api_logs_shows_shards_of_failed_merged_log(
    view_client: ViewTestClient,
) -> None:
    _write_sharded_run(
        view_client.log_dir, [1000, 1001], merged_mtime=2000, merged_status="error"
    )
    assert _listed_task_ids(view_client) == {"merged", "s0", "s1"}


def test_api_logs_rereads_merged_status_when_size_changes(
    view_client: ViewTestClient,
) -> None:
    # a same-second rewrite (one-second mtimes on S3) is told apart by size
    _write_sharded_run(
        view_client.log_dir, [1000], merged_mtime=2000, merged_status="started"
    )
    merged = view_client.log_dir / f"{_MERGED_NAME}.eval"
    started_size = merged.stat().st_size
    assert _listed_task_ids(view_client) == {"merged", "s0"}

    eval_log = inspect_ai.log.read_eval_log(str(merged))
    eval_log.status = "success"
    eval_log.results = inspect_ai.log.EvalResults(total_samples=1, completed_samples=1)
    inspect_ai.log.write_eval_log(eval_log, str(merged), "eval")
    os.utime(merged, (2000, 2000))
    assert merged.stat().st_size != started_size
    assert _listed_task_ids(view_client) == {"merged"}


def test_api_logs_retries_failed_merged_status_read(
    view_client: ViewTestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_sharded_run(view_client.log_dir, [1000], merged_mtime=2000)
    read = inspect_ai.log.read_eval_log_async
    failures = [OSError("throttled")]

    async def flaky_read(*args: Any, **kwargs: Any) -> inspect_ai.log.EvalLog:
        if failures:
            raise failures.pop()
        return await read(*args, **kwargs)

    monkeypatch.setattr("inspect_ai._view.common.read_eval_log_async", flaky_read)
    monkeypatch.setattr(
        inspect_ai._view.common.logger, "warning", lambda *args, **kwargs: None
    )
    assert _listed_task_ids(view_client) == {"merged", "s0"}
    assert _listed_task_ids(view_client) == {"merged"}


def test_api_logs_shows_shards_of_unreadable_by_policy_merged_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_sharded_run(tmp_path, [1000], merged_mtime=2000)
    merged_name = f"{_MERGED_NAME}.eval"

    class NoMergedReadPolicy(AccessPolicy):
        async def can_read(self, request: Request, file: str) -> bool:
            return not file.endswith(merged_name)

        async def can_delete(self, request: Request, file: str) -> bool:
            return False

        async def can_list(self, request: Request, dir: str) -> bool:
            return True

        async def can_write(self, request: Request, file: str) -> bool:
            return False

    reads: list[str] = []
    read = inspect_ai.log.read_eval_log_async

    async def tracking_read(
        log_file: Any, *args: Any, **kwargs: Any
    ) -> inspect_ai.log.EvalLog:
        reads.append(str(log_file))
        return await read(log_file, *args, **kwargs)

    monkeypatch.setattr("inspect_ai._view.common.read_eval_log_async", tracking_read)
    app = fastapi_server.view_server_app(
        default_dir=str(tmp_path), access_policy=NoMergedReadPolicy()
    )
    with fastapi.testclient.TestClient(app) as client:
        resp = client.get(f"/logs?log_dir={urllib.parse.quote_plus(str(tmp_path))}")
        resp.raise_for_status()
        task_ids = {f["task_id"] for f in resp.json()["files"]}
    assert task_ids == {"merged", "s0"}
    assert not any(r.endswith(merged_name) for r in reads)


def test_api_log_files_hidden_shards_stay_incremental(
    view_client: ViewTestClient,
) -> None:
    # a finished run whose shards are all hidden does not force full listings
    _write_sharded_run(view_client.log_dir, [1000, 1001], merged_mtime=2000)
    resp = view_client.request(
        "GET",
        f"/log-files?log_dir={urllib.parse.quote_plus(str(view_client.log_dir))}",
        headers={"If-None-Match": "2000000.0-1"},
    )
    resp.raise_for_status()
    assert resp.json()["response_type"] == "incremental"


def test_bundle_copies_only_visible_shards(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    _write_sharded_run(log_dir, [1000, 2000, 3000], merged_mtime=2000)
    target = tmp_path / "bundle"
    target.mkdir()
    inspect_ai.log._bundle.copy_log_files(str(log_dir), str(target), lambda _: None)
    copied = {p.name for p in target.rglob("*.eval")}
    # s0 is covered; s1 ties the merge and s2 is newer, so both are kept
    assert copied == {
        f"{_MERGED_NAME}.eval",
        "2025-01-01T00-00-01+00-00_task_s1.eval",
        "2025-01-01T00-00-02+00-00_task_s2.eval",
    }


class _TokenLocalFileSystem(fsspec.implementations.local.LocalFileSystem):
    """Local filesystem under ``tokenfs://`` that requires ``token="secret"``."""

    protocol = "tokenfs"

    def __init__(self, *args: Any, token: str | None = None, **kwargs: Any) -> None:
        if token != "secret":
            raise PermissionError("tokenfs requires token='secret'")
        super().__init__(*args, **kwargs)

    @classmethod
    def _strip_protocol(cls, path: Any) -> Any:
        if isinstance(path, str) and path.startswith("tokenfs://"):
            path = path[len("tokenfs://") :]
        return super()._strip_protocol(path)

    def unstrip_protocol(self, name: str) -> str:
        return f"tokenfs://{self._strip_protocol(name)}"


def test_bundle_reads_merged_status_with_fs_options(tmp_path: Path) -> None:
    fsspec.register_implementation("tokenfs", _TokenLocalFileSystem, clobber=True)
    log_dir = tmp_path / "logs"
    _write_sharded_run(log_dir, [1000, 3000], merged_mtime=2000)
    target = tmp_path / "bundle"
    target.mkdir()
    inspect_ai.log._bundle.copy_log_files(
        f"tokenfs://{log_dir}", str(target), lambda _: None, {"token": "secret"}
    )
    copied = {p.name for p in target.rglob("*.eval")}
    assert copied == {
        f"{_MERGED_NAME}.eval",
        "2025-01-01T00-00-01+00-00_task_s1.eval",
    }


def test_api_flow_returns_yaml(view_client: ViewTestClient) -> None:
    flow_dir = view_client.log_dir / "flow_sub"
    flow_dir.mkdir()
    (flow_dir / "flow.yaml").write_bytes(b"steps:\n  - name: step1\n")
    resp = view_client.request(
        "GET",
        f"/flow?log_dir={urllib.parse.quote_plus(str(view_client.log_dir))}"
        "&dir=flow_sub",
    )
    resp.raise_for_status()
    assert "step1" in resp.text


def test_api_flow_missing_404(view_client: ViewTestClient) -> None:
    resp = view_client.request(
        "GET",
        f"/flow?log_dir={urllib.parse.quote_plus(str(view_client.log_dir))}",
    )
    assert resp.status_code == 404


def test_api_header_only_zero(view_client: ViewTestClient) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    write_eval_log(view_client.log_dir, fname)
    resp = view_client.request(
        "GET", view_client.log_url("logs", fname) + "?header-only=0"
    )
    resp.raise_for_status()
    data = resp.json()
    assert data["eval"]["task"] == "task"
    assert data.get("samples") is None


def test_api_header_only_large_threshold(view_client: ViewTestClient) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    write_eval_log(view_client.log_dir, fname)
    resp = view_client.request(
        "GET", view_client.log_url("logs", fname) + "?header-only=999999"
    )
    resp.raise_for_status()
    assert resp.json()["eval"]["task"] == "task"


def test_api_log_bytes_single_byte(view_client: ViewTestClient) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    write_eval_log(view_client.log_dir, fname)
    resp = view_client.request(
        "GET", view_client.log_url("log-bytes", fname) + "?start=0&end=0"
    )
    resp.raise_for_status()
    assert len(resp.content) == 1


def test_api_log_size(view_client: ViewTestClient) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    resp = view_client.request("GET", view_client.log_url("log-size", fname))
    resp.raise_for_status()
    size = resp.json()
    assert isinstance(size, int)
    assert size == Path(full_path).stat().st_size


def test_api_pending_samples_no_buffer(view_client: ViewTestClient) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    resp = view_client.request(
        "GET", f"/pending-samples?log={urllib.parse.quote_plus(full_path)}"
    )
    assert resp.status_code == 404


def test_api_pending_samples_with_buffer(view_client: ViewTestClient) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    _create_sample_buffer(full_path)

    resp = view_client.request(
        "GET", f"/pending-samples?log={urllib.parse.quote_plus(full_path)}"
    )
    resp.raise_for_status()
    body = resp.json()
    assert "samples" in body
    assert len(body["samples"]) == 1
    assert body["samples"][0]["id"] == "sample1"
    assert "etag" in body

    # second request with etag → 304
    etag = body["etag"]
    resp2 = view_client.request(
        "GET",
        f"/pending-samples?log={urllib.parse.quote_plus(full_path)}",
        headers={"If-None-Match": etag},
    )
    assert resp2.status_code == 304


def test_api_pending_samples_preserves_non_finite_scores(
    view_client: ViewTestClient,
) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    _create_sample_buffer(full_path)
    buffer = inspect_ai.log._recorders.buffer.filestore.SampleBufferFilestore(
        full_path, create=False
    )
    manifest = buffer.read_manifest()
    assert manifest is not None
    manifest.samples[0].summary.scores = {"listy": Score(value=[float("nan"), 1.0])}
    buffer.write_manifest(manifest)

    response = view_client.request(
        "GET", f"/pending-samples?log={urllib.parse.quote_plus(full_path)}"
    )

    response.raise_for_status()
    value = response.json()["samples"][0]["scores"]["listy"]["value"]
    assert math.isnan(value[0])


def test_api_pending_sample_data_no_buffer(view_client: ViewTestClient) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    resp = view_client.request(
        "GET",
        f"/pending-sample-data?log={urllib.parse.quote_plus(full_path)}&id=x&epoch=0",
    )
    assert resp.status_code == 404


def test_api_pending_sample_data_with_buffer(view_client: ViewTestClient) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    _create_sample_buffer(full_path)

    resp = view_client.request(
        "GET",
        f"/pending-sample-data?log={urllib.parse.quote_plus(full_path)}"
        "&id=sample1&epoch=0",
    )
    resp.raise_for_status()
    body = resp.json()
    assert len(body["events"]) == 1
    assert body["events"][0]["event"] == {"message": "hello"}


async def test_pending_sample_data_uses_middleware_filesystem(
    mock_s3: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = "s3://test-bucket/logs/pending.eval"
    _create_multi_segment_sample_buffer(log, 3)
    shared = AsyncFilesystem()
    read_file = shared.read_file
    request_thread = threading.get_ident()
    reads: list[str] = []

    async def read(path: str) -> bytes:
        assert threading.get_ident() == request_thread
        reads.append(path)
        return await read_file(path)

    monkeypatch.setattr(shared, "read_file", read)
    app = fastapi_server.AsyncFilesystemMiddleware(
        fastapi_server.view_server_app(), shared
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(
                "/pending-sample-data",
                params={"log": log, "id": "sample1", "epoch": 0, "last-event-id": 1},
            )
            response.raise_for_status()
    finally:
        await shared.close()

    assert [event["id"] for event in response.json()["events"]] == [2, 3]
    prefix = "s3://test-bucket/logs/.buffer/pending/"
    assert sorted(reads) == [
        prefix + name for name in ("manifest.json", "segment.1.zip", "segment.2.zip")
    ]


async def test_pending_sample_data_preserves_literal_s3_key(mock_s3: None) -> None:
    log = "s3://test-bucket/logs#2/pending.eval"
    _create_multi_segment_sample_buffer(log, 2)
    store = inspect_ai.log._recorders.buffer.filestore.SampleBufferFilestore(
        log, create=False
    )
    expected = store.get_sample_data("sample1", 0)
    assert expected is not None
    assert await store.get_sample_data_async("sample1", 0) == expected


def test_api_pending_sample_data_preserves_non_finite_scores(
    view_client: ViewTestClient,
) -> None:
    from inspect_ai.log._recorders.buffer.filestore import (
        SampleBufferFilestore,
        SegmentFile,
    )
    from inspect_ai.log._recorders.buffer.types import EventData, SampleData

    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    _create_sample_buffer(full_path)
    buffer = SampleBufferFilestore(full_path, create=False)
    score_event = ScoreEvent(
        score=Score(value=[float("nan"), 1.0]),
        scorer="listy",
    )
    buffer.write_segment(
        0,
        [
            SegmentFile(
                id="sample1",
                epoch=0,
                data=SampleData(
                    events=[
                        EventData(
                            id=1,
                            event_id="evt0",
                            sample_id="sample1",
                            epoch=0,
                            event=score_event.model_dump(mode="json"),
                        )
                    ],
                    attachments=[],
                ),
            )
        ],
    )

    response = view_client.request(
        "GET",
        f"/pending-sample-data?log={urllib.parse.quote_plus(full_path)}"
        "&id=sample1&epoch=0",
    )

    response.raise_for_status()
    value = response.json()["events"][0]["event"]["score"]["value"]
    assert math.isnan(value[0])


def test_api_eval_set_missing(view_client: ViewTestClient) -> None:
    resp = view_client.request(
        "GET",
        f"/eval-set?log_dir={urllib.parse.quote_plus(str(view_client.log_dir))}",
    )
    resp.raise_for_status()
    assert resp.json() is None


def test_api_eval_set_uses_fs_options_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_read_eval_set_info(log_dir: str, fs_options: dict[str, Any] = {}) -> None:
        calls.append((log_dir, fs_options))
        return None

    monkeypatch.setattr(fastapi_server, "read_eval_set_info", fake_read_eval_set_info)
    app = fastapi_server.view_server_app(fs_options={"anon": True})
    with fastapi.testclient.TestClient(app) as client:
        resp = client.request(
            "GET",
            f"/eval-set?dir={urllib.parse.quote_plus('s3://bucket/logs')}",
        )

    resp.raise_for_status()
    assert resp.json() is None
    assert calls == [("s3://bucket/logs", {"anon": True})]


def _patch_flat_filesystem(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub common.filesystem so az:// paths don't construct a real adlfs fs."""
    from inspect_ai._view import common

    class FlatFileSystem:
        sep = "/"

        def dir_location(self, path: str) -> str:
            return path

    def fake_filesystem(path: str, fs_options: dict[str, Any] = {}) -> FlatFileSystem:
        return FlatFileSystem()

    monkeypatch.setattr(common, "filesystem", fake_filesystem)


async def test_read_eval_set_info_async_suppresses_azure_auth_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_flat_filesystem(monkeypatch)

    class AzureAuthErrorFilesystem:
        async def exists(self, filename: str) -> bool:
            raise Exception("Server failed to authenticate the request")

    result = await read_eval_set_info_async(
        "az://container/logs", cast(AsyncFilesystem, AzureAuthErrorFilesystem())
    )
    assert result is None


async def test_read_eval_set_info_async_raises_non_auth_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_flat_filesystem(monkeypatch)

    class BrokenFilesystem:
        async def exists(self, filename: str) -> bool:
            raise RuntimeError("connection reset by peer")

    with pytest.raises(RuntimeError):
        await read_eval_set_info_async(
            "az://container/logs", cast(AsyncFilesystem, BrokenFilesystem())
        )


@pytest.mark.parametrize("suffix", ["", "/"])
async def test_read_eval_set_info_async_keeps_azure_account_in_url(
    suffix: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AZURE_STORAGE_ACCOUNT_NAME", raising=False)
    monkeypatch.delenv("AZURE_ACCOUNT_NAME", raising=False)
    log_dir = "abfss://mycontainer@myaccount.dfs.core.windows.net/inspect-logs"
    requested: list[str] = []

    class RecordingFilesystem:
        async def exists(self, filename: str) -> bool:
            # AsyncFilesystem.exists opens a filesystem from the URL alone
            filesystem(filename)
            requested.append(filename)
            return False

    result = await read_eval_set_info_async(
        f"{log_dir}{suffix}", cast(AsyncFilesystem, RecordingFilesystem())
    )
    assert result is None
    assert requested == [f"{log_dir}/eval-set.json"]


async def test_list_eval_logs_async_uses_fsspec_path_with_fs_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from inspect_ai._util._async import current_async_backend
    from inspect_ai._util.file import FileInfo
    from inspect_ai.log import _file as log_file

    filesystem_calls: list[tuple[str, dict[str, Any]]] = []
    async_filesystem_calls: list[tuple[str, dict[str, Any]]] = []
    sync_ls_calls: list[tuple[str, bool]] = []

    class FakeFileSystem:
        def is_s3(self) -> bool:
            return True

        def is_async(self) -> bool:
            return True

        def ls(self, path: str, recursive: bool = False) -> list[FileInfo]:
            sync_ls_calls.append((path, recursive))
            return [
                FileInfo(
                    name=f"{path}/2026-01-01T00-00-00_task_id.eval",
                    type="file",
                    size=123,
                    mtime=1710000000.0,
                    etag=None,
                )
            ]

        def _file_info(self, info: dict[str, Any]) -> FileInfo:
            return FileInfo(
                name=info["name"],
                type=info["type"],
                size=info.get("size", 0),
                mtime=info.get("mtime"),
                etag=None,
            )

    class FakeAsyncFileSystem:
        def invalidate_cache(self, log_dir: str) -> None:
            pass

        async def _ls(self, log_dir: str, detail: bool = True) -> list[dict[str, Any]]:
            return [
                {
                    "name": f"{log_dir}/2026-01-01T00-00-00_task_id.eval",
                    "type": "file",
                    "size": 123,
                    "mtime": 1710000000.0,
                }
            ]

    def fake_filesystem(path: str, fs_options: dict[str, Any] = {}) -> FakeFileSystem:
        filesystem_calls.append((path, fs_options))
        return FakeFileSystem()

    @contextlib.asynccontextmanager
    async def fake_async_filesystem(
        location: str, fs_options: dict[str, Any] = {}
    ) -> Any:
        async_filesystem_calls.append((location, fs_options))
        yield FakeAsyncFileSystem()

    class UnexpectedAsyncFilesystem:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise AssertionError("AsyncFilesystem fast path should not be used")

    monkeypatch.setattr(log_file, "filesystem", fake_filesystem)
    monkeypatch.setattr(log_file, "async_filesystem", fake_async_filesystem)
    monkeypatch.setattr(log_file, "AsyncFilesystem", UnexpectedAsyncFilesystem)

    logs = await list_eval_logs_async(
        "s3://bucket/logs", recursive=False, fs_options={"anon": True}
    )

    assert filesystem_calls == [("s3://bucket/logs", {"anon": True})]
    if current_async_backend() == "asyncio":
        assert async_filesystem_calls == [("s3://bucket/logs", {"anon": True})]
        assert sync_ls_calls == []
    else:
        # under trio the fsspec asynchronous=True path is unavailable, so the
        # listing falls back to fsspec's backend-agnostic sync API
        assert async_filesystem_calls == []
        assert sync_ls_calls == [("s3://bucket/logs", False)]
    assert len(logs) == 1
    assert logs[0].name == "s3://bucket/logs/2026-01-01T00-00-00_task_id.eval"
    assert logs[0].task == "task"
    assert logs[0].task_id == "id"


@skip_if_trio
async def test_s3_listing_context_closes_on_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed = False

    class Session:
        async def close(self) -> None:
            nonlocal closed
            await anyio.lowlevel.checkpoint()
            closed = True

    class S3:
        def __init__(self, **kwargs: Any) -> None:
            pass

        async def set_session(self) -> Session:
            return Session()

    monkeypatch.setattr(importlib.import_module("s3fs"), "S3FileSystem", S3)

    with anyio.CancelScope() as scope:
        async with async_filesystem("s3://bucket/logs", {"anon": True}):
            scope.cancel()
            await anyio.lowlevel.checkpoint()
    assert closed


async def test_list_eval_logs_async_s3_missing_bucket_returns_empty(
    mock_s3: None,
) -> None:
    logs = await list_eval_logs_async("s3://no-such-bucket/logs")
    assert logs == []


async def test_list_eval_logs_async_s3_lists_logs(mock_s3: None) -> None:
    s3_log = (
        "s3://test-bucket/list-fast-path/2025-01-01T00-00-00+00-00_task_taskid.eval"
    )
    await _write_eval_log_to_s3_async(s3_log)
    logs = await list_eval_logs_async("s3://test-bucket/list-fast-path")
    assert [log.name for log in logs] == [s3_log]


# ═══════════════════════════════════════════════════════════════════════════
# Tests using memory:// + AccessPolicy / FileMappingPolicy
# ═══════════════════════════════════════════════════════════════════════════


def write_fake_eval_log(file_path: str) -> None:
    full_file_path = f"memory://{file_path}"
    eval_log = inspect_ai.log.EvalLog(
        eval=inspect_ai.log.EvalSpec(
            created="2025-01-01T00:00:00Z",
            task="task",
            task_id="task_id",
            dataset=inspect_ai.log.EvalDataset(),
            model="model",
            config=inspect_ai.log.EvalConfig(),
        )
    )
    inspect_ai.log.write_eval_log(eval_log, full_file_path, "eval")


def write_fake_eval_log_buffer(
    eval_file_name: str,
    num_segments: int = 0,
) -> None:
    eval_set_id, eval_file_name = eval_file_name.split("/")
    buffer_base_path = f"memory://{eval_set_id}/.buffer/{eval_file_name.split('.')[0]}"
    samples = [
        inspect_ai.log._recorders.buffer.filestore.SampleManifest(
            summary=inspect_ai.log.EvalSampleSummary(
                id="id",
                epoch=0,
                input="hello",
                target="target",
            ),
            segments=[i for i in range(num_segments)],
        )
    ]
    segments = [
        inspect_ai.log._recorders.buffer.filestore.Segment(
            id=i,
            last_event_id=i + 1,
            last_attachment_id=i + 1,
        )
        for i in range(num_segments)
    ]
    manifest = inspect_ai.log._recorders.buffer.filestore.Manifest(
        metrics=[],
        samples=samples,
        segments=segments,
    )
    with cast(
        ContextManager[TextIO],
        fsspec.open(f"{buffer_base_path}/manifest.json", "w", encoding="utf-8"),
        # pyright: ignore[reportUnknownMemberType]
    ) as f:
        f.write(manifest.model_dump_json())
    for i in range(num_segments):
        sample = inspect_ai.log._recorders.buffer.SampleData(  # pyright: ignore[reportPrivateImportUsage]
            events=[
                inspect_ai.log._recorders.buffer.EventData(  # pyright: ignore[reportPrivateImportUsage]
                    id=1,
                    event_id="event_id",
                    sample_id="sample_id",
                    epoch=0,
                    event={"message": f"event {i}"},
                )
            ],
            attachments=[],
        )
        with cast(
            ContextManager[IO[bytes]],
            fsspec.open(f"{buffer_base_path}/segment.{i}.zip", "wb"),  # pyright: ignore[reportUnknownMemberType]
        ) as f:
            with zipfile.ZipFile(f, mode="w") as zip:
                zip.writestr("id_0.json", sample.model_dump_json())


@pytest.fixture
def mock_s3_eval_file() -> str:
    file_path = "mocked_eval_set/2025-01-01T00-00-00+00-00_task_taskid.eval"
    write_fake_eval_log(file_path)
    return file_path


@pytest.fixture
def test_client() -> Generator[TestClient, Any, None]:
    class mapping_policy(FileMappingPolicy):
        async def map(self, request: Request, file: str) -> str:
            return f"memory://{file}"

        async def unmap(self, request: Request, file: str) -> str:
            return file.removeprefix("memory://")

    with fastapi.testclient.TestClient(
        fastapi_server.view_server_app(
            mapping_policy=mapping_policy(),
        )
    ) as client:
        yield client


@pytest.fixture
def test_client_with_restrictive_access() -> Generator[TestClient, Any, None]:
    class mapping_policy(FileMappingPolicy):
        async def map(self, request: Request, file: str) -> str:
            return f"memory://{file}"

        async def unmap(self, request: Request, file: str) -> str:
            return file.removeprefix("memory://")

    class access_policy(AccessPolicy):
        async def can_read(self, request: Request, file: str) -> bool:
            return True

        async def can_delete(self, request: Request, file: str) -> bool:
            return False

        async def can_list(self, request: Request, dir: str) -> bool:
            return dir is not None and dir != "" and dir != "/"

        async def can_write(self, request: Request, file: str) -> bool:
            return False

    with fastapi.testclient.TestClient(
        fastapi_server.view_server_app(
            mapping_policy=mapping_policy(),
            access_policy=access_policy(),
        )
    ) as client:
        yield client


def test_fastapi_log_delete_forbidden(
    test_client_with_restrictive_access: TestClient, mock_s3_eval_file: str
) -> None:
    response = test_client_with_restrictive_access.request(
        "DELETE",
        f"/log-delete/{mock_s3_eval_file}",
        headers=FRONTEND_REQUEST_HEADERS,
    )
    assert response.status_code == 403
    assert inspect_ai._util.file.filesystem("memory://").exists(mock_s3_eval_file)


def test_fastapi_log_edit_forbidden(
    test_client_with_restrictive_access: TestClient, mock_s3_eval_file: str
) -> None:
    response = test_client_with_restrictive_access.request(
        "POST",
        f"/log-edit/{mock_s3_eval_file}",
        headers=FRONTEND_REQUEST_HEADERS,
        json={
            "edits": [{"type": "tags", "tags_add": ["x"], "tags_remove": []}],
            "provenance": {"author": "alice"},
        },
    )
    assert response.status_code == 403


@pytest.mark.parametrize("bad_log_dir", [None, "", "/"])
def test_fastapi_logs_forbidden(
    test_client_with_restrictive_access: TestClient, bad_log_dir: str | None
) -> None:
    response = test_client_with_restrictive_access.request(
        "GET",
        f"/logs?log_dir={bad_log_dir}" if bad_log_dir is not None else "/logs",
    )
    assert response.status_code == 403


def test_fastapi_pending_samples_no_buffer(
    test_client: TestClient, mock_s3_eval_file: str
) -> None:
    response = test_client.request(
        "GET",
        f"/pending-samples?log={urllib.parse.quote_plus(mock_s3_eval_file)}",
    )
    assert response.status_code == 404


def test_fastapi_pending_samples_etag(
    test_client: TestClient, mock_s3_eval_file: str
) -> None:
    write_fake_eval_log_buffer(mock_s3_eval_file)
    response = test_client.request(
        "GET",
        f"/pending-samples?log={urllib.parse.quote_plus(mock_s3_eval_file)}",
    )
    response.raise_for_status()
    body = response.json()
    assert "etag" in body
    assert "samples" in body

    etag = body["etag"]
    response2 = test_client.request(
        "GET",
        f"/pending-samples?log={urllib.parse.quote_plus(mock_s3_eval_file)}",
        headers={"If-None-Match": etag},
    )
    assert response2.status_code == 304


def test_fastapi_sample_events(test_client: TestClient, mock_s3_eval_file: str) -> None:
    write_fake_eval_log_buffer(mock_s3_eval_file, 1)
    response = test_client.request(
        "GET",
        f"/pending-sample-data?log={urllib.parse.quote_plus(mock_s3_eval_file)}&id=id&epoch=0",
    )
    response.raise_for_status()
    assert len(response.json()["events"]) == 1


def test_fastapi_eval_set(test_client: TestClient) -> None:
    eval_set_id = "eval_set_id"
    eval_set_dir = f"memory://{eval_set_id}"
    fs = inspect_ai._util.file.filesystem(eval_set_dir)
    fs.mkdir(eval_set_dir)
    inspect_ai._eval.evalset.write_eval_set_info(
        eval_set_id=eval_set_id,
        log_dir=eval_set_dir,
        tasks=[
            inspect_ai._eval.task.resolved.ResolvedTask(
                id="task_id",
                task=inspect_ai._eval.task.Task(
                    name="task-name",
                    dataset=inspect_ai.dataset.MemoryDataset(
                        samples=[
                            inspect_ai.dataset.Sample(input="input", target="target")
                        ],
                    ),
                ),
                sandbox=None,
                checkpoint=None,
                task_file="task_file",
                task_args={},
                model=inspect_ai.model.get_model("mockllm/model"),
                model_roles={},
                sequence=0,
            )
        ],
        all_logs=[],
        eval_set_args=inspect_ai._eval.evalset.EvalSetArgsInTaskIdentifier(
            config=GenerateConfig()
        ),
    )
    response = test_client.request("GET", f"/eval-set?dir={eval_set_id}")
    response.raise_for_status()
    data = response.json()
    assert data["eval_set_id"] == eval_set_id
    assert data["tasks"][0]["name"] == "task-name"


def test_fastapi_log_download_forbidden(
    test_client: TestClient, mock_s3_eval_file: str
) -> None:
    class no_read_policy(AccessPolicy):
        async def can_read(self, request: Request, file: str) -> bool:
            return False

        async def can_delete(self, request: Request, file: str) -> bool:
            return False

        async def can_list(self, request: Request, dir: str) -> bool:
            return True

        async def can_write(self, request: Request, file: str) -> bool:
            return False

    class mapping_policy(FileMappingPolicy):
        async def map(self, request: Request, file: str) -> str:
            return f"memory://{file}"

        async def unmap(self, request: Request, file: str) -> str:
            return file.removeprefix("memory://")

    with fastapi.testclient.TestClient(
        fastapi_server.view_server_app(
            mapping_policy=mapping_policy(),
            access_policy=no_read_policy(),
        )
    ) as restricted_client:
        response = restricted_client.request(
            "GET", f"/log-download/{mock_s3_eval_file}"
        )
        assert response.status_code == 403


def test_fastapi_log_info_no_direct_url_for_non_s3(mock_s3_eval_file: str) -> None:
    class mapping_policy(FileMappingPolicy):
        async def map(self, request: Request, file: str) -> str:
            return f"memory://{file}"

        async def unmap(self, request: Request, file: str) -> str:
            return file.removeprefix("memory://")

    with fastapi.testclient.TestClient(
        fastapi_server.view_server_app(
            mapping_policy=mapping_policy(),
            generate_direct_urls=True,
        )
    ) as client:
        response = client.request("GET", f"/log-info/{mock_s3_eval_file}")
        response.raise_for_status()
        assert "direct_url" not in response.json()


def test_fastapi_authorization_middleware() -> None:
    class mapping_policy(FileMappingPolicy):
        async def map(self, request: Request, file: str) -> str:
            return f"memory://{file}"

        async def unmap(self, request: Request, file: str) -> str:
            return file.removeprefix("memory://")

    api = fastapi_server.view_server_app(mapping_policy=mapping_policy())
    from fastapi import FastAPI

    app = FastAPI()
    app.mount("/api", api)
    app.add_middleware(fastapi_server.authorization_middleware("Bearer secret123"))

    with fastapi.testclient.TestClient(app) as client:
        assert client.request("GET", "/api/events").status_code == 401
        assert (
            client.request(
                "GET", "/api/events", headers={"Authorization": "Bearer wrong"}
            ).status_code
            == 401
        )
        assert (
            client.request(
                "GET", "/api/events", headers={"Authorization": "Bearer secret123"}
            ).status_code
            == 200
        )


def test_fastapi_nan_metric(test_client: TestClient) -> None:
    file_path = "nan_test/2025-01-01T00-00-00+00-00_nantest_nanid.eval"
    full_path = f"memory://{file_path}"
    eval_log = inspect_ai.log.EvalLog(
        eval=inspect_ai.log.EvalSpec(
            created="2025-01-01T00:00:00Z",
            task="nantest",
            task_id="nanid",
            dataset=inspect_ai.log.EvalDataset(),
            model="model",
            config=inspect_ai.log.EvalConfig(),
        ),
        results=inspect_ai.log.EvalResults(
            scores=[
                inspect_ai.log.EvalScore(
                    name="accuracy",
                    scorer="my_scorer",
                    metrics={
                        "accuracy": inspect_ai.log.EvalMetric(
                            name="accuracy", value=float("nan")
                        ),
                        "inf_metric": inspect_ai.log.EvalMetric(
                            name="inf_metric", value=float("inf")
                        ),
                    },
                )
            ]
        ),
    )
    inspect_ai.log.write_eval_log(eval_log, full_path, "eval")
    response = test_client.request("GET", f"/logs/{file_path}")
    response.raise_for_status()
    scores = response.json()["results"]["scores"]
    assert math.isnan(scores[0]["metrics"]["accuracy"]["value"])
    assert math.isinf(scores[0]["metrics"]["inf_metric"]["value"])


def test_fastapi_only_dir_access_policy() -> None:
    policy = fastapi_server.OnlyDirAccessPolicy("/allowed/dir")
    assert asyncio.run(policy.can_read(None, "/allowed/dir/file.eval"))  # type: ignore[arg-type]
    assert not asyncio.run(policy.can_read(None, "/other/dir/file.eval"))  # type: ignore[arg-type]
    assert not asyncio.run(policy.can_read(None, "/allowed/directory/file.eval"))  # type: ignore[arg-type]
    assert not asyncio.run(policy.can_read(None, "/allowed/dir/../etc/passwd"))  # type: ignore[arg-type]
    assert not asyncio.run(policy.can_read(None, "unsupported://dir/file.eval"))  # type: ignore[arg-type]


def _request() -> Request:
    return Request({"type": "http", "method": "GET", "path": "/", "headers": []})


def _only_dir_policy_allows(policy: Any, file: Path) -> list[bool]:
    return [
        asyncio.run(check(_request(), file.as_uri()))
        for check in (policy.can_read, policy.can_delete, policy.can_write)
    ]


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_fastapi_only_dir_access_policy_rejects_symlinks_out_of_dir(
    tmp_path: Path,
) -> None:
    logs = tmp_path / "logs"
    outside = tmp_path / "outside"
    (logs / "sub").mkdir(parents=True)
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    (logs / "sub" / "run.eval").write_text("")
    (logs / "alias").symlink_to(outside, target_is_directory=True)
    (logs / "link.eval").symlink_to(outside / "secret.txt")
    (logs / "inside").symlink_to(logs / "sub", target_is_directory=True)
    policy = fastapi_server.OnlyDirAccessPolicy(str(logs))

    # through a symlinked directory, or a symlinked file, that leaves the dir
    assert not any(_only_dir_policy_allows(policy, logs / "alias" / "secret.txt"))
    assert not any(_only_dir_policy_allows(policy, logs / "alias" / "new.eval"))
    assert not any(_only_dir_policy_allows(policy, logs / "link.eval"))
    assert not asyncio.run(policy.can_list(_request(), (logs / "alias").as_uri()))

    # real files, files not yet written, and symlinks that stay inside the dir
    assert all(_only_dir_policy_allows(policy, logs / "sub" / "run.eval"))
    assert all(_only_dir_policy_allows(policy, logs / "sub" / "new.eval"))
    assert all(_only_dir_policy_allows(policy, logs / "inside" / "run.eval"))
    assert asyncio.run(policy.can_list(_request(), str(logs)))


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_fastapi_only_dir_access_policy_allows_symlinked_log_dir(
    tmp_path: Path,
) -> None:
    # the log dir itself may be a symlink; what matters is where files resolve
    real = tmp_path / "real"
    real.mkdir()
    (real / "run.eval").write_text("")
    link = tmp_path / "logs"
    link.symlink_to(real, target_is_directory=True)
    policy = fastapi_server.OnlyDirAccessPolicy(str(link))

    assert all(_only_dir_policy_allows(policy, link / "run.eval"))
    assert not any(_only_dir_policy_allows(policy, tmp_path / "other" / "run.eval"))


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_standalone_viewer_does_not_follow_symlinks_out_of_log_dir(
    tmp_path: Path,
) -> None:
    from inspect_ai._view.network import resolve_viewer_network_policy

    logs = tmp_path / "logs"
    outside = tmp_path / "outside"
    logs.mkdir()
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_bytes(b"outside-secret")
    (logs / "alias").symlink_to(outside, target_is_directory=True)
    linked = urllib.parse.quote((logs / "alias" / "secret.txt").as_uri(), safe="")

    app = fastapi_server.standalone_view_app(
        log_dir=str(logs),
        network_policy=resolve_viewer_network_policy(bind_host="127.0.0.1", port=7575),
    )
    with fastapi.testclient.TestClient(app, base_url="http://127.0.0.1:7575") as client:
        download = client.get(f"/api/log-download/{linked}")
        delete = client.delete(
            f"/api/log-delete/{linked}", headers={"X-Inspect-View-Request": "true"}
        )

    assert download.status_code == 403
    assert delete.status_code == 403
    assert secret.read_bytes() == b"outside-secret"


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_fastapi_only_dir_access_policy_rejects_wrapped_local_paths(
    tmp_path: Path,
) -> None:
    # a caching wrapper around a local path has the same canonical URI as the
    # plain path, and must not skip symlink resolution
    logs = tmp_path / "logs"
    outside = tmp_path / "outside"
    logs.mkdir()
    outside.mkdir()
    (outside / "run.eval").write_text("")
    (logs / "run.eval").write_text("")
    (logs / "alias").symlink_to(outside, target_is_directory=True)
    policy = fastapi_server.OnlyDirAccessPolicy(str(logs))

    for wrapper in ("simplecache", "filecache", "blockcache"):
        for prefix in (f"{wrapper}::file://", f"{wrapper}::"):
            file = f"{prefix}{logs}/alias/run.eval"
            for check in (
                policy.can_read,
                policy.can_delete,
                policy.can_write,
                policy.can_list,
            ):
                assert not asyncio.run(check(_request(), file)), file

    assert asyncio.run(policy.can_read(_request(), f"file://{logs}/run.eval"))


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_standalone_viewer_does_not_read_wrapped_symlink_out_of_log_dir(
    tmp_path: Path,
) -> None:
    from inspect_ai._view.network import resolve_viewer_network_policy

    logs = tmp_path / "logs"
    outside = tmp_path / "outside"
    logs.mkdir()
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"outside-secret")
    (logs / "alias").symlink_to(outside, target_is_directory=True)
    wrapped = urllib.parse.quote(
        f"simplecache::file://{logs}/alias/secret.txt", safe=""
    )

    app = fastapi_server.standalone_view_app(
        log_dir=str(logs),
        network_policy=resolve_viewer_network_policy(bind_host="127.0.0.1", port=7575),
    )
    with fastapi.testclient.TestClient(app, base_url="http://127.0.0.1:7575") as client:
        size = client.get(f"/api/log-size/{wrapped}")
        headers = client.get(f"/api/log-headers?file={wrapped}")

    assert size.status_code == 403
    assert headers.status_code == 403


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_standalone_viewer_does_not_read_symlinked_flow_or_eval_set(
    tmp_path: Path,
) -> None:
    from inspect_ai._view.network import resolve_viewer_network_policy

    logs = tmp_path / "logs"
    outside = tmp_path / "outside"
    (logs / "sub").mkdir(parents=True)
    (logs / "real").mkdir()
    outside.mkdir()
    (outside / "secret.txt").write_text("outside-secret")
    (logs / "flow.yaml").symlink_to(outside / "secret.txt")
    (logs / "eval-set.json").symlink_to(outside / "secret.txt")
    (logs / "sub" / "flow.yaml").symlink_to(outside / "secret.txt")
    (logs / "real" / "flow.yaml").write_text("name: real")
    # a symlink that stays inside the log dir keeps working
    (logs / "sub" / "inner").mkdir()
    (logs / "sub" / "inner" / "flow.yaml").symlink_to(logs / "real" / "flow.yaml")

    app = fastapi_server.standalone_view_app(
        log_dir=str(logs),
        network_policy=resolve_viewer_network_policy(bind_host="127.0.0.1", port=7575),
    )
    with fastapi.testclient.TestClient(app, base_url="http://127.0.0.1:7575") as client:
        flow = client.get("/api/flow")
        sub_flow = client.get("/api/flow", params={"dir": "sub"})
        eval_set = client.get("/api/eval-set")
        real_flow = client.get("/api/flow", params={"dir": "real"})
        inner_flow = client.get("/api/flow", params={"dir": "sub/inner"})
        no_eval_set = client.get("/api/eval-set", params={"dir": "real"})

    assert flow.status_code == 403
    assert sub_flow.status_code == 403
    assert eval_set.status_code == 403
    assert "outside-secret" not in flow.text + sub_flow.text + eval_set.text
    assert real_flow.status_code == 200
    assert real_flow.text == "name: real"
    assert inner_flow.status_code == 403
    assert "name: real" not in inner_flow.text
    assert no_eval_set.status_code == 200


@contextlib.contextmanager
def _standalone_client(
    log_dir: Path, authorization: str | None = None
) -> Generator[fastapi.testclient.TestClient, None, None]:
    from inspect_ai._view.network import resolve_viewer_network_policy

    app = fastapi_server.standalone_view_app(
        log_dir=str(log_dir),
        network_policy=resolve_viewer_network_policy(
            bind_host="127.0.0.1", port=7575, authorization=authorization
        ),
    )
    with fastapi.testclient.TestClient(app, base_url="http://127.0.0.1:7575") as client:
        yield client


def _standalone_log_url(endpoint: str, file: Path | str) -> str:
    return f"/api/{endpoint}/" + urllib.parse.quote(str(file), safe="/:")


_ROOTED_EDIT = {
    "edits": [{"type": "tags", "tags_add": ["qa_passed"], "tags_remove": []}],
    "provenance": {"author": "alice"},
}


def test_standalone_rooted_nested_log_operations(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    eval_file = Path(write_eval_log(logs / "sub", "run.eval"))
    json_file = logs / "sub" / "run.json"
    inspect_ai.log.write_eval_log(
        inspect_ai.log.EvalLog(
            status="success",
            eval=inspect_ai.log.EvalSpec(
                created="2025-01-01T00:00:00Z",
                task="task",
                task_id="task_id",
                dataset=inspect_ai.log.EvalDataset(),
                model="model",
                config=inspect_ai.log.EvalConfig(),
            ),
            samples=[inspect_ai.log.EvalSample(id=1, epoch=1, input="x", target="y")],
        ),
        str(json_file),
    )
    json_file.chmod(0o640)
    eval_bytes = eval_file.read_bytes()

    with _standalone_client(logs) as client:
        read = client.get(_standalone_log_url("logs", eval_file))
        header = client.get(
            _standalone_log_url("logs", eval_file),
            params={"header-only": "0"},
        )
        headers = client.get("/api/log-headers", params={"file": str(eval_file)})
        size = client.get(_standalone_log_url("log-size", eval_file))
        info = client.get(_standalone_log_url("log-info", eval_file))
        byte_range = client.get(
            _standalone_log_url("log-bytes", eval_file),
            params={"start": 2, "end": 5},
        )
        download = client.get(_standalone_log_url("log-download", eval_file))
        eval_edit = client.post(
            _standalone_log_url("log-edit", eval_file),
            json=_ROOTED_EDIT,
            headers=FRONTEND_REQUEST_HEADERS,
        )
        # the .eval edit persisted in the nested file, before it is deleted
        assert inspect_ai.log.read_eval_log(str(eval_file), header_only=True).tags == [
            "qa_passed"
        ]
        json_edit = client.post(
            _standalone_log_url("log-edit", json_file),
            json=_ROOTED_EDIT,
            headers=FRONTEND_REQUEST_HEADERS,
        )
        delete = client.request(
            "DELETE",
            _standalone_log_url("log-delete", eval_file),
            headers=FRONTEND_REQUEST_HEADERS,
        )

    for response in (
        read,
        header,
        headers,
        size,
        info,
        byte_range,
        download,
        eval_edit,
        json_edit,
        delete,
    ):
        assert response.status_code == 200, response.text
    assert read.json()["eval"]["task"] == "task"
    assert header.json().get("samples") is None
    assert headers.json()[0]["eval"]["task"] == "task"
    assert size.json() == len(eval_bytes)
    assert info.json() == {"size": len(eval_bytes)}
    assert byte_range.content == eval_bytes[2:6]
    assert download.content == eval_bytes
    assert eval_edit.json()["tags"] == ["qa_passed"]
    assert json_edit.json()["tags"] == ["qa_passed"]
    assert not eval_file.exists()
    persisted = inspect_ai.log.read_eval_log(str(json_file))
    assert persisted.tags == ["qa_passed"]
    assert persisted.samples is not None and len(persisted.samples) == 1
    if os.name != "nt":
        assert json_file.stat().st_mode & 0o777 == 0o640


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
@pytest.mark.parametrize("inside", [True, False])
def test_standalone_rooted_refuses_linked_logs(tmp_path: Path, inside: bool) -> None:
    """Links below the log directory are refused, inside or outside it."""
    logs = tmp_path / "logs"
    logs.mkdir()
    target_dir = logs / "real" if inside else tmp_path / "outside"
    target = Path(write_eval_log(target_dir, "run.eval"))
    target_bytes = target.read_bytes()
    file_link = logs / "link.eval"
    file_link.symlink_to(target)
    dir_link = logs / "linked"
    dir_link.symlink_to(target_dir, target_is_directory=True)
    through_dir = dir_link / "run.eval"

    with _standalone_client(logs) as client:
        for file in (file_link, through_dir):
            assert client.get(_standalone_log_url("logs", file)).status_code == 403
            assert client.get(_standalone_log_url("log-size", file)).status_code == 403
            assert client.get(_standalone_log_url("log-info", file)).status_code == 403
            assert (
                client.get(
                    _standalone_log_url("log-bytes", file),
                    params={"start": 0, "end": 3},
                ).status_code
                == 403
            )
            assert (
                client.get(_standalone_log_url("log-download", file)).status_code == 403
            )
            assert (
                client.get("/api/log-headers", params={"file": str(file)}).status_code
                == 403
            )
            assert (
                client.request(
                    "DELETE",
                    _standalone_log_url("log-delete", file),
                    headers=FRONTEND_REQUEST_HEADERS,
                ).status_code
                == 403
            )
        file_edit = client.post(
            _standalone_log_url("log-edit", file_link),
            json=_ROOTED_EDIT,
            headers=FRONTEND_REQUEST_HEADERS,
        )
        dir_edit = client.post(
            _standalone_log_url("log-edit", through_dir),
            json=_ROOTED_EDIT,
            headers=FRONTEND_REQUEST_HEADERS,
        )

    # A link at the log's own name keeps the established edit refusal when
    # it stays inside; every other refusal is a plain 403 naming no path.
    assert file_edit.status_code == (400 if inside else 403)
    if inside:
        assert file_edit.json() == {"detail": "This log is a symbolic link."}
    assert dir_edit.status_code == 403
    assert str(tmp_path) not in dir_edit.text
    assert file_link.is_symlink() and dir_link.is_symlink()
    assert target.read_bytes() == target_bytes


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_standalone_rooted_symlinked_log_dir(tmp_path: Path) -> None:
    """The log directory itself may be a link; both names for it work."""
    real = tmp_path / "real"
    first = Path(write_eval_log(real / "sub", "first.eval"))
    second = Path(write_eval_log(real / "sub", "second.eval"))
    link = tmp_path / "logs"
    link.symlink_to(real, target_is_directory=True)

    with _standalone_client(link) as client:
        via_link = client.get(_standalone_log_url("logs", link / "sub" / "first.eval"))
        via_real = client.get(_standalone_log_url("logs", second))
        edit = client.post(
            _standalone_log_url("log-edit", link / "sub" / "first.eval"),
            json=_ROOTED_EDIT,
            headers=FRONTEND_REQUEST_HEADERS,
        )
        delete = client.request(
            "DELETE",
            _standalone_log_url("log-delete", second),
            headers=FRONTEND_REQUEST_HEADERS,
        )

    assert via_link.status_code == 200
    assert via_real.status_code == 200
    assert edit.status_code == 200
    assert delete.status_code == 200
    assert inspect_ai.log.read_eval_log(str(first), header_only=True).tags == [
        "qa_passed"
    ]
    assert not second.exists()


def test_standalone_rooted_refuses_wrapped_local_paths(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    target = Path(write_eval_log(logs, "run.eval"))
    target_bytes = target.read_bytes()
    wrapped = f"simplecache::file://{target}"

    with _standalone_client(logs) as client:
        assert client.get(_standalone_log_url("logs", wrapped)).status_code == 403
        assert (
            client.get(
                _standalone_log_url("log-bytes", wrapped),
                params={"start": 0, "end": 3},
            ).status_code
            == 403
        )
        assert (
            client.post(
                _standalone_log_url("log-edit", wrapped),
                json=_ROOTED_EDIT,
                headers=FRONTEND_REQUEST_HEADERS,
            ).status_code
            == 403
        )
        assert (
            client.request(
                "DELETE",
                _standalone_log_url("log-delete", wrapped),
                headers=FRONTEND_REQUEST_HEADERS,
            ).status_code
            == 403
        )
    assert target.read_bytes() == target_bytes


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_standalone_authorized_viewer_keeps_path_based_access(
    tmp_path: Path,
) -> None:
    """With authorization configured, linked logs keep working as before."""
    logs = tmp_path / "logs"
    target = Path(write_eval_log(logs / "real", "run.eval"))
    link = logs / "link.eval"
    link.symlink_to(target)
    auth = {"authorization": "test-token"}

    with _standalone_client(logs, authorization="test-token") as client:
        read = client.get(_standalone_log_url("logs", link), headers=auth)
        edit = client.post(
            _standalone_log_url("log-edit", link),
            json=_ROOTED_EDIT,
            headers={**FRONTEND_REQUEST_HEADERS, **auth},
        )

    assert read.status_code == 200
    assert edit.status_code == 200
    assert inspect_ai.log.read_eval_log(str(target), header_only=True).tags == [
        "qa_passed"
    ]


async def test_rooted_stream_opens_eagerly_and_streams_range(
    tmp_path: Path,
) -> None:
    from inspect_ai._util.nofollow import UnsafePathError
    from inspect_ai._view.local_log_dir import LocalLogDir

    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "run.eval").write_bytes(b"0123456789")
    symlink_or_skip(logs / "link.eval", logs / "run.eval")
    local = LocalLogDir(str(logs))

    stream = await stream_log_bytes(
        str(logs / "run.eval"),
        start=2,
        end=7,
        stream_threshold_bytes=2,
        local=local,
    )
    assert not isinstance(stream, BytesIO)
    chunks = [chunk async for chunk in stream]
    assert b"".join(chunks) == b"234567"

    with pytest.raises(UnsafePathError):
        await stream_log_bytes(
            str(logs / "link.eval"), stream_threshold_bytes=2, local=local
        )


def test_standalone_rooted_single_json_log_file(tmp_path: Path) -> None:
    """A log directory naming one .json log serves that log, and only it."""
    logs = tmp_path / "logs"
    logs.mkdir()
    log_file = logs / "run.json"
    inspect_ai.log.write_eval_log(
        inspect_ai.log.read_eval_log(write_eval_log(logs, "seed.eval")),
        str(log_file),
    )
    other = logs / "other.json"
    other.write_bytes(log_file.read_bytes())
    (logs / "flow.yaml").write_text("name: sibling")
    (logs / "eval-set.json").write_text('{"eval_set_id": "x", "tasks": []}')

    with _standalone_client(log_file) as client:
        read = client.get(_standalone_log_url("logs", log_file))
        other_read = client.get(_standalone_log_url("logs", other))
        # only that file is in scope: sibling flow/manifest reads are refused
        flow = client.get("/api/flow")
        eval_set = client.get("/api/eval-set")
        root_flow = client.get("/api/flow", params={"dir": "/"})

    assert read.status_code == 200
    assert other_read.status_code == 403
    assert flow.status_code == 403
    assert eval_set.status_code == 403
    assert root_flow.status_code == 403


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_standalone_rooted_swap_after_validation_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A directory swapped for an outside link after validation is refused.

    This is the #7747 race: the swap is armed inside the access policy
    itself, so it lands after validation has approved the inside path and
    before the operation opens anything. On the path-based code this read
    returns the outside log and the delete removes it.
    """
    logs = tmp_path / "logs"
    outside = tmp_path / "outside"
    (logs / "sub").mkdir(parents=True)
    outside.mkdir()

    def write_json(path: Path, task: str) -> None:
        inspect_ai.log.write_eval_log(
            inspect_ai.log.EvalLog(
                status="success",
                eval=inspect_ai.log.EvalSpec(
                    created="2025-01-01T00:00:00Z",
                    task=task,
                    task_id="task_id",
                    dataset=inspect_ai.log.EvalDataset(),
                    model="model",
                    config=inspect_ai.log.EvalConfig(),
                ),
                samples=[
                    inspect_ai.log.EvalSample(id=1, epoch=1, input="x", target="y")
                ],
            ),
            str(path),
        )

    inside_file = logs / "sub" / "run.json"
    outside_file = outside / "run.json"
    write_json(inside_file, "inside")
    write_json(outside_file, "outside")
    outside_bytes = outside_file.read_bytes()

    armed = {"swap": False}
    original = fastapi_server.OnlyDirAccessPolicy._validate_log_dir

    def validate_then_swap(self: fastapi_server.OnlyDirAccessPolicy, file: str) -> bool:
        allowed = original(self, file)
        if allowed and armed["swap"]:
            armed["swap"] = False
            (logs / "sub").rename(logs / "sub-real")
            (logs / "sub").symlink_to(outside, target_is_directory=True)
        return allowed

    monkeypatch.setattr(
        fastapi_server.OnlyDirAccessPolicy, "_validate_log_dir", validate_then_swap
    )

    def restore() -> None:
        (logs / "sub").unlink()
        (logs / "sub-real").rename(logs / "sub")

    with _standalone_client(logs) as client:
        armed["swap"] = True
        read = client.get(_standalone_log_url("logs", inside_file))
        restore()
        armed["swap"] = True
        delete = client.request(
            "DELETE",
            _standalone_log_url("log-delete", inside_file),
            headers=FRONTEND_REQUEST_HEADERS,
        )
        restore()
        armed["swap"] = True
        edit = client.post(
            _standalone_log_url("log-edit", inside_file),
            json=_ROOTED_EDIT,
            headers=FRONTEND_REQUEST_HEADERS,
        )
        restore()

    assert read.status_code == 403
    assert delete.status_code == 403
    assert edit.status_code == 403
    assert "outside" not in read.text
    assert str(tmp_path) not in read.text + delete.text + edit.text
    assert outside_file.read_bytes() == outside_bytes
    assert inside_file.exists()


def test_rooted_json_edit_matches_path_based_bytes(tmp_path: Path) -> None:
    """A rooted .json edit persists the recorder's bytes, NaN included."""
    from inspect_ai._view.common import apply_log_edits
    from inspect_ai._view.local_log_dir import LocalLogDir
    from inspect_ai.log._edit import LogUpdate

    log = inspect_ai.log.EvalLog(
        status="success",
        eval=inspect_ai.log.EvalSpec(
            created="2025-01-01T00:00:00Z",
            task="task",
            task_id="task_id",
            dataset=inspect_ai.log.EvalDataset(),
            model="model",
            config=inspect_ai.log.EvalConfig(),
            metadata={"nan": float("nan")},
            task_args={"inf": float("inf")},
        ),
        samples=[
            inspect_ai.log.EvalSample(
                id=2,
                epoch=1,
                input="x2",
                target="y",
                scores={"s": Score(value=float("nan"))},
            ),
            inspect_ai.log.EvalSample(id=1, epoch=1, input="x1", target="y"),
        ],
        reductions=[
            inspect_ai.log.EvalSampleReductions(
                scorer="s",
                samples=[
                    inspect_ai.log.EvalSampleScore(
                        value={"unscored": float("nan")}, sample_id=1
                    )
                ],
            )
        ],
    )
    path_dir = tmp_path / "path"
    rooted_dir = tmp_path / "rooted"
    path_dir.mkdir()
    rooted_dir.mkdir()
    path_file = path_dir / "run.json"
    rooted_file = rooted_dir / "run.json"
    inspect_ai.log.write_eval_log(log, str(path_file))
    rooted_file.write_bytes(path_file.read_bytes())
    assert b"NaN" in path_file.read_bytes()

    edit = {
        "edits": [{"type": "tags", "tags_add": ["qa_passed"], "tags_remove": []}],
        "provenance": {"author": "alice", "timestamp": "2025-01-02T00:00:00Z"},
    }
    asyncio.run(apply_log_edits(str(path_file), LogUpdate.model_validate(edit)))
    asyncio.run(
        apply_log_edits(
            str(rooted_file),
            LogUpdate.model_validate(edit),
            local=LocalLogDir(str(rooted_dir)),
        )
    )

    assert rooted_file.read_bytes() == path_file.read_bytes()
    assert b"NaN" in rooted_file.read_bytes()
    assert b"Infinity" in rooted_file.read_bytes()


def test_standalone_rooted_missing_log_is_404(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    missing_eval = logs / "missing.eval"
    missing_json = logs / "missing.json"

    with _standalone_client(logs) as client:
        responses = [
            client.get(_standalone_log_url("logs", missing_eval)),
            client.get(_standalone_log_url("log-size", missing_eval)),
            client.get(_standalone_log_url("log-info", missing_eval)),
            client.get(
                _standalone_log_url("log-bytes", missing_eval),
                params={"start": 0, "end": 3},
            ),
            client.get(_standalone_log_url("log-download", missing_eval)),
            client.get("/api/log-headers", params={"file": str(missing_eval)}),
            client.request(
                "DELETE",
                _standalone_log_url("log-delete", missing_eval),
                headers=FRONTEND_REQUEST_HEADERS,
            ),
            client.post(
                _standalone_log_url("log-edit", missing_json),
                json=_ROOTED_EDIT,
                headers=FRONTEND_REQUEST_HEADERS,
            ),
        ]

    for response in responses:
        assert response.status_code == 404, response.text
        assert str(tmp_path) not in response.text


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
def test_standalone_rooted_fifo_is_refused_without_blocking(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    eval_fifo = logs / "run.eval"
    json_fifo = logs / "run.json"
    os.mkfifo(eval_fifo)
    os.mkfifo(json_fifo)

    with _standalone_client(logs) as client:
        responses = [
            client.get(_standalone_log_url("logs", eval_fifo)),
            client.get(_standalone_log_url("log-size", eval_fifo)),
            client.request(
                "DELETE",
                _standalone_log_url("log-delete", eval_fifo),
                headers=FRONTEND_REQUEST_HEADERS,
            ),
            client.post(
                _standalone_log_url("log-edit", eval_fifo),
                json=_ROOTED_EDIT,
                headers=FRONTEND_REQUEST_HEADERS,
            ),
            client.post(
                _standalone_log_url("log-edit", json_fifo),
                json=_ROOTED_EDIT,
                headers=FRONTEND_REQUEST_HEADERS,
            ),
        ]

    for response in responses:
        assert response.status_code == 403, response.text
    assert eval_fifo.exists() and json_fifo.exists()


def test_standalone_rooted_flow_and_eval_set_at_root(tmp_path: Path) -> None:
    """Dir empty or "/" reads flow.yaml / eval-set.json at the log root."""
    from inspect_ai._view.local_log_dir import LocalLogDir

    logs = tmp_path / "logs"
    (logs / "sub").mkdir(parents=True)
    (logs / "flow.yaml").write_text("name: root")
    (logs / "sub" / "flow.yaml").write_text("name: sub")
    (logs / "eval-set.json").write_text('{"eval_set_id": "root-set", "tasks": []}')

    with _standalone_client(logs) as client:
        for params in ({}, {"dir": ""}, {"dir": "/"}):
            flow = client.get("/api/flow", params=params)
            assert flow.status_code == 200, flow.text
            assert flow.text == "name: root"
            eval_set = client.get("/api/eval-set", params=params)
            assert eval_set.status_code == 200, eval_set.text
            assert eval_set.json()["eval_set_id"] == "root-set"

    # A rooted app with no default directory resolves the same way, and a
    # relative dir is relative to the log directory.
    app = fastapi_server.view_server_app(rooted_dir=LocalLogDir(str(logs)))
    with fastapi.testclient.TestClient(app) as client:
        for params in ({}, {"dir": ""}, {"dir": "/"}):
            flow = client.get("/flow", params=params)
            assert flow.status_code == 200, flow.text
            assert flow.text == "name: root"
            eval_set = client.get("/eval-set", params=params)
            assert eval_set.status_code == 200, eval_set.text
            assert eval_set.json()["eval_set_id"] == "root-set"
        sub_flow = client.get("/flow", params={"dir": "sub"})
        assert sub_flow.status_code == 200, sub_flow.text
        assert sub_flow.text == "name: sub"


def test_unsafe_path_handler_only_registered_when_rooted(tmp_path: Path) -> None:
    from inspect_ai._util.nofollow import UnsafePathError
    from inspect_ai._view.local_log_dir import LocalLogDir

    embedded = fastapi_server.view_server_app()
    rooted = fastapi_server.view_server_app(rooted_dir=LocalLogDir(str(tmp_path)))
    assert UnsafePathError not in embedded.exception_handlers
    assert UnsafePathError in rooted.exception_handlers


def test_normalize_uri_preserves_windows_drive() -> None:
    windows_uri = "file://C:/Users/example/logs/run.eval"
    assert normalize_uri(windows_uri) == windows_uri
    assert normalize_uri("file:///C:/Users/example/logs/run.eval") == windows_uri
    assert normalize_uri(urllib.parse.quote(windows_uri, safe="")) == windows_uri
    assert normalize_uri("file://c:/Users/example/logs/run.eval") == (
        "file://c:/Users/example/logs/run.eval"
    )


def test_fastapi_only_dir_access_policy_accepts_listed_file_uri(
    tmp_path: Path,
) -> None:
    log_file = write_eval_log(tmp_path, "run.eval")
    fs = inspect_ai._util.file.filesystem(log_file)
    listed_uri = fs.path_as_uri(fs.fs._strip_protocol(log_file))

    with fastapi.testclient.TestClient(
        fastapi_server.view_server_app(
            default_dir=str(tmp_path),
            access_policy=fastapi_server.OnlyDirAccessPolicy(str(tmp_path)),
        )
    ) as client:
        encoded_uri = urllib.parse.quote(listed_uri, safe="")
        response = client.get(f"/logs/{encoded_uri}")

    assert response.status_code == 200


def test_fastapi_only_dir_policy_integration(mock_s3_eval_file: str) -> None:
    class mapping_policy(FileMappingPolicy):
        async def map(self, request: Request, file: str) -> str:
            return f"memory://{file}"

        async def unmap(self, request: Request, file: str) -> str:
            return file.removeprefix("memory://")

    with fastapi.testclient.TestClient(
        fastapi_server.view_server_app(
            mapping_policy=mapping_policy(),
            access_policy=fastapi_server.OnlyDirAccessPolicy("mocked_eval_set"),
        )
    ) as client:
        assert client.request("GET", f"/logs/{mock_s3_eval_file}").status_code == 200
        assert client.request("GET", "/logs/other_dir/file.eval").status_code == 403


def test_fastapi_inspect_json_response_nan() -> None:
    resp = fastapi_server.InspectJsonResponse(
        content={"val": float("nan"), "inf": float("inf"), "neg_inf": float("-inf")}
    )
    assert isinstance(resp.body, bytes)
    body = resp.body.decode("utf-8")
    assert "NaN" in body
    assert "Infinity" in body
    assert "-Infinity" in body


def test_fastapi_log_bytes_beyond_file_size(
    test_client: TestClient, mock_s3_eval_file: str
) -> None:
    size_response = test_client.request("GET", f"/log-info/{mock_s3_eval_file}")
    size_response.raise_for_status()
    file_size = size_response.json()["size"]
    response = test_client.request(
        "GET", f"/log-bytes/{mock_s3_eval_file}?start=0&end={file_size + 1000}"
    )
    response.raise_for_status()
    assert len(response.content) == file_size
    if "Content-Length" in response.headers:
        assert int(response.headers["Content-Length"]) == len(response.content)


def test_fastapi_log_bytes_start_beyond_file_size(
    test_client: TestClient, mock_s3_eval_file: str
) -> None:
    size_response = test_client.request("GET", f"/log-info/{mock_s3_eval_file}")
    size_response.raise_for_status()
    file_size = size_response.json()["size"]
    response = test_client.request(
        "GET",
        f"/log-bytes/{mock_s3_eval_file}?start={file_size + 100}&end={file_size + 200}",
    )
    assert response.status_code == 416


# ═══════════════════════════════════════════════════════════════════════════
# Misc FastAPI server tests
# ═══════════════════════════════════════════════════════════════════════════


def test_log_size_endpoint(test_client: TestClient, mock_s3_eval_file: str) -> None:
    """GET /log-size/{log} returns file size as a JSON int."""
    response = test_client.request("GET", f"/log-size/{mock_s3_eval_file}")
    assert response.status_code == 200
    size = response.json()
    assert isinstance(size, int)
    assert size > 0


def test_flow_uses_map_file(test_client: TestClient) -> None:
    """/flow resolves directories through _map_file (like /eval-set)."""
    flow_dir = "memory://flow_mapped_dir"
    fs = inspect_ai._util.file.filesystem(flow_dir)
    fs.mkdir(flow_dir)
    with cast(
        ContextManager[IO[bytes]],
        fsspec.open(f"{flow_dir}/flow.yaml", "wb"),
    ) as f:
        f.write(b"steps:\n  - name: mapped_step\n")
    response = test_client.request("GET", "/flow?dir=flow_mapped_dir")
    response.raise_for_status()
    assert "mapped_step" in response.text


def test_generate_direct_urls_wired() -> None:
    """FastAPI view_server() accepts and forwards generate_direct_urls."""
    import inspect

    sig = inspect.signature(fastapi_server.view_server)
    assert "generate_direct_urls" in sig.parameters


def test_log_read_missing_file_returns_404(test_client: TestClient) -> None:
    """Reading a nonexistent log file returns 404."""
    response = test_client.request("GET", "/logs/nonexistent/file.eval")
    assert response.status_code == 404


@pytest.mark.parametrize(
    "endpoint",
    [
        pytest.param("/log-size/{path}", id="log-size"),
        pytest.param("/log-info/{path}", id="log-info"),
    ],
)
def test_missing_file_returns_404_not_500(
    view_client: ViewTestClient, endpoint: str
) -> None:
    """Endpoints return 404 (not 500) when the log file has been deleted."""
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    Path(full_path).unlink()
    url = endpoint.replace("{path}", full_path)
    resp = view_client.request("GET", url)
    assert resp.status_code == 404


def test_get_direct_url_returns_none_for_local_path(tmp_path: Path) -> None:
    f = tmp_path / "x.txt"
    f.write_text("hi")
    assert asyncio.run(get_direct_url(str(f))) is None


def test_get_direct_url_returns_url_for_s3(mock_s3: None) -> None:
    path = "s3://test-bucket/example.bin"
    with cast(
        ContextManager[IO[bytes]],
        fsspec.open(path, "wb"),
    ) as f:
        f.write(b"hi")

    url = asyncio.run(get_direct_url(path))
    assert url is not None
    assert url.startswith("http")
    assert "test-bucket" in url


# ═══════════════════════════════════════════════════════════════════════════
# /pending-sample-data-urls tests
# ═══════════════════════════════════════════════════════════════════════════


def test_api_pending_sample_data_urls_no_buffer(
    view_client: ViewTestClient,
) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    resp = view_client.request(
        "GET",
        f"/pending-sample-data-urls?log={urllib.parse.quote_plus(full_path)}"
        "&id=x&epoch=0",
    )
    assert resp.status_code == 404


def test_api_pending_sample_data_urls_local_has_null_direct_url(
    view_client: ViewTestClient,
) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    _create_sample_buffer(full_path)

    resp = view_client.request(
        "GET",
        f"/pending-sample-data-urls?log={urllib.parse.quote_plus(full_path)}"
        "&id=sample1&epoch=0",
    )
    resp.raise_for_status()
    body = resp.json()
    assert len(body["segments"]) >= 1
    for seg in body["segments"]:
        assert seg["direct_url"] is None
        assert seg["member_name"] == "sample1_0.json"


def test_api_pending_sample_data_urls_prunes_by_cursor(
    view_client: ViewTestClient,
) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    _create_multi_segment_sample_buffer(full_path, num_segments=3)
    # Segments are constructed with last_event_id=i+1 and
    # last_attachment_id=0, so only segment 2 (last_event_id=3) has any
    # dimension above the cursors below.
    resp = view_client.request(
        "GET",
        f"/pending-sample-data-urls?log={urllib.parse.quote_plus(full_path)}"
        "&id=sample1&epoch=0"
        "&last-event-id=2&after-attachment-id=0"
        "&after-message-pool-id=0&after-call-pool-id=0",
    )
    resp.raise_for_status()
    body = resp.json()
    assert [s["id"] for s in body["segments"]] == [2]


def test_api_pending_sample_data_urls_has_more_default_false(
    view_client: ViewTestClient,
) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    _create_sample_buffer(full_path)

    resp = view_client.request(
        "GET",
        f"/pending-sample-data-urls?log={urllib.parse.quote_plus(full_path)}"
        "&id=sample1&epoch=0",
    )
    resp.raise_for_status()
    body = resp.json()
    assert body["has_more"] is False


def test_api_pending_sample_data_urls_truncates_to_max_segments(
    view_client: ViewTestClient,
) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    _create_multi_segment_sample_buffer(full_path, num_segments=3)

    resp = view_client.request(
        "GET",
        f"/pending-sample-data-urls?log={urllib.parse.quote_plus(full_path)}"
        "&id=sample1&epoch=0&max-segments=2",
    )
    resp.raise_for_status()
    body = resp.json()
    assert [s["id"] for s in body["segments"]] == [0, 1]
    assert body["has_more"] is True


def test_api_pending_sample_data_urls_max_segments_exact_fit(
    view_client: ViewTestClient,
) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    _create_multi_segment_sample_buffer(full_path, num_segments=3)

    resp = view_client.request(
        "GET",
        f"/pending-sample-data-urls?log={urllib.parse.quote_plus(full_path)}"
        "&id=sample1&epoch=0&max-segments=3",
    )
    resp.raise_for_status()
    body = resp.json()
    assert [s["id"] for s in body["segments"]] == [0, 1, 2]
    assert body["has_more"] is False


def test_api_pending_sample_data_urls_numeric_id_stored_as_int(
    view_client: ViewTestClient,
) -> None:
    # Sample.id is `int | str` and round-trips with whichever type was
    # written; URL params are always str. The handler must match either.
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    _create_sample_buffer_with_id(full_path, sample_id=42)

    resp = view_client.request(
        "GET",
        f"/pending-sample-data-urls?log={urllib.parse.quote_plus(full_path)}"
        "&id=42&epoch=0",
    )
    resp.raise_for_status()
    body = resp.json()
    assert len(body["segments"]) == 1
    assert body["segments"][0]["member_name"] == "42_0.json"


def test_api_pending_sample_data_urls_numeric_id_stored_as_str(
    view_client: ViewTestClient,
) -> None:
    # Counterpart of the int case: when Sample.id was constructed from a
    # numeric string, the manifest stores `"0"`. A naive `int(id)` coercion
    # would miss this and 404, sending the client to the slow proxy path.
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    _create_sample_buffer_with_id(full_path, sample_id="0")

    resp = view_client.request(
        "GET",
        f"/pending-sample-data-urls?log={urllib.parse.quote_plus(full_path)}"
        "&id=0&epoch=0",
    )
    resp.raise_for_status()
    body = resp.json()
    assert len(body["segments"]) == 1
    assert body["segments"][0]["member_name"] == "0_0.json"


def test_api_pending_sample_data_urls_tail_returns_last_n(
    view_client: ViewTestClient,
) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    _create_multi_segment_sample_buffer(full_path, num_segments=5)

    resp = view_client.request(
        "GET",
        f"/pending-sample-data-urls?log={urllib.parse.quote_plus(full_path)}"
        "&id=sample1&epoch=0&tail=true&max-segments=2",
    )
    resp.raise_for_status()
    body = resp.json()
    assert [s["id"] for s in body["segments"]] == [3, 4]
    assert body["has_more"] is False


def test_api_pending_sample_data_urls_tail_without_cap_returns_all(
    view_client: ViewTestClient,
) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    _create_multi_segment_sample_buffer(full_path, num_segments=3)

    resp = view_client.request(
        "GET",
        f"/pending-sample-data-urls?log={urllib.parse.quote_plus(full_path)}"
        "&id=sample1&epoch=0&tail=true",
    )
    resp.raise_for_status()
    body = resp.json()
    assert [s["id"] for s in body["segments"]] == [0, 1, 2]
    assert body["has_more"] is False


def _make_s3_eval_log(status: str = "success") -> inspect_ai.log.EvalLog:
    return inspect_ai.log.EvalLog(
        status=status,  # type: ignore[arg-type]
        eval=inspect_ai.log.EvalSpec(
            created="2025-01-01T00:00:00Z",
            task="task",
            task_id="task_id",
            dataset=inspect_ai.log.EvalDataset(),
            model="model",
            config=inspect_ai.log.EvalConfig(),
        ),
    )


def _write_eval_log_to_s3(s3_path: str, status: str = "success") -> None:
    """Write a minimal eval log to an s3:// path. Uses the moto-mocked bucket.

    Defaults to a finished log (``status="success"``) so edit tests pass
    the in-progress gate; override for tests that need a running log.
    """
    inspect_ai.log.write_eval_log(_make_s3_eval_log(status), s3_path, "eval")


async def _write_eval_log_to_s3_async(s3_path: str, status: str = "success") -> None:
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("header.json", to_json_safe(_make_s3_eval_log(status), indent=None))
    async with AsyncFilesystem() as fs:
        await fs.write_file(s3_path, buffer.getvalue())


def test_api_log_returns_etag_header_for_s3(mock_s3: None, tmp_path: Path) -> None:
    s3_log = "s3://test-bucket/2025-01-01T00-00-00+00-00_etag_read.eval"
    _write_eval_log_to_s3(s3_log)

    client = ViewTestClient(tmp_path)
    try:
        resp = client.request("GET", f"/logs/{s3_log}")
        resp.raise_for_status()
        assert resp.headers.get("etag") is not None
        assert resp.headers["etag"] != ""
    finally:
        client.close()


def test_api_log_no_etag_header_for_local(view_client: ViewTestClient) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    write_eval_log(view_client.log_dir, fname)
    resp = view_client.request("GET", view_client.log_url("logs", fname))
    resp.raise_for_status()
    assert "etag" not in resp.headers


def test_api_log_info_returns_etag_for_s3(mock_s3: None, tmp_path: Path) -> None:
    """`get_log_info` should expose the S3 ETag so the client can prime `If-Match`.

    Without this, the new ETag protection is reachable only on the
    second-and-later edit (the chained-edit fallback), and a save that races
    a concurrent external edit silently last-writer-wins.
    """
    s3_log = "s3://test-bucket/2025-01-01T00-00-00+00-00_etag_info.eval"
    _write_eval_log_to_s3(s3_log)

    client = ViewTestClient(tmp_path)
    try:
        info = client.request("GET", f"/log-info/{s3_log}")
        info.raise_for_status()
        body = info.json()
        assert isinstance(body.get("etag"), str) and body["etag"]
        # Should match the ETag the read endpoint returns.
        read_resp = client.request("GET", f"/logs/{s3_log}")
        read_resp.raise_for_status()
        assert body["etag"] == read_resp.headers["etag"]
    finally:
        client.close()


def test_api_log_info_no_etag_for_local(view_client: ViewTestClient) -> None:
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    write_eval_log(view_client.log_dir, fname)
    resp = view_client.request("GET", view_client.log_url("log-info", fname))
    resp.raise_for_status()
    body = resp.json()
    # Local filesystem has no ETag concept; the field should be omitted.
    assert "etag" not in body or body["etag"] is None


def test_api_log_edit_s3_returns_new_etag(mock_s3: None, tmp_path: Path) -> None:
    s3_log = "s3://test-bucket/2025-01-01T00-00-00+00-00_etag_edit.eval"
    _write_eval_log_to_s3(s3_log)

    client = ViewTestClient(tmp_path)
    try:
        # Read once to capture current ETag.
        read_resp = client.request("GET", f"/logs/{s3_log}")
        read_resp.raise_for_status()
        original_etag = read_resp.headers["etag"]

        # Edit with matching If-Match — should succeed and return a new ETag.
        edit_resp = client.frontend_request(
            "POST",
            f"/log-edit/{s3_log}",
            headers={"If-Match": original_etag},
            json={
                "edits": [
                    {"type": "tags", "tags_add": ["qa_passed"], "tags_remove": []}
                ],
                "provenance": {"author": "alice"},
            },
        )
        edit_resp.raise_for_status()
        new_etag = edit_resp.headers.get("etag")
        assert new_etag is not None
        assert new_etag != original_etag

        # A follow-up GET should return the new ETag.
        confirm_resp = client.request("GET", f"/logs/{s3_log}")
        confirm_resp.raise_for_status()
        assert confirm_resp.headers["etag"] == new_etag
        assert confirm_resp.json()["tags"] == ["qa_passed"]
    finally:
        client.close()


def test_api_log_edit_returns_atomic_write_etag_during_race(
    mock_s3: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The edit response must identify its write, not a later S3 object."""
    from inspect_ai.log._recorders import eval as eval_recorder

    s3_log = "s3://test-bucket/2025-01-01T00-00-00+00-00_etag_race.eval"
    _write_eval_log_to_s3(s3_log)
    original_put = eval_recorder._s3_put_object
    later_etag = None

    async def racing_put(async_fs, bucket, key, body, etag):
        nonlocal later_etag
        write_etag = await original_put(async_fs, bucket, key, body, etag)
        if etag is not None:
            client = await async_fs.s3_client_async()
            response = await client.put_object(
                Bucket=bucket, Key=key, Body=b"concurrent writer"
            )
            later_etag = str(response["ETag"]).strip('"')
        return write_etag

    monkeypatch.setattr(eval_recorder, "_s3_put_object", racing_put)

    client = ViewTestClient(tmp_path)
    try:
        read_resp = client.request("GET", f"/logs/{s3_log}")
        read_resp.raise_for_status()
        edit_resp = client.frontend_request(
            "POST",
            f"/log-edit/{s3_log}",
            headers={"If-Match": read_resp.headers["etag"]},
            json={
                "edits": [
                    {"type": "tags", "tags_add": ["writer_a"], "tags_remove": []}
                ],
                "provenance": {"author": "alice"},
            },
        )

        edit_resp.raise_for_status()
        assert later_etag is not None
        assert edit_resp.headers["etag"] != later_etag
    finally:
        client.close()


def test_api_log_edit_s3_stale_if_match_returns_412(
    mock_s3: None, tmp_path: Path
) -> None:
    s3_log = "s3://test-bucket/2025-01-01T00-00-00+00-00_etag_stale.eval"
    _write_eval_log_to_s3(s3_log)

    client = ViewTestClient(tmp_path)
    try:
        read_resp = client.request("GET", f"/logs/{s3_log}")
        read_resp.raise_for_status()
        original_etag = read_resp.headers["etag"]

        # First edit succeeds (consumes the ETag).
        first = client.frontend_request(
            "POST",
            f"/log-edit/{s3_log}",
            headers={"If-Match": original_etag},
            json={
                "edits": [{"type": "tags", "tags_add": ["a"], "tags_remove": []}],
                "provenance": {"author": "alice"},
            },
        )
        first.raise_for_status()

        # Second edit with the now-stale ETag should 412.
        second = client.frontend_request(
            "POST",
            f"/log-edit/{s3_log}",
            headers={"If-Match": original_etag},
            json={
                "edits": [{"type": "tags", "tags_add": ["b"], "tags_remove": []}],
                "provenance": {"author": "bob"},
            },
        )
        assert second.status_code == 412

        # The stale write must not have been applied.
        confirm = client.request("GET", f"/logs/{s3_log}")
        confirm.raise_for_status()
        assert confirm.json()["tags"] == ["a"]
    finally:
        client.close()


def test_api_log_edit_s3_without_if_match_succeeds(
    mock_s3: None, tmp_path: Path
) -> None:
    """Omitting If-Match falls back to last-writer-wins (no conditional check).

    Matches the existing behavior of `write_eval_log(..., if_match_etag=None)`.
    """
    s3_log = "s3://test-bucket/2025-01-01T00-00-00+00-00_etag_optional.eval"
    _write_eval_log_to_s3(s3_log)

    client = ViewTestClient(tmp_path)
    try:
        resp = client.frontend_request(
            "POST",
            f"/log-edit/{s3_log}",
            json={
                "edits": [{"type": "tags", "tags_add": ["x"], "tags_remove": []}],
                "provenance": {"author": "alice"},
            },
        )
        resp.raise_for_status()
        # ETag still surfaced on the response so the client can switch to
        # conditional writes on the next round-trip.
        assert resp.headers.get("etag") is not None
    finally:
        client.close()


def test_api_pending_sample_data_urls_s3_populates_direct_url(
    mock_s3: None, tmp_path: Path
) -> None:
    s3_log = "s3://test-bucket/2025-01-01T00-00-00+00-00_task_taskid.eval"
    eval_log = inspect_ai.log.EvalLog(
        eval=inspect_ai.log.EvalSpec(
            created="2025-01-01T00:00:00Z",
            task="task",
            task_id="task_id",
            dataset=inspect_ai.log.EvalDataset(),
            model="model",
            config=inspect_ai.log.EvalConfig(),
        )
    )
    inspect_ai.log.write_eval_log(eval_log, s3_log, "eval")
    _create_sample_buffer(s3_log)

    client = ViewTestClient(tmp_path)
    try:
        resp = client.request(
            "GET",
            f"/pending-sample-data-urls?log={urllib.parse.quote_plus(s3_log)}"
            "&id=sample1&epoch=0",
        )
        resp.raise_for_status()
        body = resp.json()
    finally:
        client.close()

    assert len(body["segments"]) == 1
    direct_url = body["segments"][0]["direct_url"]
    assert direct_url is not None
    assert direct_url.startswith("http")
    assert "test-bucket" in direct_url


_FAKE_DIRECT_URL = "https://test-bucket.s3.example/presigned"


def _standalone_client_with_fake_presigning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    viewer_csp: bool,
) -> tuple[TestClient, Path, list[str]]:
    """A standalone view app whose presigning is faked and recorded."""
    from inspect_ai._view import common
    from inspect_ai._view._csp import CSP_FILENAME
    from inspect_ai._view.network import resolve_viewer_network_policy

    presigned: list[str] = []

    async def fake_get_direct_url(path: str) -> str | None:
        presigned.append(path)
        return _FAKE_DIRECT_URL

    monkeypatch.setattr(common, "get_direct_url", fake_get_direct_url)

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    (dist_dir / "index.html").write_text("<html>viewer</html>", encoding="utf-8")
    if viewer_csp:
        (dist_dir / CSP_FILENAME).write_text(
            json.dumps({"version": 1, "directives": {"connect-src": ["'self'"]}}),
            encoding="utf-8",
        )
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    app = fastapi_server.standalone_view_app(
        log_dir=str(log_dir),
        network_policy=resolve_viewer_network_policy(bind_host="127.0.0.1", port=7575),
        generate_direct_urls=True,
        dist_dir=dist_dir,
    )
    return TestClient(app, base_url="http://localhost:7575"), log_dir, presigned


@pytest.mark.parametrize("viewer_csp", [False, True], ids=["no-csp", "csp"])
def test_standalone_log_info_direct_url_disabled_by_viewer_csp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, viewer_csp: bool
) -> None:
    client, log_dir, presigned = _standalone_client_with_fake_presigning(
        tmp_path, monkeypatch, viewer_csp=viewer_csp
    )
    log = write_eval_log(log_dir, "2025-01-01T00-00-00+00-00_task_taskid.eval")
    with client:
        resp = client.get(f"/api/log-info/{log}")
    resp.raise_for_status()

    if viewer_csp:
        assert "direct_url" not in resp.json()
        assert presigned == []
    else:
        assert resp.json()["direct_url"] == _FAKE_DIRECT_URL
        assert presigned == [log]


@pytest.mark.parametrize("viewer_csp", [False, True], ids=["no-csp", "csp"])
def test_standalone_pending_sample_data_urls_disabled_by_viewer_csp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, viewer_csp: bool
) -> None:
    client, log_dir, presigned = _standalone_client_with_fake_presigning(
        tmp_path, monkeypatch, viewer_csp=viewer_csp
    )
    log = write_eval_log(log_dir, "2025-01-01T00-00-00+00-00_task_taskid.eval")
    _create_sample_buffer(log)
    with client:
        resp = client.get(
            f"/api/pending-sample-data-urls?log={urllib.parse.quote_plus(log)}"
            "&id=sample1&epoch=0"
        )
    resp.raise_for_status()

    segments = resp.json()["segments"]
    assert len(segments) == 1
    if viewer_csp:
        assert segments[0]["direct_url"] is None
        assert presigned == []
    else:
        assert segments[0]["direct_url"] == _FAKE_DIRECT_URL
        assert len(presigned) == 1


def test_standalone_logs_when_viewer_csp_disables_direct_urls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger=fastapi_server.logger.name):
        _standalone_client_with_fake_presigning(tmp_path, monkeypatch, viewer_csp=True)
    records = [r for r in caplog.records if "direct S3 URLs" in r.getMessage()]
    assert [r.levelno for r in records] == [logging.INFO]


async def test_get_log_bytes_local_does_not_block_event_loop(tmp_path: Path) -> None:
    """A local byte-range read must not pin the event loop.

    `get_log_bytes` reads local files via asyncfiles' anyio-backed reader,
    so a large read yields to the loop instead of running to completion in
    one blocking `fs.read_bytes`. We guard that by monitoring loop lateness
    while the read runs: a blocking read stalls the loop for ~the entire
    read duration, a non-blocking one barely at all.

    The assertion is relative (stall vs. read duration) so it is
    independent of machine speed and file size. It would fail if the local
    path regressed to a synchronous read.
    """
    # Build a file large enough that a single synchronous read takes long
    # enough to dwarf scheduler jitter (a 1MB buffer reused to keep the
    # write cheap and the bytes non-sparse so the read isn't elided).
    log_file = tmp_path / "big.bin"
    size = 256 * 1024 * 1024
    chunk = b"\xa5" * (1024 * 1024)
    with open(log_file, "wb") as f:
        for _ in range(size // len(chunk)):
            f.write(chunk)

    path = log_file.as_posix()

    # Warm the page cache before monitoring: a cold first read off slow disk
    # inflates read_duration with I/O wait that also skews the stall ratio.
    with open(log_file, "rb") as f:
        while f.read(len(chunk)):
            pass

    async with event_loop_monitor(interval=0.002) as stats:
        # let the monitor establish its cadence before the read starts
        await anyio.sleep(0.02)
        start = time.monotonic()
        data = await get_log_bytes(path, 0, size - 1)
        read_duration = time.monotonic() - start
        # let the monitor wake and record the post-block tick
        await anyio.sleep(0.01)

    assert len(data) == size
    # Sanity: the read must be substantial enough for the signal to mean
    # something (guards against a no-op fast path elsewhere).
    assert read_duration > 0.01, f"read too fast to be meaningful: {read_duration:.4f}s"

    # A blocking read stalls the loop for ~100% of its duration; 0.8 keeps
    # full discriminating power while tolerating GIL/scheduler contention.
    stalled_fraction = stats.max_lateness / read_duration
    assert stats.max_lateness < read_duration * 0.8, (
        f"event loop stalled {stats.max_lateness_ms:.0f}ms during a "
        f"{read_duration * 1000:.0f}ms local read "
        f"({stalled_fraction:.0%} of it) — the read is blocking the loop"
    )


async def test_event_loop_monitor_propagates_body_exception_bare() -> None:
    """Exceptions raised in the monitored block propagate unwrapped.

    anyio task groups wrap body exceptions in an ExceptionGroup; the
    monitor unwraps so callers' `except SpecificError` keeps working.
    """
    with pytest.raises(ValueError):
        async with event_loop_monitor():
            raise ValueError("boom")

    # it keeps its own cause and context
    with pytest.raises(ValueError) as excinfo:
        async with event_loop_monitor():
            try:
                raise KeyError("context")
            except KeyError:
                raise ValueError("boom") from OSError("cause")
    assert repr(excinfo.value.__cause__) == "OSError('cause')"
    assert repr(excinfo.value.__context__) == "KeyError('context')"


async def _consume(stream: Any) -> bytes:
    chunks = []
    async for chunk in stream:
        chunks.append(chunk)
    return b"".join(chunks)


async def test_stream_log_bytes_streams_large_local_file(tmp_path: Path) -> None:
    """Local files over the stream threshold are streamed, not buffered.

    Regression guard: this path previously fell through to the S3-only
    branch and raised "Expected S3FileSystem" for any local file larger
    than the threshold (notably `/log-download` of a >50MB local log).

    A low `stream_threshold_bytes` forces the streaming branch with a
    small file. The result must be an async byte stream (not a buffered
    `BytesIO`) that yields the exact file contents.
    """
    payload = bytes(range(256)) * 4096  # 1MB of non-uniform bytes
    log_file = tmp_path / "log.bin"
    log_file.write_bytes(payload)
    path = log_file.as_posix()

    # full file, threshold below the file size -> streaming branch
    stream = await stream_log_bytes(path, stream_threshold_bytes=16)
    assert not isinstance(stream, BytesIO)
    assert await _consume(stream) == payload

    # ranged read whose size exceeds the threshold also streams, returning
    # exactly the requested (inclusive) range
    ranged = await stream_log_bytes(path, 10, 99, stream_threshold_bytes=16)
    assert not isinstance(ranged, BytesIO)
    assert await _consume(ranged) == payload[10:100]


def test_api_log_download_content_length_matches_body_when_stat_is_stale(
    view_client: ViewTestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Content-Length must come from the actual body, not an earlier stat.

    In-progress .eval files are rewritten in place, so the size measured
    before the read can disagree with the bytes actually read. Simulate
    that race deterministically by making the endpoint's get_log_size
    over-report: the download must still succeed with the real bytes and
    a Content-Length that matches them (previously the stale size was
    stamped on the response, producing a header/body mismatch that makes
    clients abort the download).
    """
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    actual_size = Path(full_path).stat().st_size

    async def stale_get_log_size(log_file: str, local: object = None) -> int:
        return actual_size + 1000

    monkeypatch.setattr(fastapi_server, "get_log_size", stale_get_log_size)

    resp = view_client.request("GET", view_client.log_url("log-download", fname))
    resp.raise_for_status()
    assert len(resp.content) == actual_size
    content_length = resp.headers.get("content-length")
    if content_length is not None:
        assert int(content_length) == len(resp.content)


async def test_stream_log_bytes_local_streams_in_large_chunks(tmp_path: Path) -> None:
    """The local streaming branch must pull large chunks per receive.

    Iterating a ByteReceiveStream directly uses anyio's 64KB default —
    one worker-thread hop per 64KB, which throttles large downloads. The
    streaming branch reads 1MB per receive, so a multi-MB stream must
    yield chunks larger than 64KB (the final chunk may be short).
    """
    payload = bytes(range(256)) * (3 * 4096)  # 3MB
    log_file = tmp_path / "log.bin"
    log_file.write_bytes(payload)

    stream = await stream_log_bytes(log_file.as_posix(), stream_threshold_bytes=16)
    assert not isinstance(stream, BytesIO)
    chunks = [chunk async for chunk in stream]
    assert b"".join(chunks) == payload
    assert any(len(chunk) > 65536 for chunk in chunks), (
        f"all {len(chunks)} chunks were <= 64KB — the stream is using "
        "anyio's default receive size (one thread hop per 64KB)"
    )


async def test_stream_log_bytes_local_does_not_restat_known_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A known file size must not be re-stat'ed by the read path.

    stream_log_bytes resolves the open-ended range itself, so the
    get_log_bytes it delegates to must never call get_log_size (which is
    a synchronous fs.info on the event loop for local files — previously
    every /log-download stat'ed the file twice).
    """
    payload = b"x" * 1024
    log_file = tmp_path / "log.bin"
    log_file.write_bytes(payload)

    calls = 0
    real_get_log_size = inspect_ai._view.common.get_log_size

    async def counting_get_log_size(log_file: str) -> int:
        nonlocal calls
        calls += 1
        return await real_get_log_size(log_file)

    monkeypatch.setattr(inspect_ai._view.common, "get_log_size", counting_get_log_size)

    result = await stream_log_bytes(log_file.as_posix(), log_file_size=len(payload))
    assert isinstance(result, BytesIO)
    assert result.getvalue() == payload
    assert calls == 0, (
        f"get_log_size called {calls}x despite log_file_size being supplied"
    )


async def test_stream_log_bytes_local_stale_low_size_reads_to_eof(
    tmp_path: Path,
) -> None:
    """A stale-low log_file_size must not truncate an open-ended local read.

    In-progress .eval files grow between the caller's stat and the read;
    log_file_size may only route buffered-vs-streaming, never bound the
    bytes. Simulate the race with a log_file_size smaller than the file:
    both branches must return the full current contents.
    """
    payload = bytes(range(256)) * 16  # 4KB of non-uniform bytes
    log_file = tmp_path / "grow.bin"
    log_file.write_bytes(payload)
    path = log_file.as_posix()

    # stale size below threshold -> buffered branch
    buffered = await stream_log_bytes(path, log_file_size=len(payload) // 2)
    assert isinstance(buffered, BytesIO)
    assert buffered.getvalue() == payload

    # stale size above threshold -> streaming branch
    streamed = await stream_log_bytes(
        path, log_file_size=len(payload) // 2, stream_threshold_bytes=16
    )
    assert not isinstance(streamed, BytesIO)
    assert await _consume(streamed) == payload


def test_api_log_download_returns_full_body_when_stat_is_stale_low(
    view_client: ViewTestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file that grows between stat and read must download in full.

    Counterpart to the stale over-report test above: an under-reported
    size is the dangerous direction, since a truncated body ships with a
    matching framework-computed Content-Length — 200 OK, silently corrupt
    .eval, nothing for the client to detect.
    """
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    full_path = write_eval_log(view_client.log_dir, fname)
    actual_size = Path(full_path).stat().st_size

    async def stale_get_log_size(log_file: str, local: object = None) -> int:
        return actual_size // 2

    monkeypatch.setattr(fastapi_server, "get_log_size", stale_get_log_size)

    resp = view_client.request("GET", view_client.log_url("log-download", fname))
    resp.raise_for_status()
    assert resp.content == Path(full_path).read_bytes()


class _FakeBody:
    """Stands in for the aiobotocore StreamingBody handed out by stream_log_bytes."""

    def __init__(self, chunks: int = 1, release_error: bool = False) -> None:
        self.chunks = chunks
        self.release_error = release_error
        self.started = False
        self.streamed = 0
        self.released = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.started = True
        for _ in range(self.chunks):
            self.streamed += 1
            yield b"chunk"

    def release(self) -> None:
        self.released += 1
        if self.release_error:
            raise ValueError("release failed")


def _asgi_scope() -> dict[str, Any]:
    # uvicorn's h11 channel sends 2.3, which takes starlette's task-group
    # branch. It never sends 2.4 for HTTP, so only 2.3 is worth pinning.
    return {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}}


async def _idle_receive() -> Any:
    await anyio.sleep_forever()


async def _send_failing_on_response_start(message: Any) -> None:
    assert message["type"] == "http.response.start"
    raise RuntimeError("client went away")


def _patch_stream_log_bytes(monkeypatch: pytest.MonkeyPatch) -> list[_FakeBody]:
    """Replace stream_log_bytes with a fake, returning the bodies it hands out."""
    bodies: list[_FakeBody] = []

    async def fake_stream_log_bytes(*args: Any, **kwargs: Any) -> _FakeBody:
        body = _FakeBody()
        bodies.append(body)
        return body

    monkeypatch.setattr(fastapi_server, "stream_log_bytes", fake_stream_log_bytes)
    return bodies


async def test_releasing_streaming_response_releases_unstarted_body() -> None:
    """An iterator starlette never started still gets released."""
    body = _FakeBody()

    with pytest.raises(RuntimeError, match="client went away"):
        await fastapi_server.ReleasingStreamingResponse(body)(
            _asgi_scope(), _idle_receive, _send_failing_on_response_start
        )

    assert not body.started
    assert body.released == 1


async def test_releasing_streaming_response_releases_on_disconnect() -> None:
    """A disconnect cancels the iterator mid-yield, so only the response can release."""
    body = _FakeBody(chunks=1000)
    streaming = anyio.Event()

    async def send(message: Any) -> None:
        if message["type"] == "http.response.body":
            streaming.set()
            await anyio.sleep(0)

    async def receive() -> Any:
        await streaming.wait()
        return {"type": "http.disconnect"}

    with anyio.fail_after(5):
        await fastapi_server.ReleasingStreamingResponse(body)(
            _asgi_scope(), receive, send
        )

    assert body.streamed < body.chunks
    assert body.released == 1


async def test_releasing_streaming_response_does_not_mask_request_failure() -> None:
    """A failing release() must not replace whatever ended the request."""
    body = _FakeBody(release_error=True)

    with pytest.raises(RuntimeError, match="client went away"):
        await fastapi_server.ReleasingStreamingResponse(body)(
            _asgi_scope(), _idle_receive, _send_failing_on_response_start
        )

    assert body.released == 1


@pytest.mark.parametrize("endpoint", ["log-bytes", "log-download"])
def test_api_streaming_endpoints_release_body(
    endpoint: str, view_client: ViewTestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both streaming endpoints must wire up ReleasingStreamingResponse."""
    bodies = _patch_stream_log_bytes(monkeypatch)
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    write_eval_log(view_client.log_dir, fname)

    url = view_client.log_url(endpoint, fname)
    # start/end are required on log-bytes; the fake ignores the range.
    resp = view_client.request("GET", f"{url}?start=0&end=6")

    resp.raise_for_status()
    assert resp.content == b"chunk"
    assert [body.released for body in bodies] == [1]


def test_api_log_download_encodes_non_latin1_filename(
    view_client: ViewTestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A log name above U+00FF must not break (or leak) the download.

    Starlette encodes headers as latin-1, so such a name would raise in the
    response constructor, after which nothing can release an acquired body.
    """
    bodies = _patch_stream_log_bytes(monkeypatch)
    fname = "2025-01-01T00-00-00+00-00_task€_taskid.eval"
    write_eval_log(view_client.log_dir, fname)

    resp = view_client.request("GET", view_client.log_url("log-download", fname))

    resp.raise_for_status()
    assert "utf-8''" in resp.headers["content-disposition"]
    assert [body.released for body in bodies] == [1]


# ═══════════════════════════════════════════════════════════════════════════
# HTTP(S) log reads do not follow redirects
# ═══════════════════════════════════════════════════════════════════════════


class _LogHTTPServer:
    """A local HTTP server that serves one directory, or redirects every request.

    Supports HEAD, GET and single `Range: bytes=a-b` requests, which is what
    fsspec's HTTP filesystem sends. Records each request path it receives.
    """

    def __init__(
        self,
        root: Path | None = None,
        redirect_to: str | None = None,
        host: str = "127.0.0.1",
    ):
        import http.server
        import socket
        import threading

        requests: list[str] = []
        self.requests = requests

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_HEAD(self) -> None:
                self._respond(body=False)

            def do_GET(self) -> None:
                self._respond(body=True)

            def _respond(self, body: bool) -> None:
                requests.append(self.path)
                if redirect_to is not None:
                    self.send_response(302)
                    self.send_header("Location", redirect_to + self.path)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                assert root is not None
                target = root / urllib.parse.unquote(self.path.lstrip("/"))
                if not target.is_file():
                    self.send_error(404)
                    return
                data = target.read_bytes()
                status = 200
                range_header = self.headers.get("Range")
                if range_header is not None:
                    start_s, end_s = range_header.removeprefix("bytes=").split("-")
                    start = int(start_s)
                    end = int(end_s) if end_s else len(data) - 1
                    data = data[start : end + 1]
                    status = 206
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                if body:
                    self.wfile.write(data)

        server_class = http.server.ThreadingHTTPServer
        url_host = host
        if ":" in host:

            class IPv6Server(http.server.ThreadingHTTPServer):
                address_family = socket.AF_INET6

            server_class = IPv6Server
            url_host = f"[{host}]"
        self._server = server_class((host, 0), Handler)
        self.url = f"http://{url_host}:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@contextlib.contextmanager
def _http_view_client(base_url: str) -> Generator[TestClient, Any, None]:
    """A view server whose log paths map to URLs under `base_url`."""

    class mapping_policy(FileMappingPolicy):
        async def map(self, request: Request, file: str) -> str:
            return f"{base_url}/{file}"

        async def unmap(self, request: Request, file: str) -> str:
            return file.removeprefix(f"{base_url}/")

    app = fastapi_server.view_server_app(mapping_policy=mapping_policy())
    with fastapi.testclient.TestClient(app, raise_server_exceptions=False) as client:
        yield client


@pytest.fixture
def http_log_servers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[tuple[_LogHTTPServer, _LogHTTPServer, str], Any, None]:
    """A server holding a log, and a second server redirecting to the first.

    Yields (target, redirector, log file name).
    """
    # Async HTTP filesystems are cached and keep the event loop they were
    # created on; each TestClient runs its own loop.
    monkeypatch.setattr(inspect_ai._view.common, "_async_connections", {})
    _drop_http_filesystems()
    fname = "2025-01-01T00-00-00+00-00_task_taskid.eval"
    write_eval_log(tmp_path, fname)
    target = _LogHTTPServer(root=tmp_path)
    redirector = _LogHTTPServer(redirect_to=target.url)
    try:
        yield target, redirector, fname
    finally:
        _drop_http_filesystems()
        redirector.close()
        target.close()


def _drop_http_filesystems() -> None:
    """Close and forget the cached HTTP filesystems.

    An asynchronous `HTTPFileSystem` does not close its aiohttp session when
    it is dropped. The garbage collector then logs "Unclosed client session",
    and the record can land in the transcript of a later test.
    """
    http = fsspec.get_filesystem_class("http")
    for fs in inspect_ai._view.common._async_connections.values():
        if isinstance(fs, http) and fs._session is not None:
            http.close_session(None, fs._session)
    inspect_ai._view.common._async_connections.clear()
    http.clear_instance_cache()


_HTTP_READ_ROUTES = [
    "/log-size/{fname}",
    "/log-info/{fname}",
    "/log-bytes/{fname}?start=0&end=99",
    "/log-download/{fname}",
    "/logs/{fname}",
    "/logs/{fname}?header-only=0",
    "/log-headers?file={quoted}",
]


def _http_route(route: str, fname: str) -> str:
    return route.format(fname=fname, quoted=urllib.parse.quote_plus(fname))


@pytest.mark.parametrize("route", _HTTP_READ_ROUTES)
def test_http_log_read_does_not_follow_redirect(
    http_log_servers: tuple[_LogHTTPServer, _LogHTTPServer, str], route: str
) -> None:
    target, redirector, fname = http_log_servers
    with _http_view_client(redirector.url) as client:
        resp = client.get(_http_route(route, fname))
    assert resp.status_code == 502
    assert resp.json() == {"detail": fastapi_server.HTTP_REDIRECT_REFUSED_MESSAGE}
    assert redirector.requests
    assert target.requests == []


def test_http_log_read_redirect_log_omits_url_secrets(
    http_log_servers: tuple[_LogHTTPServer, _LogHTTPServer, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    target, _redirector, fname = http_log_servers
    secret_target = target.url.replace("http://", "http://user:target-secret@")
    redirector = _LogHTTPServer(redirect_to=secret_target)

    class mapping_policy(FileMappingPolicy):
        async def map(self, request: Request, file: str) -> str:
            return f"{redirector.url}/{file}?sig=request-secret&part=2"

        async def unmap(self, request: Request, file: str) -> str:
            return file

    app = fastapi_server.view_server_app(mapping_policy=mapping_policy())
    try:
        with caplog.at_level(logging.WARNING, logger=fastapi_server.__name__):
            with fastapi.testclient.TestClient(app) as client:
                resp = client.get(f"/log-bytes/{fname}?start=0&end=99")
    finally:
        redirector.close()
    assert resp.status_code == 502
    assert target.requests == []
    # both URLs keep their parameters, with credentials redacted by name
    shown_target = target.url.replace("http://", "http://<redacted>@")
    assert (
        f"HTTP redirect from {redirector.url}/{fname}?sig=<redacted>&part=2 "
        f"to {shown_target}/{fname}?sig=<redacted>&part=2 was not followed."
    ) in caplog.text
    assert "secret" not in caplog.text


def _ipv6_loopback_available() -> bool:
    import socket

    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
            sock.bind(("::1", 0))
        return True
    except OSError:
        return False


@pytest.mark.parametrize("url_form", ["ipv6_host", "colons_in_file_name"])
@pytest.mark.parametrize(
    "route",
    # /logs and /log-headers read through fsspec's URL parser, which already
    # treats `::` as a chain separator, so they fail on these URLs on main
    [r for r in _HTTP_READ_ROUTES if not r.startswith(("/logs/", "/log-headers"))],
)
def test_http_log_read_with_double_colon_is_not_a_chain(
    http_log_servers: tuple[_LogHTTPServer, _LogHTTPServer, str],
    tmp_path: Path,
    route: str,
    url_form: str,
) -> None:
    """A direct HTTP URL containing `::` reads, and its redirects are refused."""
    if url_form == "ipv6_host":
        if not _ipv6_loopback_available():
            pytest.skip("IPv6 loopback is not available")
        host = "::1"
        _target, _redirector, fname = http_log_servers
    else:
        host = "127.0.0.1"
        fname = "2025-01-01T00-00-00+00-00_task::taskid.eval"
        write_eval_log(tmp_path, fname)
    target = _LogHTTPServer(root=tmp_path, host=host)
    redirector = _LogHTTPServer(redirect_to=target.url, host=host)
    try:
        with _http_view_client(target.url) as client:
            direct = client.get(_http_route(route, fname))
        direct.raise_for_status()
        target_requests = len(target.requests)
        # cached HTTP filesystems keep the first client's event loop
        _drop_http_filesystems()
        with _http_view_client(redirector.url) as client:
            redirected = client.get(_http_route(route, fname))
    finally:
        redirector.close()
        target.close()
    assert target_requests > 0
    assert redirected.status_code == 502
    assert len(target.requests) == target_requests


@pytest.mark.parametrize("cache", ["simplecache", "filecache", "blockcache"])
def test_http_log_read_refuses_chained_http_url(
    http_log_servers: tuple[_LogHTTPServer, _LogHTTPServer, str], cache: str
) -> None:
    target, redirector, fname = http_log_servers
    log_dir = f"{cache}::{redirector.url}"
    app = fastapi_server.view_server_app(
        access_policy=fastapi_server.OnlyDirAccessPolicy(log_dir)
    )
    with fastapi.testclient.TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get(f"/log-bytes/{log_dir}/{fname}?start=0&end=99")
    assert resp.status_code >= 400
    assert redirector.requests == []
    assert target.requests == []
    with inspect_ai._util.file.refuse_http_redirects():
        with pytest.raises(ValueError, match="Chained URLs over HTTP"):
            filesystem(f"{log_dir}/{fname}")


@skip_if_trio
async def test_async_connection_keeps_non_http_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An app that opens the S3 connection at startup keeps using it.

    Options changed after startup (here `version_aware`) would otherwise make
    the request-time lookup build a second instance.
    """
    monkeypatch.setattr(inspect_ai._view.common, "_async_connections", {})
    s3 = inspect_ai._view.common.async_connection("s3://")
    s3_options = dict(
        inspect_ai._util.file.DEFAULT_FS_OPTIONS["s3"], version_aware=True
    )
    monkeypatch.setitem(inspect_ai._util.file.DEFAULT_FS_OPTIONS, "s3", s3_options)
    with inspect_ai._util.file.refuse_http_redirects():
        assert inspect_ai._view.common.async_connection("s3://") is s3


@pytest.mark.parametrize("route", _HTTP_READ_ROUTES)
def test_http_log_read_direct(
    http_log_servers: tuple[_LogHTTPServer, _LogHTTPServer, str],
    tmp_path: Path,
    route: str,
) -> None:
    target, _redirector, fname = http_log_servers
    data = (tmp_path / fname).read_bytes()
    with _http_view_client(target.url) as client:
        resp = client.get(_http_route(route, fname))
    resp.raise_for_status()
    if route.startswith("/log-size"):
        assert resp.json() == len(data)
    elif route.startswith("/log-info"):
        assert resp.json()["size"] == len(data)
    elif route.startswith("/log-bytes"):
        assert resp.content == data[:100]
    elif route.startswith("/log-download"):
        assert resp.content == data
    elif route.startswith("/log-headers"):
        assert resp.json()[0]["eval"]["task"] == "task"
    else:
        assert resp.json()["eval"]["task"] == "task"


def test_refuse_http_redirects_scope(
    http_log_servers: tuple[_LogHTTPServer, _LogHTTPServer, str],
) -> None:
    target, redirector, fname = http_log_servers
    url = f"{redirector.url}/{fname}"
    with inspect_ai._util.file.refuse_http_redirects():
        with pytest.raises(
            inspect_ai._util.file.HTTPRedirectError, match="was not followed"
        ):
            filesystem(url).read_bytes(url)
    assert target.requests == []

    # outside the context a redirect is followed as before
    data = filesystem(url).read_bytes(url)
    assert data == filesystem(f"{target.url}/{fname}").read_bytes(
        f"{target.url}/{fname}"
    )


class _StopViewServer(Exception):
    pass


def _view_server_preflight(log_dir: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """Run view_server() up to app construction and return the resolved log dir.

    Also checks that redirect refusal has ended before the app is built.
    """
    resolved: list[str] = []

    def stop(log_dir: str, **kwargs: Any) -> None:
        assert not inspect_ai._util.file.http_redirects_refused()
        resolved.append(log_dir)
        raise _StopViewServer()

    monkeypatch.setattr(fastapi_server, "standalone_view_app", stop)
    with pytest.raises(_StopViewServer):
        fastapi_server.view_server(log_dir=log_dir)
    return resolved[0]


def test_view_server_startup_does_not_follow_redirect(
    http_log_servers: tuple[_LogHTTPServer, _LogHTTPServer, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, redirector, _fname = http_log_servers
    with pytest.raises(
        inspect_ai._util.file.HTTPRedirectError, match="was not followed"
    ):
        _view_server_preflight(f"{redirector.url}/logs", monkeypatch)
    assert redirector.requests
    assert target.requests == []


def test_view_server_startup_direct(
    http_log_servers: tuple[_LogHTTPServer, _LogHTTPServer, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, _redirector, fname = http_log_servers
    log_dir = _view_server_preflight(f"{target.url}/{fname}", monkeypatch)
    assert log_dir == f"{target.url}/{fname}"
    assert target.requests


def test_view_server_serves_log_dir_given_with_parent_segments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inspect_ai._view.network import resolve_viewer_network_policy

    # _view_server_preflight() replaces standalone_view_app until teardown
    standalone_view_app = fastapi_server.standalone_view_app
    logs = tmp_path / "logs"
    work = tmp_path / "work"
    logs.mkdir()
    work.mkdir()
    log_file = write_eval_log(logs, "run.eval")
    monkeypatch.chdir(work)

    # as in `inspect view --log-dir ../logs`
    log_dir = _view_server_preflight("../logs", monkeypatch)
    fs = inspect_ai._util.file.filesystem(log_file)
    assert log_dir == fs.path_as_uri(os.path.realpath(logs))

    app = standalone_view_app(
        log_dir=log_dir,
        network_policy=resolve_viewer_network_policy(bind_host="127.0.0.1", port=7575),
    )
    with fastapi.testclient.TestClient(app, base_url="http://127.0.0.1:7575") as client:
        listed_dir = client.get("/api/log-dir")
        listed_files = client.get("/api/log-files")
        names = [f["name"] for f in listed_files.json()["files"]]
        size = client.get(f"/api/log-size/{urllib.parse.quote(names[0], safe='')}")

    assert listed_dir.status_code == 200
    assert listed_files.status_code == 200
    assert names == [f"{log_dir}/run.eval"]
    assert size.status_code == 200
