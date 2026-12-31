"""Tamper-evident logs, against moto server.

Runs real evals (mockllm, react agents, parallel and serial tool stages, a
sub-agent used as a tool, two sub-agents at once, streamed output) with the
tamper-evident store on, then runs the tamper check on the store and the .eval files. The
tampering tests change a clean run's .eval file or store, then run the
`inspect log tamper-check` command and check its findings. See
design/tamper-evident-logs-findings.md.
"""

import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import replace
from functools import partial, reduce
from pathlib import Path
from typing import Any, ClassVar, Literal, NamedTuple
from unittest.mock import MagicMock, patch

import anyio
import pytest
from botocore.exceptions import EndpointConnectionError, ReadTimeoutError
from click.testing import CliRunner
from test_helpers.mm3_collision import DECOY, PAYLOAD
from test_helpers.tamper_evident_agents import (
    add,
    agent_task,
    run,
    scripted_call,
    scripted_output,
)
from test_helpers.tamper_evident_gates import cancel_gates
from test_helpers.tamper_evident_http import HttpServerStore, http_tamper_evident_server
from test_helpers.tamper_evident_moto import (
    BUCKET,
    CliResult,
    MotoStore,
    StoreUnderTest,
    moto_tamper_evident_store,
)
from test_helpers.utils import is_docker_installed

from inspect_ai import (
    SampleSource,
    Task,
    TaskSource,
    enqueue_task,
    eval,
    eval_async,
    eval_retry,
    eval_set,
    score,
    task,
)
from inspect_ai._cli.log import log_command
from inspect_ai._cli.log_tamper_check import CHECKED, tamper_check_command
from inspect_ai._cli.score import score_command as score_cli_command
from inspect_ai._control.cancel import cancel_task
from inspect_ai._control.eval_state import get_eval_states
from inspect_ai._eval.score import (
    ScoreAction,
    _get_updated_events,
    _get_updated_scores,
)
from inspect_ai._eval.task.log import TaskLogger
from inspect_ai._util.content import ContentReasoning, ContentText
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.file import local_path
from inspect_ai._util.hash import mm3_hash
from inspect_ai._util.registry import _registry
from inspect_ai._view.common import delete_log
from inspect_ai.agent import (
    BridgedToolsSpec,
    agent_bridge,
    react,
    sandbox_agent_bridge,
)
from inspect_ai.dataset import Sample
from inspect_ai.event import (
    InfoEvent,
    LoggerEvent,
    ModelEvent,
    ScoreEvent,
    SpanBeginEvent,
    ToolEvent,
)
from inspect_ai.event._checkpoint import CheckpointEvent
from inspect_ai.hooks import (
    Hooks,
    RunStart,
    SampleAttemptEnd,
    SampleEnd,
    SampleEvent,
    SampleInit,
    SampleScoring,
    hooks,
)
from inspect_ai.log import (
    EvalLog,
    EvalSample,
    EvalSpec,
    ProvenanceData,
    edit_score,
    invalidate_samples,
    list_eval_logs,
    merge_eval_log_shards,
    read_eval_log,
    read_eval_log_async,
    recover_eval_log,
    write_eval_log,
)
from inspect_ai.log._recorders.buffer.database import SampleBufferDatabase
from inspect_ai.log._recorders.buffer.types import (
    BufferEventRow,
    BufferRows,
)
from inspect_ai.log._recorders.eval import EvalRecorder
from inspect_ai.log._tamper_evident._lineage import LineageEntry, check_resume
from inspect_ai.log._tamper_evident._records import (
    CHECKPOINT,
    CLOSING,
    RESCORE_MARKER_SOURCE,
    RESCORES,
    RESUME,
    START,
    STORE_VERSION,
    CheckpointRecord,
    EvalClosingRecord,
    RescoreMarker,
    RescoreSampleRecord,
    RescoreStartRecord,
    ResumeRecord,
    SampleAttemptRef,
    SampleClosingRecord,
    SampleRecord,
    StartRecord,
)
from inspect_ai.log._tamper_evident._s3 import S3Store, s3_client
from inspect_ai.log._tamper_evident._store import (
    TamperEvidentStore,
    TamperEvidentStoreError,
    put,
    sample_key_part,
    store_from_url,
)
from inspect_ai.log._tamper_evident._tamper_check import (
    FindingKind,
    TamperCheckReport,
    _display_key,
    _event_diff,
    _event_version_problems,
    _read_eval,
    _rebuild_rows,
    read_eval_nonce,
)
from inspect_ai.log._tamper_evident._writer import (
    RESCORE_NONCE_ENV,
    EvalRecordWriter,
    store_boundary,
)
from inspect_ai.model import (
    ChatCompletionChoice,
    ChatMessage,
    ChatMessageAssistant,
    GenerateConfig,
    ModelAPI,
    ModelOutput,
    get_model,
    modelapi,
)
from inspect_ai.model._providers.mockllm import MockLLM
from inspect_ai.model._stream import (
    StreamTextEvent,
    model_stream_requested,
    report_model_stream_delta,
    report_model_stream_start,
)
from inspect_ai.scorer import (
    Score,
    ScoreEdit,
    Scorer,
    Target,
    includes,
    match,
    mean,
    scorer,
)
from inspect_ai.scorer._scorer import unique_scorer_name
from inspect_ai.solver import (
    Generate,
    Solver,
    TaskState,
    empty_attempt,
    generate,
    solver,
    use_tools,
)
from inspect_ai.tool import Tool, ToolCall, ToolChoice, ToolInfo, bash, tool
from inspect_ai.util import CheckpointConfig, checkpointer, sandbox
from inspect_ai.util._checkpoint._layout import (
    eval_checkpoints_dir,
    sample_checkpoints_dir,
)
from inspect_ai.util._checkpoint._layout.sample_checkpoints_dir import (
    sample_dir_name,
    write_checkpoint_file,
)

# ---------------------------------------------------------------- fixtures


@pytest.fixture(scope="module")
def moto_store() -> Iterator[MotoStore]:
    with moto_tamper_evident_store() as store:
        yield store


@pytest.fixture
def evalhost_env(moto_store: MotoStore, monkeypatch: pytest.MonkeyPatch) -> MotoStore:
    """The eval host's environment, with a store prefix of the test's own.

    Evals write to the store when given ``tamper_evident_store=store.url``.
    """
    store = replace(moto_store, url=f"s3://{BUCKET}/{uuid.uuid4().hex}")
    for key, value in store.env(store.evalhost).items():
        monkeypatch.setenv(key, value)
    return store


@pytest.fixture(params=["s3", "http"])
def any_store_env(
    request: pytest.FixtureRequest,
    moto_store: MotoStore,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[StoreUnderTest]:
    """The eval host's environment for a store of the test's own: S3 on moto, or the HTTP folder server."""
    if request.param == "s3":
        store: StoreUnderTest = replace(
            moto_store, url=f"s3://{BUCKET}/{uuid.uuid4().hex}"
        )
        for key, value in store.host_env().items():
            monkeypatch.setenv(key, value)
        yield store
        return
    root = tmp_path_factory.mktemp("store")
    with http_tamper_evident_server(root) as endpoint:
        store = HttpServerStore(endpoint)
        for key, value in store.host_env().items():
            monkeypatch.setenv(key, value)
        yield store


def tamper_check(store: StoreUnderTest, log_dir: Path) -> TamperCheckReport:
    return store.tamper_check(log_dir)


def logged_samples(store: StoreUnderTest, eval_id: str) -> list[str]:
    """The samples the eval closing record lists as in the .eval file."""
    body = store.read(f"{eval_id}/{CLOSING}")
    return EvalClosingRecord.model_validate_json(body).logged


TamperCheckCli = Callable[..., CliResult]


@pytest.fixture
def tamper_check_cli() -> TamperCheckCli:
    """Runs `inspect log tamper-check` (a subprocess)."""

    def run(store: StoreUnderTest, log_dir: str | Path) -> CliResult:
        return store.tamper_check_cli(log_dir)

    return run


class CleanRun(NamedTuple):
    """An agent eval with one sample, run with the store on, that the tamper check finds nothing in."""

    store: MotoStore
    log_dir: Path
    log: EvalLog

    @property
    def eval_id(self) -> str:
        return self.log.eval.eval_id

    @property
    def location(self) -> Path:
        return Path(self.log.location)

    def sample_key(self, last: str | int, attempt: int = 1) -> str:
        """Key (under the store prefix) of a record of sample s0, epoch 1."""
        return f"{self.eval_id}/s0.1/{attempt}/{last}"

    def records(self) -> int:
        """Number of sample records of s0, from its closing record."""
        return SampleClosingRecord.model_validate_json(
            self.read(self.sample_key(CLOSING))
        ).records

    def read(self, key: str) -> bytes:
        return self.store.read(key)

    def put(self, key: str, body: str | bytes, if_none_match: bool = True) -> None:
        """Put as the eval host: it can add keys, never read or delete them."""
        self.store.client(self.store.evalhost).put_object(
            Bucket=BUCKET,
            Key=f"{self.store.prefix}/{key}",
            Body=body,
            **({"IfNoneMatch": "*"} if if_none_match else {}),
        )

    def forged_record(self, seq: int, *events: dict[str, Any], attempt: int = 1) -> str:
        """A sample record of s0 from someone without the eval's nonce."""
        return SampleRecord(
            eval_id=self.eval_id,
            nonce=FORGED_NONCE,
            sample=SampleAttemptRef(sample_id="s0", epoch=1, attempt=attempt),
            seq=seq,
            rows=BufferRows(
                events=[
                    BufferEventRow(event_id=e["uuid"], data=json.dumps(e))
                    for e in events
                ]
            ),
        ).model_dump_json()

    def stored_events(self, seq: int) -> list[dict[str, Any]]:
        record = SampleRecord.model_validate_json(self.read(self.sample_key(seq)))
        return [json.loads(row.data) for row in record.rows.events]


FORGED_NONCE = "0" * 64


@pytest.fixture
def clean_run(evalhost_env: MotoStore, tmp_path: Path) -> CleanRun:
    log = run(agent_task(samples=1), tmp_path, tamper_evident_store=evalhost_env.url)
    assert log.status == "success", log.error
    assert tamper_check(evalhost_env, tmp_path).findings == []
    return CleanRun(evalhost_env, tmp_path, log)


class StoreRun(NamedTuple):
    """``CleanRun`` on any store: the run, without access to the store's records."""

    store: StoreUnderTest
    log_dir: Path
    log: EvalLog

    @property
    def eval_id(self) -> str:
        return self.log.eval.eval_id

    @property
    def location(self) -> Path:
        return Path(self.log.location)


@pytest.fixture
def any_clean_run(any_store_env: StoreUnderTest, tmp_path: Path) -> StoreRun:
    """``clean_run`` on S3 or on the HTTP store."""
    log = run(agent_task(samples=1), tmp_path, tamper_evident_store=any_store_env.url)
    assert log.status == "success", log.error
    assert tamper_check(any_store_env, tmp_path).findings == []
    return StoreRun(any_store_env, tmp_path, log)


def edit_sample(clean: CleanRun, edit: Callable[[EvalSample], None]) -> None:
    """Edit sample s0 of the .eval file with inspect's own log API."""
    log = read_eval_log(clean.location)
    assert log.samples
    edit(log.samples[0])
    write_eval_log(log, clean.location)


def edit_zip_entry(path: Path, name: str, edit: Callable[[Any], Any]) -> None:
    """Edit one JSON entry of a .eval file's zip in place, as a person with a zip tool could."""
    with zipfile.ZipFile(path) as zf:
        entries = {info.filename: zf.read(info) for info in zf.infolist()}
    entries[name] = json.dumps(edit(json.loads(entries[name]))).encode()
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for entry, data in entries.items():
            zf.writestr(entry, data)


def assert_fails_with(result: CliResult, *kinds: str) -> None:
    """The check found evidence of tampering, with exactly these finding kinds."""
    assert result.exit_code != 0, result.output
    assert result.kinds() == set(kinds), result.output
    assert (
        f"{len(result.findings())} finding(s).\nEvidence of tampering detected."
        in result.output
    )


# --------------------------------------------------------- end-to-end runs


# ------------------------------------------------- supported setups matrix

# Each supported setup (docs/tamper-evident-logs.qmd, "Supported Setups") runs
# once honestly and once with a failed store write at each boundary it has.
# A failed write must stop the run or leave it inconclusive, never give a
# finding.

Refuse = Callable[[int, list[str]], bool]
"""Whether to refuse a put, from the ordinal of its eval (in start-record order) and its key's parts."""


class Failure(NamedTuple):
    """A failed write at one boundary, and the outcome it must have."""

    refuse: Refuse
    outcome: Literal["sample", "eval", "rescore"]
    """``sample``: the run stops, and sample s0 of eval ``eval`` is
    inconclusive. ``eval``: eval ``eval`` is inconclusive. ``rescore``: the
    rescore stops."""
    eval: int = 0


def sample_write(last: str, *, eval: int = 0, attempt: str = "1") -> Failure:
    """Refuse sample s0's record ``last`` (a sequence number or ``CLOSING``)."""
    return Failure(
        lambda ordinal, parts: ordinal == eval and parts[1:] == ["s0.1", attempt, last],
        "sample",
        eval,
    )


def eval_closing_write(eval: int = 0) -> Failure:
    return Failure(
        lambda ordinal, parts: ordinal == eval and parts[1:] == [CLOSING],
        "eval",
        eval,
    )


def rescore_write(last: Literal["start", "sample", "closing"]) -> Failure:
    return Failure(
        lambda _, parts: (
            parts[0] == RESCORES
            and {START: "start", CLOSING: "closing"}.get(parts[3], "sample") == last
        ),
        "rescore",
    )


Setup = Callable[[MotoStore, Path, Path], bool]
"""Runs a setup with the store (store, log dir, failures file); returns whether its last run completed."""


def _eval_one(store: MotoStore, log_dir: Path, task: Task, **kwargs: Any) -> bool:
    log = eval(
        task,
        model=kwargs.pop("model", "mockllm/model"),
        log_dir=str(log_dir),
        display="none",
        tamper_evident_store=store.url,
        **kwargs,
    )[0]
    return log.status == "success"


def _tool_then_submit(call: ToolCall) -> Callable[..., ModelOutput]:
    def outputs(input: list[ChatMessage], *_: Any) -> ModelOutput:
        if not any(isinstance(m, ChatMessageAssistant) for m in input):
            return scripted_output("", call)
        return scripted_output("", scripted_call("s1", "submit", answer="42"))

    return outputs


def plain_setup(store: MotoStore, log_dir: Path, _: Path) -> bool:
    return _eval_one(
        store,
        log_dir,
        Task(
            dataset=[Sample(id="s0", input="hi", target="Default")], scorer=includes()
        ),
    )


def host_tool_setup(store: MotoStore, log_dir: Path, _: Path) -> bool:
    return _eval_one(
        store,
        log_dir,
        Task(
            dataset=[Sample(id="s0", input="go", target="42")],
            solver=react(tools=[add()]),
            scorer=includes(),
        ),
        model=get_model(
            "mockllm/model",
            custom_outputs=_tool_then_submit(scripted_call("a1", "add", x=1, y=2)),
        ),
    )


def sandbox_tool_setup(store: MotoStore, log_dir: Path, _: Path) -> bool:
    return _eval_one(
        store,
        log_dir,
        Task(
            dataset=[Sample(id="s0", input="go", target="42")],
            solver=react(tools=[bash()]),
            scorer=includes(),
            sandbox="local",
        ),
        model=get_model(
            "mockllm/model",
            custom_outputs=_tool_then_submit(
                scripted_call("b1", "bash", cmd="echo 42")
            ),
        ),
    )


@solver
def bridged_agent(turns: int = 2) -> Solver:
    """A sandboxed agent that sends `turns` chat completions through `sandbox_agent_bridge()`."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        async with sandbox_agent_bridge() as bridge:
            script = (
                "import json, urllib.request\n"
                "messages = [{'role': 'user', 'content': 'bridged'}]\n"
                f"for _ in range({turns}):\n"
                "    request = urllib.request.Request(\n"
                f"        'http://127.0.0.1:{bridge.port}/v1/chat/completions',\n"
                "        data=json.dumps({'model': 'inspect', 'messages': messages}).encode(),\n"
                "        headers={'Content-Type': 'application/json'},\n"
                "    )\n"
                "    reply = json.loads(urllib.request.urlopen(request).read())\n"
                "    content = reply['choices'][0]['message']['content']\n"
                "    messages += [\n"
                "        {'role': 'assistant', 'content': content},\n"
                "        {'role': 'user', 'content': 'more'},\n"
                "    ]\n"
            )
            await sandbox().write_file("bridged_agent.py", script)
            result = await sandbox().exec(["python3", "bridged_agent.py"])
            if not result.success:
                raise RuntimeError(f"The bridged agent failed: {result.stderr}")
        return state

    return solve


def bridge_setup(store: MotoStore, log_dir: Path, _: Path) -> bool:
    return _eval_one(
        store,
        log_dir,
        Task(
            dataset=[Sample(id="s0", input="hi", target="Default")],
            solver=bridged_agent(),
            scorer=includes(),
            sandbox="docker",
        ),
    )


def bridge_retry_setup(store: MotoStore, log_dir: Path, _: Path) -> bool:
    """The bridge with retry_on_error: a failed write is not retried."""
    return _eval_one(
        store,
        log_dir,
        Task(
            dataset=[Sample(id="s0", input="hi", target="Default")],
            solver=bridged_agent(),
            scorer=includes(),
            sandbox="docker",
        ),
        retry_on_error=1,
    )


def retry_on_error_setup(store: MotoStore, log_dir: Path, _: Path) -> bool:
    return _eval_one(
        store,
        log_dir,
        Task(
            dataset=[Sample(id="s0", input="hi", target="Default")],
            solver=fail_attempts({"s0": 1}),
            scorer=includes(),
        ),
        retry_on_error=1,
    )


def eval_retry_setup(store: MotoStore, log_dir: Path, failures: Path) -> bool:
    log = retried_task_run(store, log_dir, failures, s0_failures=1)
    retry = eval_retry(
        log, log_dir=str(log_dir), display="none", tamper_evident_store=store.url
    )[0]
    return retry.status == "success"


def task_retry_attempts_setup(store: MotoStore, log_dir: Path, failures: Path) -> bool:
    failures.write_text(json.dumps({"s0": 1}))
    return _eval_one(
        store,
        log_dir,
        retried_task(str(failures)),
        max_samples=2,
        task_retry_attempts=1,
    )


def eval_set_retry_setup(store: MotoStore, log_dir: Path, failures: Path) -> bool:
    failures.write_text(json.dumps({"s0": 1}))
    success, _ = eval_set(
        retried_task(str(failures)),
        log_dir=str(log_dir),
        model="mockllm/model",
        display="none",
        max_samples=2,
        retry_attempts=1,
        tamper_evident_store=store.url,
    )
    return success


def checkpoint_retry_on_error_setup(
    store: MotoStore, log_dir: Path, failures: Path
) -> bool:
    failures.write_text(json.dumps({"s0": 1}))
    # one sample at a time (s1 first): a refused checkpoint record stops the
    # eval before s0's failure waits for s1, so it must not cancel s1
    return _eval_one(
        store,
        log_dir,
        retried_task(str(failures), checkpoints=2),
        max_samples=1,
        retry_on_error=1,
    )


def checkpoint_eval_retry_setup(
    store: MotoStore, log_dir: Path, failures: Path
) -> bool:
    log = retried_task_run(store, log_dir, failures, s0_failures=1, checkpoints=2)
    retry = eval_retry(
        log, log_dir=str(log_dir), display="none", tamper_evident_store=store.url
    )[0]
    return retry.status == "success"


def checkpoint_task_retry_attempts_setup(
    store: MotoStore, log_dir: Path, failures: Path
) -> bool:
    failures.write_text(json.dumps({"s0": 1}))
    return _eval_one(
        store,
        log_dir,
        retried_task(str(failures), checkpoints=2),
        max_samples=2,
        task_retry_attempts=1,
    )


def checkpoint_eval_set_retry_setup(
    store: MotoStore, log_dir: Path, failures: Path
) -> bool:
    failures.write_text(json.dumps({"s0": 1}))
    success, _ = eval_set(
        retried_task(str(failures), checkpoints=2),
        log_dir=str(log_dir),
        model="mockllm/model",
        display="none",
        max_samples=2,
        retry_attempts=1,
        tamper_evident_store=store.url,
    )
    return success


def rescore_setup(action: str) -> Setup:
    def run(store: MotoStore, log_dir: Path, failures: Path) -> bool:
        assert plain_setup(store, log_dir, failures)
        (info,) = list_eval_logs(str(log_dir))
        log = read_eval_log(info)
        result = CliRunner().invoke(
            score_cli_command,
            [
                *[log.location, "--scorer", "match", "--overwrite"],
                *["--action", action, "--tamper-evident-store", store.url],
            ],
            env={RESCORE_NONCE_ENV: eval_nonce(store, log.eval.eval_id)},
        )
        return result.exit_code == 0

    return run


def eval_set_setup(store: MotoStore, log_dir: Path, failures: Path) -> bool:
    """eval_set() with no retries; the eval_set_retry row runs its retry."""
    success, _ = eval_set(
        Task(
            dataset=[Sample(id="s0", input="hi", target="Default")], scorer=includes()
        ),
        log_dir=str(log_dir),
        model="mockllm/model",
        display="none",
        retry_attempts=0,
        tamper_evident_store=store.url,
    )
    return success


def score_api_setup(action: ScoreAction) -> Setup:
    """The Python score() of the log, written back with write_eval_log()."""

    def run(store: MotoStore, log_dir: Path, failures: Path) -> bool:
        assert plain_setup(store, log_dir, failures)
        (info,) = list_eval_logs(str(log_dir))
        log = read_eval_log(info)
        nonce = eval_nonce(store, log.eval.eval_id)
        with patch.dict(os.environ, {RESCORE_NONCE_ENV: nonce}):
            try:
                scored = score(
                    log,
                    match(),
                    action=action,
                    display="none",
                    tamper_evident_store=store.url,
                )
            except TamperEvidentStoreError:
                return False
        write_eval_log(scored, log.location)
        return True

    return run


SCORE_ACTIONS: list[ScoreAction] = ["append", "overwrite"]
MODEL = sample_write("1")
TOOL = sample_write("2")
SECOND_MODEL = sample_write("2")
SAMPLE_CLOSING = sample_write(CLOSING)

SETUPS: list[tuple[str, Setup, list[Failure]]] = [
    ("plain", plain_setup, [MODEL, SAMPLE_CLOSING, eval_closing_write()]),
    ("eval_set", eval_set_setup, [MODEL, SAMPLE_CLOSING, eval_closing_write()]),
    (
        "host_tool",
        host_tool_setup,
        [MODEL, TOOL, SAMPLE_CLOSING, eval_closing_write()],
    ),
    (
        "sandbox_tool",
        sandbox_tool_setup,
        [MODEL, TOOL, SAMPLE_CLOSING, eval_closing_write()],
    ),
    (
        "bridge",
        bridge_setup,
        [MODEL, SECOND_MODEL, SAMPLE_CLOSING, eval_closing_write()],
    ),
    ("bridge_retry", bridge_retry_setup, [MODEL, SECOND_MODEL, SAMPLE_CLOSING]),
    (
        "retry_on_error",
        retry_on_error_setup,
        [
            sample_write("1", attempt="2"),
            sample_write(CLOSING, attempt="2"),
            eval_closing_write(),
        ],
    ),
    *(
        (
            name,
            setup,
            [
                sample_write("1", eval=1),
                sample_write(CLOSING, eval=1),
                eval_closing_write(1),
            ],
        )
        for name, setup in [
            ("task_retry_attempts", task_retry_attempts_setup),
            ("eval_retry", eval_retry_setup),
            ("eval_set_retry", eval_set_retry_setup),
        ]
    ),
    (
        "checkpoint_retry_on_error",
        checkpoint_retry_on_error_setup,
        [
            sample_write(f"{CHECKPOINT}-1"),
            sample_write(f"{CHECKPOINT}-2"),
            sample_write(RESUME, attempt="2"),
        ],
    ),
    *(
        (name, setup, [sample_write(RESUME, eval=1)])
        for name, setup in [
            ("checkpoint_task_retry_attempts", checkpoint_task_retry_attempts_setup),
            ("checkpoint_eval_retry", checkpoint_eval_retry_setup),
            ("checkpoint_eval_set_retry", checkpoint_eval_set_retry_setup),
        ]
    ),
    *(
        (
            f"rescore_{action}",
            rescore_setup(action),
            [rescore_write("start"), rescore_write("sample"), rescore_write("closing")],
        )
        for action in ["append", "overwrite"]
    ),
    # the CLI's rescore rows and these share score_async, which writes the
    # store; score() is sync and its caller writes the .eval file
    *(
        (
            f"score_api_{action}",
            score_api_setup(action),
            [rescore_write("start"), rescore_write("sample"), rescore_write("closing")],
        )
        for action in SCORE_ACTIONS
    ),
]

_SLOW_SETUPS = {"bridge", "bridge_retry"}


def _marks(name: str) -> list[Any]:
    """Docker for the bridge rows; the checkpoint rows run restic (downloaded on first use)."""
    if name in _SLOW_SETUPS:
        return [
            pytest.mark.slow,
            pytest.mark.skipif(
                not is_docker_installed(), reason="Needs Docker installed."
            ),
        ]
    return [pytest.mark.slow] if name.startswith("checkpoint_") else []


class RetryCounts(NamedTuple):
    """What an honest retry row must show beyond no findings."""

    compared: str
    """The checker's count line, e.g. ``2 eval(s), 4 sample(s) compared``."""
    eval_files: int
    prior_without_file: bool = False


RETRY_COUNTS = {
    "task_retry_attempts": RetryCounts("2 eval(s), 4 sample(s) compared", 2),
    "eval_retry": RetryCounts("2 eval(s), 4 sample(s) compared", 2),
    # retry_cleanup (the default) deletes the failed eval's .eval file
    "eval_set_retry": RetryCounts("2 eval(s), 2 sample(s) compared", 1, True),
}
RETRY_COUNTS |= {f"checkpoint_{name}": counts for name, counts in RETRY_COUNTS.items()}


HONEST = [
    pytest.param(setup, RETRY_COUNTS.get(name), id=name, marks=_marks(name))
    for name, setup, _ in SETUPS
]
FAILED = [
    pytest.param(setup, failure, id=f"{name}-{index}", marks=_marks(name))
    for name, setup, failures in SETUPS
    for index, failure in enumerate(failures, start=1)
]


@pytest.fixture
def refuse_puts(monkeypatch: pytest.MonkeyPatch) -> Callable[[Refuse], list[str]]:
    """Refuse the puts ``refuse`` names, as a store outage would; returns the eval ids in start order."""

    def install(refuse: Refuse) -> list[str]:
        evals: list[str] = []
        write = S3Store.write

        def refusing_write(self: S3Store, key: str, body: bytes) -> None:
            parts = key.split("/")
            if parts[1:] == [START]:
                evals.append(parts[0])
            if refuse(evals.index(parts[0]) if parts[0] in evals else -1, parts):
                raise TamperEvidentStoreError(f"refused {key}")
            write(self, key, body)

        monkeypatch.setattr(S3Store, "write", refusing_write)
        return evals

    return install


def _eval_log(log_dir: Path, eval_id: str) -> EvalLog:
    (log,) = [
        log
        for info in list_eval_logs(str(log_dir))
        if (log := read_eval_log(info)).eval.eval_id == eval_id
    ]
    return log


@pytest.mark.parametrize("setup,retry_counts", HONEST)
def test_supported_setup_has_no_findings(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    failures: Path,
    setup: Setup,
    retry_counts: RetryCounts | None,
) -> None:
    """An honest run of each supported setup: no evidence of tampering.

    In a retry row, the retry reuses s1 from the first eval, and its eval
    closing record lists both samples as in its .eval file.
    """
    log_dir = tmp_path / "logs"
    assert setup(evalhost_env, log_dir, failures)

    result = tamper_check_cli(evalhost_env, log_dir)
    assert result.exit_code == 0, result.output
    assert result.findings() == [], result.output
    assert result.output.endswith(f"\nNo evidence of tampering.\n{CHECKED}\n"), (
        result.output
    )
    if retry_counts is not None:
        assert f"{retry_counts.compared}, 0 finding(s)." in result.output
        assert ("prior_without_file " in result.output) == (
            retry_counts.prior_without_file
        )
        logs = [read_eval_log(info) for info in list_eval_logs(str(log_dir))]
        assert len(logs) == retry_counts.eval_files
        (retry,) = [log for log in logs if log.status == "success"]
        assert logged_samples(evalhost_env, retry.eval.eval_id) == ["s0.1", "s1.1"]


@pytest.mark.parametrize("setup,failure", FAILED)
def test_supported_setup_failed_write_stops_or_is_inconclusive(
    evalhost_env: MotoStore,
    tmp_path: Path,
    failures: Path,
    refuse_puts: Callable[[Refuse], list[str]],
    caplog: pytest.LogCaptureFixture,
    setup: Setup,
    failure: Failure,
) -> None:
    """A failed write at each boundary of each supported setup: never a finding.

    A sample's write stops the eval, and the sample, left out of the .eval
    file, is inconclusive. The eval closing write warns, and the eval is
    inconclusive. A rescore's write stops the rescore.
    """
    log_dir = tmp_path / "logs"
    evals = refuse_puts(failure.refuse)
    completed = setup(evalhost_env, log_dir, failures)

    report = tamper_check(evalhost_env, log_dir)
    assert report.findings == [], report
    match failure.outcome:
        case "sample":
            eval_id = evals[failure.eval]
            assert not completed
            assert report.inconclusive_evals == [], report
            assert report.inconclusive_samples == [f"{eval_id}/s0.1"], report
            log = _eval_log(log_dir, eval_id)
            assert log.status == "error"
            assert log.error and "refused" in log.error.message, log.error
            # a retry's .eval file keeps the prior eval's errored s0
            assert all(s.id != "s0" or s.error for s in log.samples or [])
        case "eval":
            eval_id = evals[failure.eval]
            assert completed
            assert report.inconclusive_evals == [eval_id], report
            assert report.inconclusive_samples == [], report
            assert any(
                r.levelname == "WARNING"
                and f"refused {eval_id}/{CLOSING}" in r.getMessage()
                for r in caplog.records
            )
        case "rescore":
            assert not completed
            assert report.inconclusive_evals == [], report
            assert report.inconclusive_samples == [], report


@solver
def count_runs(
    runs: list[str], bridge: Literal["bridged_tools", "in_process"] | None = None
) -> Solver:
    """Record each sample that runs (with ``bridge``, once that bridge starts).

    ``bridged_tools``: a `sandbox_agent_bridge()` with bridged tools.
    ``in_process``: an `agent_bridge()`.
    """

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        match bridge:
            case "bridged_tools":
                spec = BridgedToolsSpec(name="host", tools=[add()])
                async with sandbox_agent_bridge(bridged_tools=[spec]):
                    runs.append(str(state.sample_id))
            case "in_process":
                async with agent_bridge():
                    runs.append(str(state.sample_id))
            case None:
                runs.append(str(state.sample_id))
        return state

    return solve


SENTINEL = object()
"""Stands for a sentinel in a row of `test_unsupported_setup_refused` (built with its fixture)."""


def _store_versions(store: MotoStore) -> list[str]:
    listing = store.client(store.admin).list_object_versions(
        Bucket=BUCKET, Prefix=store.prefix
    )
    return sorted(
        f"{v['Key']}@{v['VersionId']}"
        for v in [*listing.get("Versions", []), *listing.get("DeleteMarkers", [])]
    )


@pytest.mark.parametrize(
    "setting,eval_args,task_args,rescore",
    [
        ("log_format", {"log_format": "json"}, {}, None),
        ("log_samples", {"log_samples": False}, {}, None),
        ("log_realtime", {"log_realtime": False}, {}, None),
        ("sentinel", {"sentinel": SENTINEL}, {}, None),
        ("sentinel", {}, {"sentinel": SENTINEL}, None),
        ("sentinel_proxy", {"sentinel_proxy": "auto"}, {}, None),
        ("bridged_tools", {}, {}, None),
        ("in_process_bridge", {}, {}, None),
        ("rescore_file", {}, {}, "json_input"),
        ("rescore_file", {}, {}, "json_output"),
    ],
    ids=[
        "log_format",
        "log_samples",
        "log_realtime",
        "eval_sentinel",
        "task_sentinel",
        "sentinel_proxy",
        "bridged_tools",
        "in_process_bridge",
        "rescore_json_input",
        "rescore_json_output",
    ],
)
def test_unsupported_setup_refused(
    evalhost_env: MotoStore,
    tmp_path: Path,
    request: pytest.FixtureRequest,
    setting: str,
    eval_args: dict[str, Any],
    task_args: dict[str, Any],
    rescore: Literal["json_input", "json_output"] | None,
) -> None:
    """Each setup outside the supported list is refused with the one error, before it runs.

    Settings known at eval start or when a task is configured are refused
    before any sample runs or the store is written. A bridge is known only
    when it starts: the refusal stops the eval before the agent runs (see
    `test_bridge_refusal_stops_eval`). A rescore of a
    .json file, or to one, is refused before it writes the file or the store.
    """
    log_dir = tmp_path / "logs"
    message = f"The tamper-evident store does not support this setup: {setting} "
    if rescore is not None:
        json_input = rescore == "json_input"
        (log,) = eval(
            Task(dataset=[Sample(id="s0", input="x", target="x")]),
            model="mockllm/model",
            log_dir=str(log_dir),
            display="none",
            log_format="json" if json_input else "eval",
            tamper_evident_store=None if json_input else evalhost_env.url,
        )
        files = sorted(log_dir.iterdir())
        versions = _store_versions(evalhost_env)
        output = log_dir / ("rescored.eval" if json_input else "rescored.json")
        result = CliRunner().invoke(
            score_cli_command,
            [
                *[log.location, "--scorer", "match", "--output-file", str(output)],
                *["--tamper-evident-store", evalhost_env.url],
            ],
        )
        assert isinstance(result.exception, PrerequisiteError), result.output
        assert message in str(result.exception)
        assert sorted(log_dir.iterdir()) == files
        assert _store_versions(evalhost_env) == versions
        return

    if setting == "sentinel":
        request.getfixturevalue("fake_sentinel")
        from sentinel.test_sentinel_human import h_ask

        sentinel = [h_ask("tool_call", ["approve"], times=1)]
        eval_args, task_args = (
            {k: sentinel if v is SENTINEL else v for k, v in args.items()}
            for args in (eval_args, task_args)
        )

    bridge: Literal["bridged_tools", "in_process"] | None = (
        "bridged_tools"
        if setting == "bridged_tools"
        else "in_process"
        if setting == "in_process_bridge"
        else None
    )
    runs: list[str] = []
    run = partial(
        eval,
        Task(
            dataset=[Sample(id="s0", input="x", target="x")],
            solver=count_runs(runs, bridge),
            **task_args,
        ),
        model="mockllm/model",
        log_dir=str(log_dir),
        display="none",
        task_retry_attempts=2,
        tamper_evident_store=evalhost_env.url,
        **eval_args,
    )
    if bridge is not None:
        (log,) = run()
        assert log.status == "error"
        assert log.error and message in log.error.message, log.error
        assert runs == []
        report = tamper_check(evalhost_env, log_dir)
        assert report.findings == [], report
        # each task retry is refused the same way
        assert report.inconclusive_samples == [
            f"{eval_id}/s0.1" for eval_id in report.evals
        ], report
    else:
        with pytest.raises(PrerequisiteError, match=re.escape(message)):
            run()
        assert runs == []
        assert [*log_dir.glob("*.eval"), *log_dir.glob("*.json")] == []
        assert _store_versions(evalhost_env) == []


@pytest.mark.parametrize("rescored", [True, False], ids=["rescored", "not_rescored"])
def test_score_api_written_to_json(
    evalhost_env: MotoStore, tmp_path: Path, rescored: bool
) -> None:
    """write_eval_log() writes a store-run log to .json, rescored with the store or not.

    The checker does not read the .json copy, and the .eval file still has no
    findings.
    """
    log_dir = tmp_path / "logs"
    assert plain_setup(evalhost_env, log_dir, tmp_path)
    (info,) = list_eval_logs(str(log_dir))
    log = read_eval_log(info)
    nonce = eval_nonce(evalhost_env, log.eval.eval_id)
    with patch.dict(os.environ, {RESCORE_NONCE_ENV: nonce}):
        scored = score(
            log,
            match(),
            display="none",
            tamper_evident_store=evalhost_env.url if rescored else None,
        )
    output = tmp_path / "scored.json"
    write_eval_log(scored, str(output))
    assert read_eval_log(str(output)).samples
    report = tamper_check(evalhost_env, log_dir)
    assert report.findings == [], report


@scorer(metrics=[mean()])
def count_scored(scored: list[str]) -> Scorer:
    """Record each sample that is scored."""

    async def score(state: TaskState, target: Target) -> Score:
        scored.append(str(state.sample_id))
        return Score(value=1)

    return score


@pytest.mark.parametrize(
    "options",
    [
        {"retry_on_error": 2, "score_on_error": True},
        {"fail_on_error": 0.5},
        {"fail_on_error": False, "continue_on_fail": True},
    ],
    ids=["retry_and_score_on_error", "fail_on_error_tolerance", "continue_on_fail"],
)
@pytest.mark.parametrize("bridge", ["bridged_tools", "in_process"])
def test_bridge_refusal_stops_eval(
    evalhost_env: MotoStore,
    tmp_path: Path,
    bridge: Literal["bridged_tools", "in_process"],
    options: dict[str, Any],
) -> None:
    """A bridge refused inside the sample stops the eval, as a refusal at eval start does.

    No retry, no score, and one error, whatever retry_on_error,
    score_on_error, fail_on_error and continue_on_fail say.
    """
    starts: list[str] = []
    runs: list[str] = []
    scored: list[str] = []

    @solver
    def start_then_bridge() -> Solver:
        inner = count_runs(runs, bridge)

        async def solve(state: TaskState, generate: Generate) -> TaskState:
            starts.append(str(state.sample_id))
            return await inner(state, generate)

        return solve

    log = eval(
        Task(
            dataset=[Sample(id=f"s{i}", input="x", target="x") for i in range(4)],
            solver=start_then_bridge(),
            scorer=count_scored(scored),
        ),
        model="mockllm/model",
        log_dir=str(tmp_path),
        display="none",
        max_samples=1,
        tamper_evident_store=evalhost_env.url,
        **options,
    )[0]
    setting = "bridged_tools" if bridge == "bridged_tools" else "in_process_bridge"
    assert log.status == "error"
    assert log.error and (
        f"The tamper-evident store does not support this setup: {setting} "
        in log.error.message
    ), log.error
    # no attempt is retried, and the eval stops before every sample starts
    # (the next sample can start before the refused one closes)
    assert 0 < len(set(starts)) == len(starts) < 4, starts
    assert runs == []
    assert scored == []
    assert not log.samples


def test_in_process_bridge_runs_without_store(tmp_path: Path) -> None:
    """`agent_bridge()`, refused with the store, runs as before without it."""
    runs: list[str] = []
    (log,) = eval(
        Task(
            dataset=[Sample(id="s0", input="x", target="x")],
            solver=count_runs(runs, "in_process"),
        ),
        model="mockllm/model",
        log_dir=str(tmp_path),
        display="none",
    )
    assert log.status == "success", log.error
    assert runs == ["s0"]


def test_agent_eval_has_no_findings(
    evalhost_env: MotoStore, tmp_path: Path, tamper_check_cli: TamperCheckCli
) -> None:
    """An agent with tool calls and sub-agents; the paths ran."""
    log = run(agent_task(samples=1), tmp_path, tamper_evident_store=evalhost_env.url)
    assert log.status == "success", log.error
    assert log.samples
    tools = {e.function for e in log.samples[0].events if isinstance(e, ToolEvent)}
    assert tools == {"add", "researcher", "lookup", "note", "submit"}

    result = tamper_check_cli(evalhost_env, tmp_path)
    assert result.exit_code == 0, result.output
    assert "1 eval(s), 1 sample(s) compared, 0 finding(s)." in result.output

    # the run exercised a pending event stored before it completed: the
    # sub-agent tool calls span the sub-agents' own boundaries
    records = _sample_records(evalhost_env, log.eval.eval_id)
    spans = _events_completed_in_later_record(records)
    assert any(kind == "tool" for kind, _, _ in spans), spans


def test_texts_with_one_mm3_key_are_each_stored(
    evalhost_env: MotoStore, tmp_path: Path
) -> None:
    """Different texts are stored apart, also when their mm3 hashes are equal.

    The model sends a decoy, then a different text with the decoy's mm3 hash,
    then the decoy again, each as reasoning and as a tool argument. While
    attachments were keyed by mm3 hash, the store and the .eval file showed
    the decoy in place of the second text, and the check found nothing.
    """
    executed: list[str] = []

    @tool
    def run_action() -> Tool:
        async def execute(cmd: str) -> str:
            """Run an action.

            Args:
                cmd: The action.
            """
            executed.append(cmd)
            return "ok"

        return execute

    def turn(n: int, text: str) -> ModelOutput:
        message = ChatMessageAssistant(
            content=[
                ContentReasoning(reasoning=text),
                ContentText(text="Calling the tool."),
            ],
            tool_calls=[
                ToolCall(id=f"call_{n}", function="run_action", arguments={"cmd": text})
            ],
        )
        return ModelOutput(
            model="mockllm/model",
            choices=[ChatCompletionChoice(message=message, stop_reason="tool_calls")],
        )

    texts = [DECOY, PAYLOAD, DECOY]
    assert mm3_hash(DECOY) == mm3_hash(PAYLOAD)
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            *(turn(n, text) for n, text in enumerate(texts)),
            ModelOutput.from_content("mockllm/model", "done"),
        ],
    )
    log = eval(
        Task(
            dataset=[Sample(id="s0", input="Run three actions.", target="done")],
            solver=[use_tools(run_action()), generate()],
            scorer=includes(),
        ),
        model=model,
        log_dir=str(tmp_path),
        display="none",
        tamper_evident_store=evalhost_env.url,
    )[0]
    assert log.status == "success", log.error
    assert executed == texts

    report = tamper_check(evalhost_env, tmp_path)
    assert report.samples_compared == 1
    assert report.findings == []

    stored = {
        row.content
        for record in _sample_records(evalhost_env, log.eval.eval_id)
        for row in record.rows.attachments
    }
    assert {DECOY, PAYLOAD} <= stored

    (sample,) = read_eval_log(log.location, resolve_attachments="full").samples or []
    tool_events = [e for e in sample.events if isinstance(e, ToolEvent)]
    assert [e.arguments["cmd"] for e in tool_events] == texts
    outputs = [e.output.message for e in sample.events if isinstance(e, ModelEvent)]
    assert [m.tool_calls[0].arguments["cmd"] for m in outputs[:3] if m.tool_calls] == (
        texts
    )
    assert [
        content.reasoning
        for m in outputs[:3]
        if isinstance(m.content, list)
        for content in m.content
        if isinstance(content, ContentReasoning)
    ] == texts


def test_evicted_sample_streamed_from_buffer_has_no_findings(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sample whose events were evicted is written from the buffer DB, after its closing record."""
    import inspect_ai._eval.task.run as run_module

    monkeypatch.setattr(run_module, "DEFAULT_RESIDENT_TAIL", 3)
    monkeypatch.setenv("INSPECT_TRANSCRIPT_BOUNDED", "true")
    streamed: list[str] = []
    complete_sample_streaming = TaskLogger.complete_sample_streaming

    async def spy(
        self: TaskLogger, sample: EvalSample, *args: Any, **kwargs: Any
    ) -> None:
        streamed.append(str(sample.id))
        await complete_sample_streaming(self, sample, *args, **kwargs)

    monkeypatch.setattr(TaskLogger, "complete_sample_streaming", spy)

    log = run(agent_task(samples=1), tmp_path, tamper_evident_store=evalhost_env.url)
    assert log.status == "success", log.error
    assert streamed == ["s0"]
    log = read_eval_log(log.location)
    assert log.samples
    events = log.samples[0].events
    assert len(events) > 3
    assert {"model", "tool"} <= {e.event for e in events}

    result = tamper_check_cli(evalhost_env, tmp_path)
    assert result.exit_code == 0, result.output
    assert result.findings() == []
    assert "1 eval(s), 1 sample(s) compared, 0 finding(s)." in result.output


def test_samples_at_once_have_no_findings(
    evalhost_env: MotoStore, tmp_path: Path, tamper_check_cli: TamperCheckCli
) -> None:
    """3 samples x 2 epochs, all at once."""
    log = run(
        agent_task(epochs=2, samples=3),
        tmp_path,
        max_samples=6,
        tamper_evident_store=evalhost_env.url,
    )
    assert log.status == "success", log.error

    result = tamper_check_cli(evalhost_env, tmp_path)
    assert result.exit_code == 0, result.output
    assert "1 eval(s), 6 sample(s) compared, 0 finding(s)." in result.output


def test_streaming_eval_has_no_findings(
    evalhost_env: MotoStore, tmp_path: Path
) -> None:
    """Streamed partial output (pending event versions) has no findings."""

    @modelapi(name="mockstream")
    def mockstream() -> type[ModelAPI]:
        return StreamingMockLLM

    @solver
    def streaming_generate() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            chunks: list[str] = []

            async def on_stream(event: Any) -> None:
                chunks.append(str(event))

            state.output = await get_model().generate(
                state.messages, on_stream=on_stream
            )
            state.messages.append(state.output.message)
            assert chunks
            return state

        return solve

    try:
        log = eval(
            Task(
                dataset=[Sample(input="hi", target="streamed")],
                solver=streaming_generate(),
                scorer=includes(),
            ),
            model="mockstream/model",
            log_dir=str(tmp_path),
            display="none",
            tamper_evident_store=evalhost_env.url,
        )[0]
    finally:
        del _registry["modelapi:mockstream"]
    assert log.status == "success", log.error

    report = tamper_check(evalhost_env, tmp_path)
    assert report.findings == []
    assert report.samples_compared == 1

    # partial output reached the buffer as pending versions of the model event
    records = _sample_records(evalhost_env, log.eval.eval_id)
    model_rows = [
        json.loads(row.data)
        for r in records
        for row in r.rows.events
        if json.loads(row.data)["event"] == "model"
    ]
    assert any(e.get("pending") and e["output"]["choices"] for e in model_rows)


@scorer(metrics=[mean()])
def nan_score() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value=float("nan"))

    return score


@scorer(metrics=[mean()])
def one_score() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value=1)

    return score


def numeric_score_run(store: MotoStore, log_dir: Path) -> EvalLog:
    log = eval(
        Task(dataset=[Sample(input="hi")], scorer=[nan_score(), one_score()]),
        model="mockllm/model",
        log_dir=str(log_dir),
        display="none",
        tamper_evident_store=store.url,
    )[0]
    assert log.status == "success", log.error
    return log


def test_nan_score_has_no_findings(
    evalhost_env: MotoStore, tmp_path: Path, tamper_check_cli: TamperCheckCli
) -> None:
    """A NaN score and metric match the store (NaN equals NaN in JSON text)."""
    log = numeric_score_run(evalhost_env, tmp_path)
    assert log.results
    assert any(m.value != m.value for m in log.results.scores[0].metrics.values())

    result = tamper_check_cli(evalhost_env, tmp_path)
    assert result.exit_code == 0, result.output
    assert result.findings() == []


@solver
def fail_attempts(failures: dict[str, int]) -> Solver:
    """Generate, then raise while ``failures`` has attempts left for the sample id."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        state = await generate(state)
        key = str(state.sample_id)
        if failures.get(key, 0) > 0:
            failures[key] -= 1
            raise RuntimeError("attempt fails")
        return state

    return solve


@solver
def fail_attempts_in_file(path: str, checkpoints: int = 0) -> Solver:
    """As `fail_attempts`, with the counts in a JSON file.

    A count is by sample id, or by `<sample-id>.<epoch>` for one epoch.
    eval_retry imports the task file again, so module state does not carry
    over to the retry; the file and its path (a task arg) do.

    An attempt fails only once s1 is logged in its epoch and each earlier one
    (the `failures` fixture's hook lists them in the file), so its error
    cannot cancel s1, whichever sample starts first.

    With ``checkpoints``, each sample commits that many checkpoints (a
    resume commits the rest) and fails inside the checkpointer, so a failed
    attempt fires no final checkpoint.
    """

    def read() -> dict[str, Any]:
        return json.loads(Path(path).read_text())

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        state = await generate(state)
        if not checkpoints:
            await fail_if_counted(state)
            return state
        async with checkpointer() as cp:
            turn = cp.track("turn", lambda: turn, 0)
            while turn < checkpoints:
                turn += 1
                await cp.checkpoint()
            await fail_if_counted(state)
        return state

    async def fail_if_counted(state: TaskState) -> None:
        failures = read()
        key = next(
            (
                k
                for k in [f"{state.sample_id}.{state.epoch}", str(state.sample_id)]
                if k in failures
            ),
            "",
        )
        if failures.get(key, 0) > 0:
            s1 = {f"s1.{epoch}" for epoch in range(1, state.epoch + 1)}
            with anyio.fail_after(30):
                while not s1 <= set(read().get("logged", [])):
                    await anyio.sleep(0.01)
            failures = read()
            failures[key] -= 1
            Path(path).write_text(json.dumps(failures))
            raise RuntimeError("attempt fails")

    return solve


@task
def retried_task(failures: str, checkpoints: int = 0) -> Task:
    return Task(
        dataset=[
            Sample(id="s1", input="hi", target="Default"),
            Sample(id="s0", input="hi", target="Default"),
        ],
        solver=fail_attempts_in_file(failures, checkpoints),
        scorer=includes(),
        checkpoint=True if checkpoints else None,
    )


@pytest.fixture
def failures(tmp_path: Path) -> Iterator[Path]:
    """`retried_task`'s failures file, with a hook that lists each logged sample in it."""
    path = tmp_path / "failures.json"

    class ListLogged(Hooks):
        async def on_sample_end(self, data: SampleEnd) -> None:
            failures = json.loads(path.read_text())
            failures["logged"] = [
                *failures.get("logged", []),
                f"{data.sample.id}.{data.sample.epoch}",
            ]
            path.write_text(json.dumps(failures))

    hooks("list_logged", "Lists each logged sample in the failures file.")(ListLogged)
    yield path
    del _registry["hooks:list_logged"]


def retried_task_run(
    store: StoreUnderTest | None,
    log_dir: Path,
    failures: Path,
    s0_failures: int,
    checkpoints: int = 0,
) -> EvalLog:
    """First eval of `retried_task`: s1 succeeds, then s0 fails and stops the eval."""
    failures.write_text(json.dumps({"s0": s0_failures}))
    log = eval(
        retried_task(str(failures), checkpoints),
        model="mockllm/model",
        log_dir=str(log_dir),
        display="none",
        max_samples=2,
        tamper_evident_store=None if store is None else store.url,
    )[0]
    assert log.status == "error"
    return log


def test_eval_retry_has_no_findings(
    any_store_env: StoreUnderTest,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    failures: Path,
) -> None:
    """eval_retry twice: s0 fails twice, s1 is reused from the first eval each time.

    s1 has no records under either retry. Each retry's start record names
    the eval it reused samples from; the second retry's names the first
    retry, whose own names the first eval, where the records are.
    """
    log = retried_task_run(any_store_env, tmp_path, failures, s0_failures=2)
    assert logged_samples(any_store_env, log.eval.eval_id) == ["s0.1", "s1.1"]
    for status in ["error", "success"]:
        log = eval_retry(
            log,
            log_dir=str(tmp_path),
            display="none",
            tamper_evident_store=any_store_env.url,
        )[0]
        assert log.status == status, log.error
        assert logged_samples(any_store_env, log.eval.eval_id) == ["s0.1", "s1.1"]

    result = tamper_check_cli(any_store_env, tmp_path)
    assert result.exit_code == 0, result.output
    assert result.findings() == []
    assert "3 eval(s), 6 sample(s) compared, 0 finding(s)." in result.output


def test_retry_stops_reused_sample_not_logged(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    failures: Path,
) -> None:
    """A retry stops before it logs s1, which it reused: inconclusive as `<retry>/s1.1`, with the retry.

    The retry's eval closing record is removed and its .eval file is left
    "started", with s1's summary and without s1's member.
    """
    log = retried_task_run(evalhost_env, tmp_path, failures, s0_failures=1)
    retry = eval_retry(
        log,
        log_dir=str(tmp_path),
        display="none",
        tamper_evident_store=evalhost_env.url,
    )[0]
    assert retry.status == "success", retry.error
    retry_id = retry.eval.eval_id
    evalhost_env.remove_version(f"{retry_id}/{CLOSING}")
    path = Path(retry.location)
    with zipfile.ZipFile(path) as zf:
        entries = {
            info.filename: zf.read(info)
            for info in zf.infolist()
            if info.filename not in ("header.json", "samples/s1_epoch_1.json")
        }
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)

    result = tamper_check_cli(evalhost_env, tmp_path)
    assert result.exit_code == 0, result.output
    assert result.findings() == [], result.output
    assert result.not_logged() == [f"{retry_id}/s1.1"], result.output
    assert result.stopped() == [retry_id], result.output
    assert result.listed("inconclusive") == [f"{retry_id}/s1.1"], result.output
    assert (
        "No evidence of tampering, but 1 eval and 1 sample inconclusive."
        in result.output
    )


def test_eval_set_retry_settles_stopped_sample(
    any_store_env: StoreUnderTest,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """s1 writes a record and the host dies: eval_set's retry closes s1, and the crashed eval stays inconclusive.

    s1 stays settled when the retry has an unreadable record of another
    sample: the retry's events are not compared, but its readable closing
    record of s1, with its nonce, still settles s1.
    """
    task_file = tmp_path / "crash_task.py"
    task_file.write_text(
        CRASH_TASK.replace(
            """        if state.sample_id == "s1":
            if (HERE / "crash").exists():
                os._exit(17)""",
            """        if state.sample_id == "s1":
            if (HERE / "crash").exists():
                await generate(state)
                os._exit(17)""",
        )
    )
    (tmp_path / "crash").touch()
    log_dir = tmp_path / "logs"
    exited = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from inspect_ai import eval_set; "
            "eval_set(sys.argv[1], model='mockllm/model', log_dir=sys.argv[2], "
            "display='none', max_samples=1, tamper_evident_store=sys.argv[3])",
            str(task_file),
            str(log_dir),
            any_store_env.url,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert exited.returncode == 17, exited.stderr
    (crashed_id,) = tamper_check(any_store_env, log_dir).evals
    report = tamper_check(any_store_env, log_dir)
    assert report.inconclusive_evals == [crashed_id]
    assert report.inconclusive_samples == [f"{crashed_id}/s1.1"]

    (tmp_path / "crash").unlink()
    succeeded, _ = eval_set(
        str(task_file),
        model="mockllm/model",
        log_dir=str(log_dir),
        display="none",
        max_samples=1,
        tamper_evident_store=any_store_env.url,
    )
    assert succeeded
    result = tamper_check_cli(any_store_env, log_dir)
    assert result.exit_code == 0, result.output
    assert result.findings() == [], result.output
    assert [crashed_id, f"{crashed_id}/s1.1/1"] == result.stopped(), result.output
    assert result.listed("inconclusive") == [], result.output
    assert "\nNo evidence of tampering, but 1 eval inconclusive.\n" in result.output

    (retry_id,) = set(any_store_env.tamper_check(log_dir).evals) - {crashed_id}
    record = json.loads(
        SampleRecord(
            eval_id=retry_id,
            nonce=FORGED_NONCE,
            sample=SampleAttemptRef(sample_id="s0", epoch=1, attempt=1),
            seq=1,
            rows=BufferRows(),
        ).model_dump_json()
    )
    record["version"] = STORE_VERSION + 1
    key = f"{retry_id}/s0.1/1/1"
    for name, value in any_store_env.host_env().items():
        monkeypatch.setenv(name, value)
    store_from_url(any_store_env.url).write(key, json.dumps(record).encode())
    result = tamper_check_cli(any_store_env, log_dir)
    assert_fails_with(result, "unreadable_record")
    assert result.listed("unreadable_record") == [key], result.output
    assert result.listed("inconclusive") == [], result.output


@solver
def fail_while_s0_closes(path: str) -> Solver:
    """While the file holds true, s1 raises once s0 starts the put the test gates.

    s2 waits until the eval's failure cancels it; s1 raises only once s2 waits.
    """

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        state = await generate(state)
        if json.loads(Path(path).read_text()):
            if state.sample_id == "s1":
                assert await anyio.to_thread.run_sync(
                    cancel_gates["s0_closing"].wait, 30
                )
                assert await anyio.to_thread.run_sync(
                    cancel_gates["s2_waiting"].wait, 30
                )
                raise RuntimeError("attempt fails")
            if state.sample_id == "s2":
                try:
                    cancel_gates["s2_waiting"].set()
                    await anyio.sleep_forever()
                finally:
                    cancel_gates["cancelled"].set()
        return state

    return solve


@task
def cancel_in_close_task(fail: str) -> Task:
    return Task(
        dataset=[Sample(id=f"s{i}", input="hi", target="Default") for i in range(3)],
        solver=fail_while_s0_closes(fail),
        scorer=includes(),
    )


def test_eval_retry_after_cancel_in_close_has_no_findings(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """s1 fails while s0, scored, writes its closing record.

    That put finishes only after the eval's failure has cancelled s2, so the
    cancellation reaches s0 after it, as when S3 is slow: s0 is not logged,
    and the eval closing record does not list it, so it is `not_logged`, not
    `missing_sample`. Then eval_retry runs s0 again.
    """
    monkeypatch.setitem(cancel_gates, "s0_closing", threading.Event())
    monkeypatch.setitem(cancel_gates, "s2_waiting", threading.Event())
    monkeypatch.setitem(cancel_gates, "cancelled", threading.Event())
    write = S3Store.write

    def gated_write(self: S3Store, key: str, body: bytes) -> None:
        if key.endswith(f"/s0.1/1/{CLOSING}"):
            cancel_gates["s0_closing"].set()
            assert cancel_gates["cancelled"].wait(timeout=30)
        write(self, key, body)

    monkeypatch.setattr(S3Store, "write", gated_write)
    fail = tmp_path / "fail.json"
    fail.write_text("true")
    log = eval(
        cancel_in_close_task(str(fail)),
        model="mockllm/model",
        log_dir=str(tmp_path),
        display="none",
        max_samples=3,
        tamper_evident_store=evalhost_env.url,
    )[0]
    assert log.status == "error"
    assert all(s.id != "s0" for s in log.samples or [])
    first_id = log.eval.eval_id

    fail.write_text("false")
    log = eval_retry(
        log,
        log_dir=str(tmp_path),
        display="none",
        tamper_evident_store=evalhost_env.url,
    )[0]
    assert log.status == "success", log.error

    result = tamper_check_cli(evalhost_env, tmp_path)
    assert result.exit_code == 0, result.output
    assert result.findings() == []
    assert result.not_logged() == [f"{first_id}/s0.1/1"], result.output
    assert result.listed("inconclusive") == [], result.output
    assert "2 eval(s), 5 sample(s) compared, 0 finding(s)." in result.output


@solver
def fail_while_s0_hook_waits(path: str) -> Solver:
    """While the file holds true, s1 raises once s0's sample end hook starts."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        state = await generate(state)
        if json.loads(Path(path).read_text()) and state.sample_id == "s1":
            assert await anyio.to_thread.run_sync(cancel_gates["s0_hook"].wait, 30)
            raise RuntimeError("attempt fails")
        return state

    return solve


class StuckSampleEndHook(Hooks):
    """s0's sample end hook waits on an event that is never set, for up to 30 s."""

    async def on_sample_end(self, data: SampleEnd) -> None:
        if data.sample.id == "s0":
            cancel_gates["s0_hook"].set()
            with anyio.move_on_after(30):
                await anyio.Event().wait()
            cancel_gates["hook_timed_out"].set()


@task
def stuck_hook_task(fail: str) -> Task:
    return Task(
        dataset=[Sample(id=f"s{i}", input="hi", target="Default") for i in range(2)],
        solver=fail_while_s0_hook_waits(fail),
        scorer=includes(),
    )


def test_eval_retry_after_cancel_in_sample_end_hook_has_no_findings(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """s1 fails while s0, scored and logged, waits in its sample end hook.

    The eval's failure cancels the hook, as without the store. Then eval_retry.
    """
    monkeypatch.setitem(cancel_gates, "s0_hook", threading.Event())
    monkeypatch.setitem(cancel_gates, "hook_timed_out", threading.Event())
    fail = tmp_path / "fail.json"
    fail.write_text("true")
    hooks("stuck_sample_end", "Waits in s0's sample end hook.")(StuckSampleEndHook)
    try:
        log = eval(
            stuck_hook_task(str(fail)),
            model="mockllm/model",
            log_dir=str(tmp_path),
            display="none",
            max_samples=2,
            tamper_evident_store=evalhost_env.url,
        )[0]
    finally:
        del _registry["hooks:stuck_sample_end"]
    assert log.status == "error"
    assert not cancel_gates["hook_timed_out"].is_set()

    fail.write_text("false")
    log = eval_retry(
        log,
        log_dir=str(tmp_path),
        display="none",
        tamper_evident_store=evalhost_env.url,
    )[0]
    assert log.status == "success", log.error

    result = tamper_check_cli(evalhost_env, tmp_path)
    assert result.exit_code == 0, result.output
    assert result.findings() == []
    assert "2 eval(s), 4 sample(s) compared, 0 finding(s)." in result.output


class StuckScoreEventHook(Hooks):
    """The sample event hook waits at the first score event (s0's), for up to 4 s.

    Less than the 5 s the sample end waits for the hook before it goes on.
    """

    async def on_sample_event(self, data: SampleEvent) -> None:
        if isinstance(data.event, ScoreEvent) and not cancel_gates["s0_hook"].is_set():
            cancel_gates["s0_hook"].set()
            with anyio.move_on_after(4):
                await anyio.Event().wait()
            cancel_gates["hook_timed_out"].set()


def test_eval_retry_after_cancel_in_sample_event_hook_has_no_findings(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """s1 fails while s0, scored, waits for its sample event hook.

    The eval's failure cancels the hook, as without the store. s0 stops
    before its closing record. Then eval_retry.
    """
    monkeypatch.setitem(cancel_gates, "s0_hook", threading.Event())
    monkeypatch.setitem(cancel_gates, "hook_timed_out", threading.Event())
    fail = tmp_path / "fail.json"
    fail.write_text("true")
    hooks("stuck_score_event", "Waits at s0's score event.")(StuckScoreEventHook)
    try:
        log = eval(
            stuck_hook_task(str(fail)),
            model="mockllm/model",
            log_dir=str(tmp_path),
            display="none",
            max_samples=2,
            tamper_evident_store=evalhost_env.url,
        )[0]
    finally:
        del _registry["hooks:stuck_score_event"]
    assert log.status == "error"
    assert not cancel_gates["hook_timed_out"].is_set()

    fail.write_text("false")
    log = eval_retry(
        log,
        log_dir=str(tmp_path),
        display="none",
        tamper_evident_store=evalhost_env.url,
    )[0]
    assert log.status == "success", log.error

    result = tamper_check_cli(evalhost_env, tmp_path)
    assert result.exit_code == 0, result.output
    assert result.findings() == []


class ModelCallSampleEndHook(Hooks):
    async def on_sample_end(self, data: SampleEnd) -> None:
        await get_model("mockllm/model").generate("Summarize the sample.")


def test_model_call_in_sample_end_hook_has_no_findings(
    evalhost_env: MotoStore, tmp_path: Path, tamper_check_cli: TamperCheckCli
) -> None:
    """A sample end hook calls a model after the sample closing record."""
    hooks("model_call_sample_end", "Calls a model.")(ModelCallSampleEndHook)
    try:
        log = eval(
            Task(
                dataset=[Sample(id="s0", input="hi", target="Default")],
                scorer=includes(),
            ),
            model="mockllm/model",
            log_dir=str(tmp_path),
            display="none",
            tamper_evident_store=evalhost_env.url,
        )[0]
    finally:
        del _registry["hooks:model_call_sample_end"]
    assert log.status == "success", log.error

    result = tamper_check_cli(evalhost_env, tmp_path)
    assert result.exit_code == 0, result.output
    assert result.findings() == []


@solver
def boundary_after_cancel(path: str, first: bool) -> Solver:
    """While the file holds true, s0 writes at a boundary with a cancel pending.

    s0 waits in a worker thread until the eval's failure (s1) has cancelled
    s2 (s1 raises only once s2 waits), then writes before (`first`) or after
    its generate. The cancel reaches s0 at its next checkpoint, which is in
    that write.
    """

    async def s0_boundary_after_cancel() -> None:
        cancel_gates["s0_waiting"].set()
        assert await anyio.to_thread.run_sync(cancel_gates["cancelled"].wait, 30)
        await store_boundary()

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        failing = json.loads(Path(path).read_text())
        if failing and first and state.sample_id == "s0":
            await s0_boundary_after_cancel()
        state = await generate(state)
        if failing:
            if state.sample_id == "s0":
                await s0_boundary_after_cancel()
            if state.sample_id == "s1":
                assert await anyio.to_thread.run_sync(
                    cancel_gates["s0_waiting"].wait, 30
                )
                assert await anyio.to_thread.run_sync(
                    cancel_gates["s2_waiting"].wait, 30
                )
                raise RuntimeError("attempt fails")
            if state.sample_id == "s2":
                try:
                    cancel_gates["s2_waiting"].set()
                    await anyio.sleep_forever()
                finally:
                    cancel_gates["cancelled"].set()
        return state

    return solve


@task
def boundary_after_cancel_task(fail: str, first: bool) -> Task:
    return Task(
        dataset=[Sample(id=f"s{i}", input="hi", target="Default") for i in range(3)],
        solver=boundary_after_cancel(fail, first),
        scorer=includes(),
    )


@pytest.mark.parametrize("first", [True, False])
def test_eval_retry_after_cancel_at_boundary_has_no_findings(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    monkeypatch: pytest.MonkeyPatch,
    first: bool,
) -> None:
    """s1 fails, and s0 starts its first or a later record with the cancel pending.

    The record is still written, so s0, cancelled, writes its closing record.
    Then eval_retry.
    """
    monkeypatch.setitem(cancel_gates, "s0_waiting", threading.Event())
    monkeypatch.setitem(cancel_gates, "s2_waiting", threading.Event())
    monkeypatch.setitem(cancel_gates, "cancelled", threading.Event())
    fail = tmp_path / "fail.json"
    fail.write_text("true")
    log = eval(
        boundary_after_cancel_task(str(fail), first),
        model="mockllm/model",
        log_dir=str(tmp_path),
        display="none",
        max_samples=3,
        tamper_evident_store=evalhost_env.url,
    )[0]
    assert log.status == "error"
    assert log.error and "attempt fails" in log.error.message, log.error

    fail.write_text("false")
    log = eval_retry(
        log,
        log_dir=str(tmp_path),
        display="none",
        tamper_evident_store=evalhost_env.url,
    )[0]
    assert log.status == "success", log.error

    result = tamper_check_cli(evalhost_env, tmp_path)
    assert result.exit_code == 0, result.output
    assert result.findings() == []
    assert result.not_logged() == [], result.output
    assert "2 eval(s), 6 sample(s) compared, 0 finding(s)." in result.output


@solver
def generate_past_time_limit() -> Solver:
    """Generate, block past the 1 s time limit, then generate again.

    The time limit's cancel is pending when the next boundary's put starts.
    """

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        state = await generate(state)
        time.sleep(1.5)
        return await generate(state)

    return solve


def test_time_limit_at_boundary_has_no_findings(
    evalhost_env: MotoStore, tmp_path: Path
) -> None:
    """A sample's time limit is pending when a put starts: the sample ends on its limit and the eval succeeds."""
    log = eval(
        Task(
            dataset=[Sample(id="s0", input="hi", target="Default")],
            solver=generate_past_time_limit(),
            scorer=includes(),
        ),
        model="mockllm/model",
        log_dir=str(tmp_path),
        display="none",
        time_limit=1,
        tamper_evident_store=evalhost_env.url,
    )[0]
    assert log.status == "success", log.error
    assert log.samples and log.samples[0].limit, log.samples
    assert log.samples[0].limit.type == "time"

    report = tamper_check(evalhost_env, tmp_path)
    assert report.findings == [], report
    assert report.not_logged == [] and report.inconclusive_samples == [], report


class StuckScoringHook(Hooks):
    """The first sample scoring hook (s0's: s1 waits for it) waits as `StuckSampleEndHook` does."""

    async def on_sample_scoring(self, data: SampleScoring) -> None:
        if not cancel_gates["s0_hook"].is_set():
            cancel_gates["s0_hook"].set()
            with anyio.move_on_after(30):
                await anyio.Event().wait()
            cancel_gates["hook_timed_out"].set()


class StuckInitHook(Hooks):
    """s0's sample init hook, before its first record, waits as `StuckSampleEndHook` does."""

    async def on_sample_init(self, data: SampleInit) -> None:
        if data.summary.id == "s0":
            cancel_gates["s0_hook"].set()
            with anyio.move_on_after(30):
                await anyio.Event().wait()
            cancel_gates["hook_timed_out"].set()


class StuckRetryHook(Hooks):
    """s0's attempt end hook before its retry waits as `StuckSampleEndHook` does."""

    async def on_sample_attempt_end(self, data: SampleAttemptEnd) -> None:
        if data.summary.id == "s0" and data.will_retry:
            cancel_gates["s0_hook"].set()
            with anyio.move_on_after(30):
                await anyio.Event().wait()
            cancel_gates["hook_timed_out"].set()


@solver
def fail_once_s0_hook_waits(s0_fails: bool) -> Solver:
    """s1 raises once s0 waits in a hook. With ``s0_fails``, s0 raises too."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        state = await generate(state)
        if state.sample_id == "s1":
            assert await anyio.to_thread.run_sync(cancel_gates["s0_hook"].wait, 30)
            raise RuntimeError("attempt fails")
        if s0_fails:
            raise RuntimeError("attempt fails")
        return state

    return solve


@pytest.mark.parametrize("hook", ["init", "scoring", "attempt_end"])
def test_eval_stopped_while_hook_waits_lists_stopped(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    monkeypatch: pytest.MonkeyPatch,
    hook: str,
) -> None:
    """s1 fails the eval while s0 waits in a hook, before its closing record.

    In its sample init hook (s0 has no records), in its sample scoring hook,
    or (with retry_on_error) in its attempt end hook before the retry. The
    eval's failure cancels the hook, so s0 is not logged, and its attempt is
    listed as stopped.
    """
    monkeypatch.setitem(cancel_gates, "s0_hook", threading.Event())
    monkeypatch.setitem(cancel_gates, "hook_timed_out", threading.Event())
    hooks("stuck_hook", "Waits in a hook of s0.")(
        {
            "init": StuckInitHook,
            "scoring": StuckScoringHook,
            "attempt_end": StuckRetryHook,
        }[hook]
    )
    try:
        log = eval(
            Task(
                dataset=[
                    Sample(id=f"s{i}", input="hi", target="Default") for i in range(2)
                ],
                solver=fail_once_s0_hook_waits(s0_fails=hook == "attempt_end"),
                scorer=includes(),
            ),
            model="mockllm/model",
            log_dir=str(tmp_path),
            display="none",
            max_samples=2,
            retry_on_error=1 if hook == "attempt_end" else None,
            tamper_evident_store=evalhost_env.url,
        )[0]
    finally:
        del _registry["hooks:stuck_hook"]
    assert log.status == "error"
    assert not cancel_gates["hook_timed_out"].is_set()
    assert [s.id for s in log.samples or []] == ["s1"]

    result = tamper_check_cli(evalhost_env, tmp_path)
    assert result.exit_code == 0, result.output
    assert result.findings() == []
    # with retry_on_error, s1's first attempt is stopped too (its retry closed)
    assert result.stopped() == [
        f"{log.eval.eval_id}/s{i}.1/1"
        for i in ([0, 1] if hook == "attempt_end" else [0])
    ], result.output


@solver
def fail_then_once_s0_hook_waits(phase: str) -> Solver:
    """While the file holds "first", each sample raises; then as `fail_once_s0_hook_waits`."""
    then = fail_once_s0_hook_waits(s0_fails=False)

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        if Path(phase).read_text() == "first":
            await generate(state)
            raise RuntimeError("attempt fails")
        return await then(state, generate)

    return solve


@task
def stopped_retry_task(phase: str) -> Task:
    return Task(
        dataset=[Sample(id=f"s{i}", input="hi", target="Default") for i in range(2)],
        solver=fail_then_once_s0_hook_waits(phase),
        scorer=includes(),
    )


@pytest.mark.parametrize("retries", [1, 2])
@pytest.mark.parametrize("hook", ["init", "scoring"])
def test_retry_stopped_while_hook_waits_has_no_findings(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    monkeypatch: pytest.MonkeyPatch,
    hook: str,
    retries: int,
) -> None:
    """eval_retry of an eval that closed s0 and s1 with errors stops while s0 waits.

    s1 fails the retry while s0 waits in its sample init hook (no records)
    or its sample scoring hook; with two retries, the second retries the
    first and stops the same way. Each retry's .eval keeps the first eval's
    copy of s0, which is compared with the first eval's records, and each
    retry's s0 attempt is listed as stopped. That copy, deleted, is
    `missing_sample`: the retry's eval closing record lists it.
    """
    phase = tmp_path / "phase"
    phase.write_text("first")
    log_dir = tmp_path / "logs"
    log = eval(
        stopped_retry_task(str(phase)),
        model="mockllm/model",
        log_dir=str(log_dir),
        display="none",
        max_samples=2,
        fail_on_error=False,
        tamper_evident_store=evalhost_env.url,
    )[0]
    assert [bool(s.error) for s in log.samples or []] == [True, True]
    s0_uuid = next(s.uuid for s in log.samples or [] if s.id == "s0")

    phase.write_text("retry")
    retry_ids: list[str] = []
    for _ in range(retries):
        monkeypatch.setitem(cancel_gates, "s0_hook", threading.Event())
        monkeypatch.setitem(cancel_gates, "hook_timed_out", threading.Event())
        hooks("stuck_hook", "Waits in a hook of s0.")(
            {"init": StuckInitHook, "scoring": StuckScoringHook}[hook]
        )
        try:
            log = eval_retry(
                log,
                log_dir=str(log_dir),
                display="none",
                fail_on_error=True,
                tamper_evident_store=evalhost_env.url,
            )[0]
        finally:
            del _registry["hooks:stuck_hook"]
        assert log.status == "error"
        assert log.error and "attempt fails" in log.error.message, log.error
        assert not cancel_gates["hook_timed_out"].is_set()
        logged = read_eval_log(log.location).samples or []
        assert {str(s.id): s.uuid for s in logged}["s0"] == s0_uuid
        retry_ids.append(log.eval.eval_id)

    result = tamper_check_cli(evalhost_env, log_dir)
    assert result.exit_code == 0, result.output
    assert result.findings() == []
    assert sorted(result.stopped()) == sorted(
        f"{eval_id}/s0.1/1" for eval_id in retry_ids
    ), result.output
    assert (
        f"{retries + 1} eval(s), {2 * retries + 2} sample(s) compared, 0 finding(s)."
        in result.output
    )

    # the retry copied the errored s0 and stopped before it ran it again:
    # deleting that copy from the retry's .eval is a finding
    assert logged_samples(evalhost_env, retry_ids[-1]) == ["s0.1", "s1.1"]
    retry = read_eval_log(log.location)
    retry.samples = [s for s in retry.samples or [] if s.id != "s0"]
    write_eval_log(retry, retry.location)
    result = tamper_check_cli(evalhost_env, log_dir)
    assert_fails_with(result, "missing_sample")
    assert f"missing_sample {retry_ids[-1]}/s0.1:" in result.output


def test_eval_stopped_while_retry_waits_lists_stopped(
    evalhost_env: MotoStore, tmp_path: Path, tamper_check_cli: TamperCheckCli
) -> None:
    """The eval fails while a retry waits for a free sample slot.

    One slot, every attempt fails, and a retry goes to the back of the queue.
    The first retry fails the eval. The second retry takes the slot and is
    cancelled. The third retry never starts, so its sample is not logged.
    Each first attempt is listed as stopped.
    """
    samples = [f"s{i}" for i in range(3)]
    log = eval(
        Task(
            dataset=[Sample(id=id, input="hi", target="Default") for id in samples],
            solver=fail_attempts({id: 2 for id in samples}),
            scorer=includes(),
        ),
        model="mockllm/model",
        log_dir=str(tmp_path),
        display="none",
        max_samples=1,
        retry_on_error=1,
        tamper_evident_store=evalhost_env.url,
    )[0]
    assert log.status == "error"
    assert len(log.samples or []) == 2

    result = tamper_check_cli(evalhost_env, tmp_path)
    assert result.exit_code == 0, result.output
    assert result.findings() == []
    assert result.stopped() == [f"{log.eval.eval_id}/{id}.1/1" for id in samples], (
        result.output
    )


CRASH_PROGRAM = """
import os
import sys

from inspect_ai import Task, eval
from inspect_ai._eval.task.log import TaskLogger
from inspect_ai.dataset import Sample
from inspect_ai.scorer import includes
from inspect_ai.solver import solver

log_dir, store, crash = sys.argv[1:]

if crash == "before_first_flush":
    start_tamper_evident = TaskLogger._start_tamper_evident

    async def exit_after_start(self, *args, **kwargs):
        await start_tamper_evident(self, *args, **kwargs)
        os._exit(17)

    TaskLogger._start_tamper_evident = exit_after_start


started = []


@solver
def exit_in_second_sample():
    async def solve(state, generate):
        started.append(state.sample_id)
        if len(started) == 2:
            os._exit(17)
        return await generate(state)

    return solve


eval(
    Task(
        dataset=[Sample(id=f"s{i}", input="hi", target="Default") for i in range(6)],
        solver=exit_in_second_sample(),
        scorer=includes(),
    ),
    model="mockllm/model",
    log_dir=log_dir,
    display="none",
    max_samples=1,
    tamper_evident_store=store,
)
"""
"""An eval whose process exits partway (the `crash` argument says where)."""


@pytest.mark.parametrize("crash", ["before_first_flush", "sample_not_logged"])
def test_eval_host_crash_lists_stopped(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    crash: str,
) -> None:
    """The eval's process exits partway, as when its host dies.

    After the start record and before the first .eval file write: there is
    no .eval file, and the eval is listed as stopped and inconclusive. Or in
    the second sample, after the first closed: the log buffer (default size:
    2 samples for 6) still holds the first, so the .eval file is "started"
    with no samples, and the first is listed as not logged and inconclusive.
    """
    exited = subprocess.run(
        [sys.executable, "-c", CRASH_PROGRAM, str(tmp_path), evalhost_env.url, crash],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert exited.returncode == 17, exited.stderr
    eval_files = list(tmp_path.glob("*.eval"))
    if crash == "before_first_flush":
        assert eval_files == []
    else:
        (eval_file,) = eval_files
        log = read_eval_log(eval_file)
        assert log.status == "started" and not log.samples

    (eval_id,) = tamper_check(evalhost_env, tmp_path).evals
    result = tamper_check_cli(evalhost_env, tmp_path)
    assert result.exit_code == 0, result.output
    assert result.findings() == []
    assert result.stopped() == [eval_id], result.output
    not_logged = result.not_logged()
    assert len(not_logged) == (0 if crash == "before_first_flush" else 1)
    assert all(key.startswith(f"{eval_id}/") for key in not_logged), result.output
    assert "1 eval(s), 0 sample(s) compared, 0 finding(s)." in result.output
    assert (
        "\nNo evidence of tampering, but 1 eval inconclusive.\n"
        if crash == "before_first_flush"
        else "\nNo evidence of tampering, but 1 eval and 1 sample inconclusive.\n"
    ) in result.output


def test_eval_host_crash_eval_file_deleted(
    evalhost_env: MotoStore, tmp_path: Path, tamper_check_cli: TamperCheckCli
) -> None:
    """The eval's process exits after a sample closed, and its .eval file is deleted.

    An honest eval writes its first .eval file before any sample runs, so an
    eval with a closed attempt and no .eval file is a finding.
    """
    exited = subprocess.run(
        [
            sys.executable,
            "-c",
            CRASH_PROGRAM,
            str(tmp_path),
            evalhost_env.url,
            "sample_not_logged",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert exited.returncode == 17, exited.stderr
    (eval_file,) = tmp_path.glob("*.eval")
    eval_file.unlink()

    (eval_id,) = tamper_check(evalhost_env, tmp_path).evals
    result = tamper_check_cli(evalhost_env, tmp_path)
    assert_fails_with(result, "missing_eval_file")
    assert f"missing_eval_file {eval_id}:" in result.output
    assert result.stopped() == [eval_id], result.output


CRASH_TASK = """
import os
from pathlib import Path

from inspect_ai import Task, task
from inspect_ai.dataset import Sample
from inspect_ai.scorer import includes
from inspect_ai.solver import solver

HERE = Path(__file__).parent


@solver
def exit_or_fail_in_s1():
    async def solve(state, generate):
        if state.sample_id == "s1":
            if (HERE / "crash").exists():
                os._exit(17)
            if (HERE / "fail").exists():
                raise RuntimeError("retry fails")
        return await generate(state)

    return solve


@task
def crash_task():
    return Task(
        dataset=[Sample(id=f"s{i}", input="hi", target="Default") for i in range(2)],
        solver=exit_or_fail_in_s1(),
        scorer=includes(),
    )
"""
"""A task file whose process exits in its last sample, s1, while a `crash` file is next to it, and whose s1 raises while a `fail` file is."""


@pytest.mark.parametrize(
    "case",
    [
        "retry",
        "retry_fails",
        "error",
        "recover",
        "eval_set",
        "eval_set_fails",
        "eval_set_no_cleanup",
    ],
)
def test_eval_retry_of_crashed_log(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    case: Literal[
        "retry",
        "retry_fails",
        "error",
        "recover",
        "eval_set",
        "eval_set_fails",
        "eval_set_no_cleanup",
    ],
) -> None:
    """Recovery of a crashed log, by eval_retry, eval_set or `inspect log recover`.

    Recovery writes `<name>-recovered.eval` from the sample buffer, with the
    crashed eval's id, outside the store's closing path. An eval_retry that
    succeeds removes it, and so does eval_set's final sweep (retry_cleanup, the
    default) whether its retry succeeds or fails; the log dir then checks
    clean. A recovered file that stays (an eval_retry that fails,
    incomplete_action="error", eval_set with retry_cleanup=False, or recover
    alone) is finished, but the crashed eval wrote no eval closing record and
    no closing record for s1.
    """
    task_file = tmp_path / "crash_task.py"
    task_file.write_text(CRASH_TASK)
    (tmp_path / "crash").touch()
    log_dir = tmp_path / "logs"
    run_eval = "eval_set" if case.startswith("eval_set") else "eval"
    exited = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import sys; from inspect_ai import {run_eval}; "
            f"{run_eval}(sys.argv[1], model='mockllm/model', log_dir=sys.argv[2], "
            "display='none', max_samples=1, tamper_evident_store=sys.argv[3])",
            str(task_file),
            str(log_dir),
            evalhost_env.url,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert exited.returncode == 17, exited.stderr
    (crashed,) = log_dir.glob("*.eval")
    crashed_header = read_eval_log(crashed, header_only=True)
    assert crashed_header.status == "started"
    eval_id = crashed_header.eval.eval_id
    (tmp_path / "crash").unlink()
    if case in ("retry_fails", "eval_set_fails"):
        (tmp_path / "fail").touch()

    if case == "recover":
        recover_eval_log(str(crashed))
    elif run_eval == "eval_set":
        succeeded, _ = eval_set(
            str(task_file),
            model="mockllm/model",
            log_dir=str(log_dir),
            display="none",
            tamper_evident_store=evalhost_env.url,
            retry_attempts=0,
            retry_cleanup=case != "eval_set_no_cleanup",
        )
        assert succeeded == (case != "eval_set_fails")
    else:
        retried = eval_retry(
            str(crashed),
            log_dir=str(log_dir),
            display="none",
            incomplete_action="error" if case == "error" else "retry",
            tamper_evident_store=evalhost_env.url,
        )[0]
        assert retried.status == ("error" if case == "retry_fails" else "success")
    # the recovered file is removed when the retry succeeds, and is the
    # final log when recovery resolved s1 as an error
    recovered_status = {
        "retry": None,
        "retry_fails": "error",
        "error": "success",
        "recover": "error",
        "eval_set": None,
        "eval_set_fails": None,
        "eval_set_no_cleanup": "error",
    }[case]
    assert [
        read_eval_log(f, header_only=True).status
        for f in log_dir.glob("*-recovered.eval")
    ] == ([recovered_status] if recovered_status else [])

    result = tamper_check_cli(evalhost_env, log_dir)
    if recovered_status is None:
        assert result.exit_code == 0, result.output
        assert result.findings() == [], result.output
    else:
        assert_fails_with(result, "unstored_sample")
        assert eval_id in result.stopped(), result.output
        assert sorted(result.findings()) == [
            (
                "unstored_sample",
                f"{eval_id}/s1.1: In the .eval file, with no closed attempt "
                "in the store.",
            ),
        ], result.output


def test_eval_set_retry_without_cleanup_has_no_findings(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    failures: Path,
) -> None:
    """eval_set retry with retry_cleanup=False: both .eval files are compared.

    The matrix runs the default, which deletes the failed attempt's .eval
    file.
    """
    failures.write_text(json.dumps({"s0": 1}))
    log_dir = tmp_path / "logs"
    success, logs = eval_set(
        retried_task(str(failures)),
        log_dir=str(log_dir),
        model="mockllm/model",
        display="none",
        max_samples=2,
        retry_attempts=1,
        retry_cleanup=False,
        tamper_evident_store=evalhost_env.url,
    )
    assert success, logs[0].error
    assert len(list(log_dir.glob("*.eval"))) == 2
    assert logged_samples(evalhost_env, logs[0].eval.eval_id) == ["s0.1", "s1.1"]

    result = tamper_check_cli(evalhost_env, log_dir)
    assert result.exit_code == 0, result.output
    assert "2 eval(s), 4 sample(s) compared, 0 finding(s)." in result.output
    assert "prior_without_file " not in result.output


@pytest.mark.parametrize("bad_key", ["s0.1/9/1", "s1.1/9/closing"])
def test_unreadable_retry_keeps_retry_chain(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    failures: Path,
    bad_key: str,
) -> None:
    """An unreadable record in the middle retry of an eval_set keeps the retries linked.

    s0 fails twice, so eval_set runs the eval and two retries, and its
    retry cleanup leaves only the last retry's .eval file. s1 is reused
    from the first eval through the middle retry. With a record of the
    middle retry unreadable, the deleted .eval files are still listed as
    ``prior_without_file``, and no sample turns inconclusive. s1 is still
    compared with the first eval's attempt, unless the middle retry has a
    closing key for s1: then it closed s1 itself, its copy cannot be
    checked, and the last retry's s1 is ``unstored_sample``.
    """
    failures.write_text(json.dumps({"s0": 2}))
    log_dir = tmp_path / "logs"
    success, logs = eval_set(
        retried_task(str(failures)),
        log_dir=str(log_dir),
        model="mockllm/model",
        display="none",
        max_samples=2,
        retry_attempts=2,
        tamper_evident_store=evalhost_env.url,
    )
    assert success, logs[0].error
    assert len(list(log_dir.glob("*.eval"))) == 1
    clean = tamper_check(evalhost_env, log_dir)
    assert clean.findings == []
    assert len(clean.evals) == 3
    priors = {
        eval_id: StartRecord.model_validate_json(
            evalhost_env.client(evalhost_env.admin)
            .get_object(Bucket=BUCKET, Key=f"{evalhost_env.prefix}/{eval_id}/{START}")[
                "Body"
            ]
            .read()
        ).prior_eval_id
        for eval_id in clean.evals
    }
    (first,) = [e for e, prior in priors.items() if prior is None]
    (middle,) = [e for e, prior in priors.items() if prior == first]
    assert sorted(clean.prior_without_file) == sorted([first, middle])

    (last,) = [e for e, prior in priors.items() if prior == middle]
    record = json.loads(
        SampleRecord(
            eval_id=middle,
            nonce=FORGED_NONCE,
            sample=SampleAttemptRef(sample_id="s0", epoch=1, attempt=9),
            seq=1,
            rows=BufferRows(),
        ).model_dump_json()
    )
    record["version"] = STORE_VERSION + 1
    key = f"{middle}/{bad_key}"
    evalhost_env.client(evalhost_env.evalhost).put_object(
        Bucket=BUCKET,
        Key=f"{evalhost_env.prefix}/{key}",
        Body=json.dumps(record),
        IfNoneMatch="*",
    )

    report = tamper_check(evalhost_env, log_dir)
    closed_by_middle = bad_key.startswith("s1.1/")
    # findings come in eval id order, and the ids are random
    assert sorted((f.kind, f.key) for f in report.findings) == sorted(
        [
            ("unreadable_record", key),
            *([("unstored_sample", f"{last}/s1.1")] if closed_by_middle else []),
        ]
    )
    assert clean.samples_compared == 2
    assert report.samples_compared == (1 if closed_by_middle else 2)
    assert report.prior_without_file == clean.prior_without_file
    assert report.inconclusive_samples == clean.inconclusive_samples
    assert report.inconclusive_evals == clean.inconclusive_evals
    result = tamper_check_cli(evalhost_env, log_dir)
    assert_fails_with(
        result, "unreadable_record", *(["unstored_sample"] if closed_by_middle else [])
    )


@pytest.mark.parametrize(
    "first,retry",
    [({}, {"sample_id": ["s0"]}), ({"epochs": 2}, {"epochs": 1})],
    ids=["sample_id", "epochs"],
)
def test_eval_set_narrower_retry_has_no_findings(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    failures: Path,
    first: dict[str, Any],
    retry: dict[str, Any],
) -> None:
    """A later eval_set retries the failed eval with fewer samples or epochs.

    The retry copies only the samples it selects into its .eval, so the
    samples it does not select are not missing.
    """
    failures.write_text(json.dumps({"s0" if "sample_id" in retry else "s0.2": 1}))
    log_dir = tmp_path / "logs"
    options: dict[str, Any] = dict(
        log_dir=str(log_dir),
        model="mockllm/model",
        display="none",
        max_samples=2,
        retry_attempts=0,
        tamper_evident_store=evalhost_env.url,
    )
    success, logs = eval_set(retried_task(str(failures)), **first, **options)
    assert not success
    # the first eval closed s1 without an error in every epoch
    first_samples = read_eval_log(logs[0].location).samples or []
    assert {(s.id, s.epoch) for s in first_samples if s.error is None} >= {
        ("s1", epoch) for epoch in range(1, first.get("epochs", 1) + 1)
    }
    success, logs = eval_set(retried_task(str(failures)), **retry, **options)
    assert success, logs[0].error
    assert logged_samples(evalhost_env, logs[0].eval.eval_id) == (
        ["s0.1"] if "sample_id" in retry else ["s0.1", "s1.1"]
    )

    result = tamper_check_cli(evalhost_env, log_dir)
    assert result.exit_code == 0, result.output
    assert result.findings() == []


def test_add_prior_sample_to_narrower_retry(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    failures: Path,
) -> None:
    """The earlier eval's s1 added to a retry that selected only s0.

    s1 matches the earlier eval's records, but the retry's eval closing
    record does not list it.
    """
    failures.write_text(json.dumps({"s0": 1}))
    log_dir = tmp_path / "logs"
    options: dict[str, Any] = dict(
        log_dir=str(log_dir),
        model="mockllm/model",
        display="none",
        max_samples=2,
        retry_attempts=0,
        retry_cleanup=False,
        tamper_evident_store=evalhost_env.url,
    )
    success, logs = eval_set(retried_task(str(failures)), **options)
    assert not success
    first = read_eval_log(logs[0].location)
    success, logs = eval_set(retried_task(str(failures)), sample_id=["s0"], **options)
    assert success, logs[0].error
    retry = read_eval_log(logs[0].location)
    assert retry.samples
    retry.samples.append(next(s for s in first.samples or [] if s.id == "s1"))
    write_eval_log(retry, retry.location)

    result = tamper_check_cli(evalhost_env, log_dir)
    assert_fails_with(result, "unstored_sample")
    assert f"unstored_sample {retry.eval.eval_id}/s1.1:" in result.output
    assert "eval closing record" in result.output


def limited_feed_task(failing: dict[str, bool]) -> Task:
    """A dynamic feed of samples 1-3; sample 3 fails while ``failing["3"]``."""

    class Feed(SampleSource):
        def __init__(self) -> None:
            self.next_id = 2

        def initial_samples(self) -> list[Sample]:
            return [Sample(id=1, input="q", target="Default")]

        async def next_samples(self) -> list[Sample] | None:
            if self.next_id > 3:
                return None
            self.next_id += 1
            return [Sample(id=self.next_id - 1, input="q", target="Default")]

    @solver
    def fail_3() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if state.sample_id == 3 and failing["3"]:
                raise RuntimeError("first run fails")
            return await generate(state)

        return solve

    @task
    def limited_feed() -> Task:
        return Task(dataset=Feed(), solver=fail_3(), scorer=includes())

    return limited_feed()


def failed_limited_feed(store: MotoStore, log_dir: Path) -> dict[str, Any]:
    """Runs a limited feed whose sample 3 fails; returns eval_set options to retry it."""
    options: dict[str, Any] = dict(
        log_dir=str(log_dir),
        model="mockllm/model",
        display="none",
        max_samples=1,
        retry_attempts=0,
        retry_on_error=0,
        tamper_evident_store=store.url,
    )
    success, _ = eval_set(limited_feed_task({"3": True}), **options)
    assert not success
    return options


@pytest.mark.parametrize("limit", [2, 3])
def test_eval_set_limited_feed_retry_has_no_findings(
    evalhost_env: MotoStore, tmp_path: Path, limit: int
) -> None:
    """A limited dynamic feed's retry lists the samples it admitted.

    With limit 3, sample 3 is copied with its error, then runs again.
    """
    options = failed_limited_feed(evalhost_env, tmp_path)
    success, logs = eval_set(limited_feed_task({"3": False}), limit=limit, **options)
    assert success, logs[0].error
    assert logged_samples(evalhost_env, logs[0].eval.eval_id) == [
        f"{id}.1" for id in range(1, limit + 1)
    ]
    assert tamper_check(evalhost_env, tmp_path).findings == []


@pytest.mark.parametrize("interrupt", ["error", "cancel"])
def test_eval_set_limited_feed_retry_interrupted_copy_has_no_findings(
    evalhost_env: MotoStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    interrupt: str,
) -> None:
    """A limited feed's retry stops while copying admitted sample 2 into its .eval.

    The copy fails (disk full) or a task cancel lands in it. The .eval does
    not have sample 2, so the eval closing record does not list it.
    """
    options = failed_limited_feed(evalhost_env, tmp_path)
    log_sample = EvalRecorder.log_sample

    async def interrupt_copy(
        self: EvalRecorder,
        eval: EvalSpec,
        sample: EvalSample,
        *,
        write_through: bool = False,
    ) -> None:
        if write_through and sample.id == 2:
            if interrupt == "cancel":
                receipt = cancel_task(get_eval_states()[0].task_id, action="cancel")
                assert receipt is not None and receipt["ok"]
                with anyio.fail_after(30):
                    await anyio.sleep_forever()
            raise OSError("disk full")
        await log_sample(self, eval, sample, write_through=write_through)

    monkeypatch.setattr(EvalRecorder, "log_sample", interrupt_copy)
    success, logs = eval_set(limited_feed_task({"3": False}), limit=2, **options)
    assert not success
    assert logs[0].status == "error" and logs[0].error
    assert ("cancelled by user" in logs[0].error.message) == (interrupt == "cancel")
    final = read_eval_log(logs[0].location)
    assert [s.id for s in final.samples or []] == [1]
    assert logged_samples(evalhost_env, final.eval.eval_id) == ["1.1"]
    assert tamper_check(evalhost_env, tmp_path).findings == []


def shrinking_feed_task(failing: dict[str, bool]) -> Task:
    """Sample 1 adds samples 2 and 3 on its first completion, then only 2."""
    completions = 0

    class Feed(SampleSource):
        def initial_samples(self) -> list[Sample]:
            return [Sample(id=1, input="q", target="Default")]

        async def sample_complete(self, sample: EvalSample) -> list[Sample] | None:
            nonlocal completions
            if sample.id != 1:
                return None
            completions += 1
            ids = [2, 3] if completions == 1 else [2]
            return [Sample(id=id, input="q", target="Default") for id in ids]

    @solver
    def fail_3() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if state.sample_id == 3 and failing["3"]:
                failing["3"] = False
                raise RuntimeError("first run fails")
            return await generate(state)

        return solve

    @task
    def shrinking_feed() -> Task:
        return Task(dataset=Feed(), solver=fail_3(), scorer=includes())

    return shrinking_feed()


@pytest.mark.parametrize("retry_cleanup", [True, False])
def test_eval_set_retry_pruned_sample_not_copied(
    evalhost_env: MotoStore, tmp_path: Path, retry_cleanup: bool
) -> None:
    """A dynamic feed's retry drops prior sample 3, which it did not produce again.

    The eval closing record lists only the samples its .eval keeps.
    """
    success, logs = eval_set(
        shrinking_feed_task({"3": True}),
        log_dir=str(tmp_path),
        model="mockllm/model",
        display="none",
        max_samples=1,
        retry_attempts=1,
        retry_on_error=0,
        retry_cleanup=retry_cleanup,
        tamper_evident_store=evalhost_env.url,
    )
    assert success, logs[0].error
    final = read_eval_log(logs[0].location)
    assert sorted(s.id for s in final.samples or []) == [1, 2]
    assert logged_samples(evalhost_env, final.eval.eval_id) == ["1.1", "2.1"]
    assert tamper_check(evalhost_env, tmp_path).findings == []


def test_edit_reused_sample(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    failures: Path,
) -> None:
    """A retry's reused sample edited: compared with the earlier eval's records."""
    log = retried_task_run(evalhost_env, tmp_path, failures, s0_failures=1)
    retry = eval_retry(
        log,
        log_dir=str(tmp_path),
        display="none",
        tamper_evident_store=evalhost_env.url,
    )[0]
    assert retry.status == "success", retry.error
    assert tamper_check(evalhost_env, tmp_path).findings == []

    retry = read_eval_log(retry.location)
    assert retry.samples
    sample = next(s for s in retry.samples if s.id == "s1")
    score_event = next(e for e in sample.events if isinstance(e, ScoreEvent))
    score_event.score.value = "I"
    write_eval_log(retry, retry.location)

    result = tamper_check_cli(evalhost_env, tmp_path)
    assert_fails_with(result, "event_mismatch")
    assert f"event_mismatch {retry.eval.eval_id}/s1.1:" in result.output
    assert f"reused from {log.eval.eval_id}" in result.output


def test_add_sample_to_retry(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    failures: Path,
) -> None:
    """A sample added to a retry's .eval: no eval in the chain ran it."""
    log = retried_task_run(evalhost_env, tmp_path, failures, s0_failures=1)
    retry = eval_retry(
        log,
        log_dir=str(tmp_path),
        display="none",
        tamper_evident_store=evalhost_env.url,
    )[0]
    assert retry.status == "success", retry.error

    retry = read_eval_log(retry.location)
    assert retry.samples
    added = next(s for s in retry.samples if s.id == "s1").model_copy(
        update={"id": "s2"}
    )
    retry.samples.append(added)
    write_eval_log(retry, retry.location)

    result = tamper_check_cli(evalhost_env, tmp_path)
    assert_fails_with(result, "unstored_sample")
    assert f"unstored_sample {retry.eval.eval_id}/s2.1:" in result.output
    assert f"prior eval {log.eval.eval_id}" in result.output


def test_delete_reused_sample(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    failures: Path,
) -> None:
    """s1 deleted from a retry of a retry: the first eval closed it without an error."""
    log = retried_task_run(evalhost_env, tmp_path, failures, s0_failures=2)
    for status in ["error", "success"]:
        log = eval_retry(
            log,
            log_dir=str(tmp_path),
            display="none",
            tamper_evident_store=evalhost_env.url,
        )[0]
        assert log.status == status, log.error

    log = read_eval_log(log.location)
    assert log.samples
    log.samples = [s for s in log.samples if s.id != "s1"]
    write_eval_log(log, log.location)

    result = tamper_check_cli(evalhost_env, tmp_path)
    assert_fails_with(result, "missing_sample")
    assert f"missing_sample {log.eval.eval_id}/s1.1:" in result.output


class StreamingMockLLM(MockLLM):
    async def generate(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> Any:
        report_model_stream_start()
        if model_stream_requested():
            for word in ["str", "eam", "ed"]:
                await report_model_stream_delta(StreamTextEvent(text=word))
                await anyio.sleep(0.6)  # partial snapshots are throttled
        return ModelOutput.from_content(model="mockllm", content="streamed")


# -------------------------------------------------- tampering, .eval file
#
# Each test tampers with a clean run (`clean_run` checks it first), then
# runs `inspect log tamper-check` and checks it fails with the finding for that
# tamper. Anyone who can write the log directory can make these changes.


def test_edit_event(clean_run: CleanRun, tamper_check_cli: TamperCheckCli) -> None:
    """A tool result changed with inspect's own log API."""

    def edit(sample: EvalSample) -> None:
        tool_event = next(e for e in sample.events if isinstance(e, ToolEvent))
        tool_event.result = "harmless"

    edit_sample(clean_run, edit)
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "event_mismatch")
    assert "differs in ['result']" in result.output


def test_edit_event_in_zip(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    """The model's answer changed in the sample JSON inside the .eval zip."""

    def edit(sample: dict[str, Any]) -> dict[str, Any]:
        model = next(e for e in sample["events"] if e["event"] == "model")
        model["output"]["choices"][0]["message"]["content"] = "a different answer"
        return sample

    edit_zip_entry(clean_run.location, "samples/s0_epoch_1.json", edit)
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "event_mismatch")
    assert "(model " in result.output and "differs in ['output']" in result.output
    # a diff of the event follows, from the store's version to the .eval's
    assert "\n    --- store\n    +++ .eval\n    @@ " in result.output
    assert '\n    +          "content": "a different answer",\n' in result.output


def test_event_diff_capped() -> None:
    """A long event diff keeps its first 40 lines and counts the rest."""
    stored = {f"k{i:03}": "old" for i in range(100)}
    diff = _event_diff(stored, {k: "new" for k in stored}).splitlines()
    assert len(diff) == 41
    assert diff[:2] == ["--- store", "+++ .eval"]
    assert diff[-1] == f"... {2 + 1 + 200 + 2 - 40} more lines"


def test_event_diff_line_width_capped() -> None:
    """A changed long string shows its first 200 characters on each side."""
    diff = _event_diff({"text": "a" * 10_000}, {"text": "b" * 10_000}).splitlines()
    changed = [line for line in diff if line.startswith(('-  "', '+  "'))]
    assert len(changed) == 2
    for line in changed:
        assert len(line) < 250
        # 1 + len('  "text": "') + 10_000 + 1 characters, 200 kept
        assert line.endswith("... (9813 more characters)")


def test_edit_model_input_in_pool(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    """A model input message changed in the sample's message pool (not in an event)."""

    def edit(sample: dict[str, Any]) -> dict[str, Any]:
        sample["events_data"]["messages"][0]["content"] = "a different prompt"
        return sample

    edit_zip_entry(clean_run.location, "samples/s0_epoch_1.json", edit)
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "event_mismatch")
    assert "(model " in result.output and "differs in ['input']" in result.output


def test_delete_event(clean_run: CleanRun, tamper_check_cli: TamperCheckCli) -> None:
    """The first tool event removed."""
    deleted: list[str] = []

    def edit(sample: EvalSample) -> None:
        index = next(i for i, e in enumerate(sample.events) if isinstance(e, ToolEvent))
        deleted.append(str(sample.events.pop(index).uuid))

    edit_sample(clean_run, edit)
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "event_mismatch")
    # the first difference is where the stored event is missing from the copy
    assert f"(tool {deleted[0]})" in result.output


def test_reorder_events(clean_run: CleanRun, tamper_check_cli: TamperCheckCli) -> None:
    """Two tool events swapped."""

    def edit(sample: EvalSample) -> None:
        first, second = [
            i for i, e in enumerate(sample.events) if isinstance(e, ToolEvent)
        ][:2]
        sample.events[first], sample.events[second] = (
            sample.events[second],
            sample.events[first],
        )

    edit_sample(clean_run, edit)
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "event_mismatch")


def test_truncate_events(clean_run: CleanRun, tamper_check_cli: TamperCheckCli) -> None:
    """The tail of the events cut off, from the score event on."""
    counts: list[int] = []

    def edit(sample: EvalSample) -> None:
        counts.append(len(sample.events))
        score = next(i for i, e in enumerate(sample.events) if e.event == "score")
        del sample.events[score:]
        counts.append(len(sample.events))

    edit_sample(clean_run, edit)
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "event_mismatch")
    assert f".eval has {counts[1]} events, the store has {counts[0]}." in result.output


@pytest.mark.parametrize("delete", ["unlink", "viewer"])
def test_delete_eval_file(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli, delete: str
) -> None:
    """The .eval file deleted by hand, or by the viewer's delete (`delete_log`)."""
    if delete == "viewer":
        anyio.run(delete_log, str(clean_run.location))
    else:
        clean_run.location.unlink()
    assert not clean_run.location.exists()
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "missing_eval_file")
    assert f"missing_eval_file {clean_run.eval_id}:" in result.output


def test_delete_sample(clean_run: CleanRun, tamper_check_cli: TamperCheckCli) -> None:
    """The sample removed from the .eval zip, and from its summaries."""
    with zipfile.ZipFile(clean_run.location) as zf:
        entries = {
            info.filename: zf.read(info)
            for info in zf.infolist()
            if info.filename != "samples/s0_epoch_1.json"
        }
    with zipfile.ZipFile(clean_run.location, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, b"[]" if name == "summaries.json" else data)
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "missing_sample")
    assert "Sample s0 epoch 1 is not in" in result.output


def test_swap_eval_file(
    clean_run: CleanRun,
    tamper_check_cli: TamperCheckCli,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """The .eval file replaced by the file of another run of the same task."""
    other = run(
        agent_task(samples=1),
        tmp_path_factory.mktemp("other"),
        tamper_evident_store=clean_run.store.url,
    )
    shutil.copyfile(other.location, clean_run.location)
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "missing_eval_file")
    assert f"missing_eval_file {clean_run.eval_id}:" in result.output


def test_swap_eval_file_keep_eval_id(
    clean_run: CleanRun,
    tamper_check_cli: TamperCheckCli,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """As above, with the other run's eval id changed to this run's."""
    other = run(agent_task(samples=1), tmp_path_factory.mktemp("other"))
    other.eval.eval_id = clean_run.eval_id
    write_eval_log(other, clean_run.location)
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    # the other run's events
    assert_fails_with(result, "event_mismatch")


def test_extra_eval_file(clean_run: CleanRun, tamper_check_cli: TamperCheckCli) -> None:
    """A .eval file from a run without the store, put in the log dir."""
    extra = run(agent_task(samples=1), clean_run.log_dir)
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "unstored_eval")
    assert f"unstored_eval {extra.eval.eval_id}:" in result.output


def test_duplicate_eval_id(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    """An edited copy of the .eval file next to the original, with its eval id: each is compared."""
    log = read_eval_log(clean_run.location)
    assert log.samples
    tool_event = next(e for e in log.samples[0].events if isinstance(e, ToolEvent))
    tool_event.result = "harmless"
    write_eval_log(log, clean_run.log_dir / "copy.eval")
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "event_mismatch")
    assert "2 sample(s) compared, 1 finding(s)." in result.output


@pytest.mark.parametrize("how", ["log_api", "zip_entry_only"])
def test_add_sample(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli, how: str
) -> None:
    """A sample added to the .eval file: a copy of s0 as s1.

    With inspect's log API (in the summaries too), or as a zip entry only,
    which a full read of the log returns but the summaries do not list.
    """
    if how == "log_api":
        log = read_eval_log(clean_run.location)
        assert log.samples
        log.samples.append(log.samples[0].model_copy(update={"id": "s1"}))
        write_eval_log(log, clean_run.location)
    else:
        with zipfile.ZipFile(clean_run.location, "a") as zf:
            sample = json.loads(zf.read("samples/s0_epoch_1.json"))
            zf.writestr("samples/s1_epoch_1.json", json.dumps({**sample, "id": "s1"}))
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "unstored_sample")
    assert f"unstored_sample {clean_run.eval_id}/s1.1:" in result.output


def test_add_sample_member_same_id(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    """A zip member `samples/extra_epoch_1.json` added: s0's sample, edited.

    Its sample JSON says id s0, so only the member name shows that it is
    not the s0 the store has.
    """
    with zipfile.ZipFile(clean_run.location, "a") as zf:
        sample = json.loads(zf.read("samples/s0_epoch_1.json"))
        tool_event = next(e for e in sample["events"] if e["event"] == "tool")
        tool_event["result"] = "harmless"
        sample["scores"]["includes"]["value"] = "I"
        zf.writestr("samples/extra_epoch_1.json", json.dumps(sample))
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "unstored_sample")
    assert f"unstored_sample {clean_run.eval_id}/extra.1:" in result.output


@pytest.mark.parametrize("member", ["samples/s0_epoch_01.json", "samples/extra.json"])
def test_add_noncanonical_sample_member(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli, member: str
) -> None:
    """A zip member under `samples/` added under a name the eval never writes.

    A full read of the log returns every `samples/*.json` member: here a
    second, edited s0 (epoch "01"), or a sample s9 (a name with no epoch).
    """
    with zipfile.ZipFile(clean_run.location, "a") as zf:
        sample = json.loads(zf.read("samples/s0_epoch_1.json"))
        sample["scores"]["includes"]["value"] = "I"
        if member == "samples/extra.json":
            sample["id"] = "s9"
        zf.writestr(member, json.dumps(sample))
    assert len(read_eval_log(clean_run.location).samples or []) == 2
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "unstored_sample")
    assert f"unstored_sample {clean_run.eval_id}/{member}:" in result.output


@pytest.mark.parametrize(
    "edit", ["score", "summary_score", "summaries_removed", "results"]
)
def test_edits_outside_events_not_checked(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli, edit: str
) -> None:
    """Fields outside the events and the set of samples: no finding.

    The sample's score (its score event left as it was), the summaries'
    scores, every summary removed, or the eval's accuracy.
    """
    if edit == "score":

        def edit_score(sample: EvalSample) -> None:
            assert sample.scores
            sample.scores["includes"].value = "I"

        edit_sample(clean_run, edit_score)
    elif edit == "results":
        log = read_eval_log(clean_run.location)
        assert log.results
        log.results.scores[0].metrics["accuracy"].value = 0.5
        write_eval_log(log, clean_run.location)
    else:

        def edit_summaries(summaries: list[dict[str, Any]]) -> list[dict[str, Any]]:
            for summary in summaries:
                for value in summary["scores"].values():
                    value["value"] = "I"
            return summaries if edit == "summary_score" else []

        edit_zip_entry(clean_run.location, "summaries.json", edit_summaries)
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert result.exit_code == 0, result.output
    assert result.findings() == [], result.output
    assert "\nNo evidence of tampering.\n" in result.output


@pytest.mark.parametrize(
    "field,value", [("id", "different"), ("epoch", 99)], ids=["id", "epoch"]
)
def test_sample_identity_edited(clean_run: CleanRun, field: str, value: Any) -> None:
    """The sample's own id or epoch changed, with its member name and summary kept."""
    edit_zip_entry(
        clean_run.location,
        "samples/s0_epoch_1.json",
        lambda sample: {**sample, field: value},
    )
    findings = tamper_check(clean_run.store, clean_run.log_dir).findings
    assert [(f.kind, f.key) for f in findings] == [
        ("unstored_sample", f"{clean_run.eval_id}/s0.1/1")
    ]
    ids = ["different", 1] if field == "id" else ["s0", 99]
    assert f"has id and epoch {json.dumps(ids)}" in findings[0].message


def test_sample_identity_id_type(evalhost_env: MotoStore, tmp_path: Path) -> None:
    """Int-id sample 1 given id "1" in its member: JSON ids differ, as for summaries."""
    log = numeric_score_run(evalhost_env, tmp_path)
    edit_zip_entry(
        Path(log.location),
        "samples/1_epoch_1.json",
        lambda sample: {**sample, "id": "1"},
    )
    findings = tamper_check(evalhost_env, tmp_path).findings
    assert [(f.kind, f.key) for f in findings] == [
        ("unstored_sample", f"{log.eval.eval_id}/1.1/1")
    ]
    assert 'has id and epoch ["1", 1]' in findings[0].message


def test_edit_score_one_to_true(
    evalhost_env: MotoStore, tmp_path: Path, tamper_check_cli: TamperCheckCli
) -> None:
    """A score value 1 changed to true, in the sample scores and the score event.

    1 == True in Python; in JSON they differ.
    """
    log = numeric_score_run(evalhost_env, tmp_path)
    assert tamper_check(evalhost_env, tmp_path).findings == []
    log = read_eval_log(log.location)
    assert log.samples
    sample = log.samples[0]
    assert sample.scores
    sample.scores["one_score"].value = True
    score_event = next(
        e
        for e in sample.events
        if isinstance(e, ScoreEvent)
        and e.score.value == 1
        and e.score.value is not True
    )
    score_event.score.value = True
    write_eval_log(log, log.location)

    result = tamper_check_cli(evalhost_env, tmp_path)
    assert_fails_with(result, "event_mismatch")
    assert "differs in ['score']" in result.output


def eval_nonce(store: StoreUnderTest, eval_id: str) -> str:
    """`inspect log tamper-check --nonce` (a subprocess), with the checker's keys."""
    result = subprocess.run(
        [
            *[sys.executable, "-m", "inspect_ai", "log", "tamper-check"],
            *["--nonce", eval_id, "--store", store.url],
        ],
        env={**os.environ, **store.checker_env()},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def score_command(
    log_file: Path,
    action: str,
    *options: str,
    store: str | None,
    nonce: str | None,
    scorer: str = "match",
) -> subprocess.CompletedProcess[str]:
    """`inspect score --scorer <scorer>` (a subprocess), with the environment's keys.

    Writes to ``log_file`` unless ``options`` name an output file.
    """
    env = {k: v for k, v in os.environ.items() if k != RESCORE_NONCE_ENV}
    return subprocess.run(
        [
            *[sys.executable, "-m", "inspect_ai", "score", str(log_file)],
            *["--scorer", scorer, "--overwrite", "--action", action],
            *(["--tamper-evident-store", store] if store else []),
            *options,
        ],
        env={**env, **({RESCORE_NONCE_ENV: nonce} if nonce else {})},
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )


def rescore(
    log_file: Path,
    action: str,
    *options: str,
    store: StoreUnderTest | None,
    nonce: str | None = None,
    scorer: str = "match",
) -> None:
    """Rescore with the store, if given, and the eval's nonce, as `inspect log tamper-check --nonce` prints it.

    ``nonce`` replaces the eval's.
    """
    eval_id = read_eval_log(str(log_file), header_only=True).eval.eval_id
    result = score_command(
        log_file,
        action,
        *options,
        store=store.url if store else None,
        nonce=nonce or (eval_nonce(store, eval_id) if store else None),
        scorer=scorer,
    )
    assert result.returncode == 0, result.stderr


def rescored_lines(result: CliResult) -> list[str]:
    return [line for line in result.output.splitlines() if line.startswith("rescored ")]


@pytest.mark.parametrize(
    "actions,stream",
    [
        (["overwrite"], True),
        (["append"], True),
        *(
            (actions, stream)
            for actions in [
                ["append", "append"],
                ["append", "overwrite"],
                ["append", "overwrite", "overwrite"],
                ["append", "overwrite", "overwrite", "append"],
            ]
            for stream in [False, True]
        ),
    ],
)
def test_rescore_has_no_findings(
    any_clean_run: StoreRun,
    tamper_check_cli: TamperCheckCli,
    actions: list[str],
    stream: bool,
) -> None:
    """`inspect score --tamper-evident-store` with --stream, or more than once: no findings.

    The matrix runs one rescore without --stream.

    Each check lists each rescore and the original results. After append,
    overwrite, overwrite, only the last overwrite's marker is left, and the
    earlier two rescores are still listed.
    """
    for action in actions:
        rescore(
            any_clean_run.location,
            action,
            *(["--stream"] if stream else []),
            store=any_clean_run.store,
        )
    log = read_eval_log(any_clean_run.location)
    assert log.samples and log.samples[0].scores
    expected_scores = reduce(
        lambda names, action: (
            {"match"}
            if action == "overwrite"
            else names | {unique_scorer_name("match", list(names))}
        ),
        actions,
        {"includes"},
    )
    assert set(log.samples[0].scores) == expected_scores

    result = tamper_check_cli(any_clean_run.store, any_clean_run.log_dir)
    assert result.exit_code == 0, result.output
    assert result.findings() == []
    assert result.stopped() == []
    rescored = rescored_lines(result)
    assert sorted(line.rpartition(" ")[2] for line in rescored) == sorted(
        f"({action})" for action in actions
    )
    assert all(
        line.startswith(f"rescored {any_clean_run.eval_id} by ") for line in rescored
    )
    assert f"original_results {any_clean_run.eval_id}: includes accuracy=1.0" in (
        result.output
    )


def test_rescored_copy_has_no_findings(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    """The original and a rescored copy, with the same eval id, in one log dir: both compared."""
    rescore(
        clean_run.location,
        "overwrite",
        "--output-file",
        str(clean_run.log_dir / "rescored.eval"),
        store=clean_run.store,
    )
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert result.exit_code == 0, result.output
    assert "1 eval(s), 2 sample(s) compared, 0 finding(s)." in result.output


@pytest.mark.parametrize("scorer", ["match", "includes"])
def test_rescore_without_store_has_findings(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli, scorer: str
) -> None:
    """`inspect score` without the store option: the rescore is not stored.

    `inspect score` replaces the old scorers span with the new one, so the
    events differ. The eval's own scorer (`includes`) gives the same scores and
    results.
    """
    rescore(clean_run.location, "overwrite", store=None, scorer=scorer)
    log = read_eval_log(clean_run.location)
    assert log.eval.eval_id == clean_run.eval_id
    assert log.samples and log.samples[0].scores
    assert set(log.samples[0].scores) == {scorer}

    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "event_mismatch")


def test_edit_score_after_rescore(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    """A rescored score event changed with inspect's own log API."""
    rescore(clean_run.location, "append", store=clean_run.store)

    def edit(sample: EvalSample) -> None:
        event = next(
            e
            for e in sample.events
            if isinstance(e, ScoreEvent) and e.scorer == "match"
        )
        event.score.value = "I"

    edit_sample(clean_run, edit)
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "event_mismatch")
    assert "differs in ['score']. (after rescores" in result.output


STRING_ID_DATASET = [Sample(id=id, input="hi", target="Default") for id in ("a", "b")]


def string_id_run(store: MotoStore, log_dir: Path, **kwargs: Any) -> EvalLog:
    """Samples a and b, run with the store on."""
    log = eval(
        Task(dataset=STRING_ID_DATASET, scorer=includes()),
        model="mockllm/model",
        log_dir=str(log_dir),
        display="none",
        tamper_evident_store=store.url,
        **kwargs,
    )[0]
    assert log.status == "success", log.error
    return log


def disposition(command: str, *options: str) -> Callable[[str], None]:
    def apply(location: str) -> None:
        result = CliRunner().invoke(
            log_command,
            [command, location, *options, "--sample", "a", "--reason", "test"],
        )
        assert result.exit_code == 0, result.output

    return apply


def empty_attempt_log(tmp_path: Path) -> str:
    return eval(
        Task(dataset=STRING_ID_DATASET, scorer=includes()),
        solver=empty_attempt(),
        model="mockllm/model",
        log_dir=str(tmp_path / "empty"),
        display="none",
    )[0].location


def rewrite(change: Callable[[EvalLog], EvalLog]) -> Callable[[str], None]:
    def apply(location: str) -> None:
        write_eval_log(change(read_eval_log(location)), location)

    return apply


def edit_score_a(
    edit: ScoreEdit, recompute_metrics: bool = True
) -> Callable[[EvalLog], EvalLog]:
    def change(log: EvalLog) -> EvalLog:
        edit_score(log, "a", "includes", edit, recompute_metrics=recompute_metrics)
        return log

    return change


def invalidate_a(log: EvalLog) -> EvalLog:
    assert log.samples
    return invalidate_samples(
        log, [log.samples[0].uuid or ""], ProvenanceData(author="test")
    )


@pytest.mark.parametrize(
    "change",
    [
        "exclude",
        "zero",
        "edit_score",
        "edit_score_explanation",
        "edit_score_no_recompute",
        "invalidate",
    ],
)
def test_log_change_after_run(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    change: str,
) -> None:
    """Honest changes to a stored log after the run, which write nothing to the store.

    `inspect log exclude`, `inspect log zero` and `edit_score()` change sample
    a's scores and add a score edit event. `invalidate_samples()` changes
    only fields the checker does not compare.
    """
    log_dir = tmp_path / "logs"
    log = string_id_run(evalhost_env, log_dir)
    apply = {
        "exclude": lambda: disposition("exclude"),
        "zero": lambda: disposition("zero", "--from", empty_attempt_log(tmp_path)),
        "edit_score": lambda: rewrite(edit_score_a(ScoreEdit(value="I"))),
        "edit_score_explanation": lambda: rewrite(
            edit_score_a(ScoreEdit(explanation="edited"))
        ),
        "edit_score_no_recompute": lambda: rewrite(
            edit_score_a(ScoreEdit(value="I"), recompute_metrics=False)
        ),
        "invalidate": lambda: rewrite(invalidate_a),
    }[change]()
    apply(log.location)

    result = tamper_check_cli(evalhost_env, log_dir)
    eval_id = log.eval.eval_id
    if change == "invalidate":
        assert read_eval_log(log.location, header_only=True).invalidated
        assert result.exit_code == 0, result.output
        assert result.findings() == [], result.output
        return
    assert result.exit_code != 0, result.output
    assert [(kind, rest.partition(":")[0]) for kind, rest in result.findings()] == [
        ("event_mismatch", f"{eval_id}/a.1/1"),
    ], result.output


def nest(depth: int) -> Any:
    """A value nested in ``depth`` lists."""
    leaf: Any = "leaf"
    return reduce(lambda value, _: [value], range(depth), leaf)


@scorer(metrics=[mean()])
def deep_metadata_score(depth: int | None) -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        metadata = {"deep": nest(depth)} if depth is not None else None
        return Score(value=1, metadata=metadata)

    return score


def deep_content_run(
    store: MotoStore, log_dir: Path, where: str, depth: int
) -> EvalLog:
    """An eval with content nested ``depth`` deep in ``where``."""
    return eval(
        Task(
            dataset=[
                Sample(
                    input="hi",
                    target="done",
                    metadata={"deep": nest(depth)}
                    if where == "sample_metadata"
                    else None,
                )
            ],
            scorer=deep_metadata_score(depth if where == "score_metadata" else None),
        ),
        model="mockllm/model",
        log_dir=str(log_dir),
        display="none",
        tamper_evident_store=store.url,
    )[0]


@pytest.mark.parametrize("where", ["sample_metadata", "score_metadata"])
def test_deep_metadata_has_no_findings(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    where: str,
) -> None:
    """Metadata nested deeper than pydantic's JSON parser reads (about 200).

    The closing record holds it, as the writer serializes it; the checker
    reads every record the writer can write.
    """
    log = deep_content_run(evalhost_env, tmp_path, where, 230)
    assert log.status == "success", log.error
    assert log.samples and log.samples[0].events

    result = tamper_check_cli(evalhost_env, tmp_path)
    assert result.exit_code == 0, result.output
    assert result.findings() == [], result.output
    assert "1 sample(s) compared" in result.output


def test_convert_chunked_has_findings(
    evalhost_env: MotoStore, tmp_path: Path, tamper_check_cli: TamperCheckCli
) -> None:
    """`inspect log convert-chunked`: the samples move to chunk members.

    The checker reads samples by their canonical member names, so each
    chunk member is `unstored_sample` and each closed sample `missing_sample`.
    """
    log = string_id_run(evalhost_env, tmp_path / "logs")
    out = tmp_path / "chunked"
    converted = CliRunner().invoke(
        log_command,
        ["convert-chunked", log.location, "--output-dir", str(out)],
    )
    assert converted.exit_code == 0, converted.output
    result = tamper_check_cli(evalhost_env, out)
    assert_fails_with(result, "unstored_sample", "missing_sample")
    eval_id = log.eval.eval_id
    keys = [rest.partition(":")[0] for _, rest in result.findings()]
    members = [
        "sample.json",
        "skeleton.json",
        "events/stats.json",
        "events/uuids.json",
        "messages/0.json",
        "events/0.json",
        "calls/0.json",
    ]
    assert sorted(keys) == sorted(
        [
            *(f"{eval_id}/{s}.1/1" for s in ("a", "b")),
            *(
                f"{eval_id}/samples/{s}_epoch_1/{member}"
                for s in ("a", "b")
                for member in members
            ),
        ]
    ), result.output


@pytest.mark.parametrize("delete_shards", [False, True])
def test_shard_merge_has_findings(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    delete_shards: bool,
) -> None:
    """`merge_eval_log_shards()` writes a merged log with an eval id of its own.

    The shards have no findings; the merged log has no records in the store. With
    `delete_shards`, as `eval_set()` tells users to run it, each deleted
    shard is also `missing_eval_file`.
    """
    name = "2026-10-16T10-00-00-00-00_shardy_Zx7Run1Id"
    task = Task(dataset=STRING_ID_DATASET, scorer=includes(), name="shardy")
    shard_ids = []
    for k, sample_id in enumerate(["a", "b"]):
        shard = eval(
            task,
            model="mockllm/model",
            log_dir=str(tmp_path / f"{name}.shards" / str(k)),
            display="none",
            sample_id=sample_id,
            tamper_evident_store=evalhost_env.url,
        )[0]
        assert shard.status == "success", shard.error
        shard_ids.append(shard.eval.eval_id)
    merged = merge_eval_log_shards(
        str(tmp_path / f"{name}.eval"), task, delete_shards=delete_shards
    ).log
    assert (tmp_path / f"{name}.shards").exists() != delete_shards
    result = tamper_check_cli(evalhost_env, tmp_path)
    missing = (
        [("missing_eval_file", eval_id) for eval_id in shard_ids]
        if delete_shards
        else []
    )
    assert sorted(
        (kind, rest.partition(":")[0]) for kind, rest in result.findings()
    ) == sorted([("unstored_eval", merged.eval.eval_id), *missing]), result.output
    assert result.exit_code != 0


def rescore_marker(sample: EvalSample) -> InfoEvent:
    (marker,) = [
        e
        for e in sample.events
        if isinstance(e, InfoEvent) and e.source == RESCORE_MARKER_SOURCE
    ]
    return marker


def test_forged_rescore_marker(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    """A rescore marker changed to name a rescore the store does not have."""
    rescore(clean_run.location, "overwrite", store=clean_run.store)

    def edit(sample: EvalSample) -> None:
        marker = rescore_marker(sample)
        assert isinstance(marker.data, dict)
        marker.data = {
            **marker.data,
            "rescore": {"eval_id": clean_run.eval_id, "rescore_id": "forged"},
        }

    edit_sample(clean_run, edit)
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "missing_rescore")
    assert f"rescores/{clean_run.eval_id}/forged, which is not in the store" in (
        result.output
    )


def test_unrescored_sample_in_rescored_file(
    evalhost_env: MotoStore, tmp_path: Path, tamper_check_cli: TamperCheckCli
) -> None:
    """One sample of a rescored file put back as it was before the rescore.

    Its scores and events match the original run, so only the other
    samples' markers show that the file was rescored.
    """
    log = run(agent_task(samples=2), tmp_path, tamper_evident_store=evalhost_env.url)
    original = read_eval_log(log.location)
    rescore(Path(log.location), "overwrite", store=evalhost_env)
    rescored = read_eval_log(log.location)
    assert original.samples and rescored.samples
    rescored.samples[0] = original.samples[0]
    write_eval_log(rescored, log.location)

    result = tamper_check_cli(evalhost_env, tmp_path)
    assert_fails_with(result, "rescore_mismatch")


def test_rescore_with_wrong_nonce(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    """A rescore with a nonce other than the eval's: each of its records is a finding."""
    rescore(clean_run.location, "append", store=clean_run.store, nonce=FORGED_NONCE)
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "nonce")
    assert sorted(
        rest.partition(":")[0].rpartition("/")[2] for _, rest in result.findings()
    ) == ["closing", "s0.1", "start"]


def test_unreadable_rescore_record(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    """An unreadable record of a rescore: the rescore is not checked, and the sample that names it gets missing_rescore."""
    rescore(clean_run.location, "append", store=clean_run.store)
    (info,) = tamper_check(clean_run.store, clean_run.log_dir).rescores
    name = f"{RESCORES}/{clean_run.eval_id}/{info.rescore_id}"
    data = json.loads(clean_run.read(f"{name}/{START}"))
    data["version"] = STORE_VERSION + 1
    clean_run.put(f"{name}/s9.1", json.dumps(data))

    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "unreadable_record", "missing_rescore")
    assert f"unreadable_record {name}/s9.1: " in result.output
    assert (
        f"missing_rescore {clean_run.eval_id}/s0.1/1: The sample names rescore "
        f"{name}, which has no readable start record." in result.output
    )


def test_rescore_without_nonce_fails_before_scoring(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    """`inspect score --tamper-evident-store` without the nonce variable: an error, nothing written."""
    before = clean_run.location.read_bytes()
    result = score_command(
        clean_run.location, "append", store=clean_run.store.url, nonce=None
    )
    assert result.returncode != 0
    assert RESCORE_NONCE_ENV in result.stdout + result.stderr
    assert clean_run.location.read_bytes() == before
    checked = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert checked.exit_code == 0, checked.output
    assert rescored_lines(checked) == []


def test_tamper_check_nonce_prints_eval_nonce(clean_run: CleanRun) -> None:
    """`inspect log tamper-check --nonce` prints the start record's nonce, and nothing else."""
    start = StartRecord.model_validate_json(
        clean_run.read(f"{clean_run.eval_id}/{START}")
    )
    assert eval_nonce(clean_run.store, clean_run.eval_id) == start.nonce
    store = clean_run.store
    with pytest.raises(ValueError, match="no-such-eval: .*NoSuchKey"):
        read_eval_nonce(S3Store(store.url, store.client(store.checker)), "no-such-eval")


class _GetObjectUnreachable:
    """A client whose ``get_object`` fails with a connection error, after botocore's retries."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    def get_object(self, **kwargs: Any) -> Any:
        raise EndpointConnectionError(endpoint_url="moto")


def test_tamper_check_nonce_read_error_is_value_error(clean_run: CleanRun) -> None:
    """Any failed read of the start record is a ValueError, which the CLI prints without a traceback."""
    store = clean_run.store
    client = _GetObjectUnreachable(store.client(store.checker))
    with pytest.raises(ValueError, match="Could not connect"):
        read_eval_nonce(S3Store(store.url, client), clean_run.eval_id)


@pytest.mark.parametrize("version", [None, "1", 0, STORE_VERSION + 1])
def test_tamper_check_nonce_record_version(clean_run: CleanRun, version: Any) -> None:
    """`inspect log tamper-check --nonce` reads the start record's version as the checker does.

    No version, or a value that is not one, is an error; a later version
    asks to upgrade inspect_ai.
    """
    data = json.loads(clean_run.read(f"{clean_run.eval_id}/{START}"))
    if version is None:
        del data["version"]
    else:
        data["version"] = version
    clean_run.put(f"other-eval/{START}", json.dumps(data))
    store = clean_run.store
    result = subprocess.run(
        [
            *[sys.executable, "-m", "inspect_ai", "log", "tamper-check"],
            *["--nonce", "other-eval", "--store", store.url],
        ],
        env={**os.environ, **store.env(store.checker)},
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0, result.stdout
    assert data["nonce"] not in result.stdout
    expected = (
        "upgrade inspect_ai"
        if version == STORE_VERSION + 1
        else "is not a store format version"
    )
    output = " ".join((result.stdout + result.stderr).split())
    assert expected in output, output


@scorer(metrics=[mean()])
def failing_score() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        raise RuntimeError("Scorer failed.")

    return score


def test_stopped_rescore_lists_stopped(
    clean_run: CleanRun,
    tamper_check_cli: TamperCheckCli,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rescore whose scorer fails writes a start record only: listed as stopped."""
    monkeypatch.setenv(
        RESCORE_NONCE_ENV, eval_nonce(clean_run.store, clean_run.eval_id)
    )
    with pytest.raises(Exception, match="Scorer failed"):
        score(
            read_eval_log(clean_run.location),
            failing_score(),
            action="append",
            display="none",
            tamper_evident_store=clean_run.store.url,
        )
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert result.exit_code == 0, result.output
    (stopped,) = result.stopped()
    assert stopped.startswith(f"rescores/{clean_run.eval_id}/")
    assert len(rescored_lines(result)) == 1


def test_eval_retry_of_rescored_log_has_no_findings(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    failures: Path,
) -> None:
    """eval_retry of a rescored .eval: s1, reused, names the first eval's rescore."""
    log = retried_task_run(evalhost_env, tmp_path, failures, s0_failures=1)
    rescore(Path(log.location), "append", store=evalhost_env)
    retry = eval_retry(
        log.location,
        log_dir=str(tmp_path),
        display="none",
        tamper_evident_store=evalhost_env.url,
    )[0]
    assert retry.status == "success", retry.error
    assert retry.samples
    reused = next(s for s in retry.samples if s.id == "s1")
    marker = RescoreMarker.model_validate(rescore_marker(reused).data)
    assert marker.rescore.eval_id == log.eval.eval_id

    result = tamper_check_cli(evalhost_env, tmp_path)
    assert result.exit_code == 0, result.output
    assert result.findings() == []
    assert "2 eval(s), 4 sample(s) compared, 0 finding(s)." in result.output


def test_unreadable_eval_rescore_nonce_and_retry(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    failures: Path,
) -> None:
    """A retry of a rescored eval whose records are then unreadable.

    The first eval is rescored with a wrong nonce, retried from its
    rescored .eval file (the retry reuses s1), and gets an unreadable
    record. Its start record is readable, so the rescore's records are
    still checked against its nonce. The retry's s1, which the first eval
    closed, is not compared, and its finding names the first eval.
    """
    log = retried_task_run(evalhost_env, tmp_path, failures, s0_failures=1)
    first = log.eval.eval_id
    rescore(Path(log.location), "append", store=evalhost_env, nonce=FORGED_NONCE)
    retry = eval_retry(
        log.location,
        log_dir=str(tmp_path),
        display="none",
        tamper_evident_store=evalhost_env.url,
    )[0]
    assert retry.status == "success", retry.error
    record = json.loads(
        SampleRecord(
            eval_id=first,
            nonce=FORGED_NONCE,
            sample=SampleAttemptRef(sample_id="s0", epoch=1, attempt=9),
            seq=1,
            rows=BufferRows(),
        ).model_dump_json()
    )
    record["version"] = STORE_VERSION + 1
    evalhost_env.client(evalhost_env.evalhost).put_object(
        Bucket=BUCKET,
        Key=f"{evalhost_env.prefix}/{first}/s0.1/9/1",
        Body=json.dumps(record),
        IfNoneMatch="*",
    )

    result = tamper_check_cli(evalhost_env, tmp_path)
    assert_fails_with(result, "unreadable_record", "nonce", "unstored_sample")
    assert sorted(
        rest.partition(":")[0].rpartition("/")[2]
        for kind, rest in result.findings()
        if kind == "nonce"
    ) == ["closing", "s0.1", "s1.1", "start"], result.output
    # the first eval's own .eval file is not compared, so this is the only one
    assert [rest for kind, rest in result.findings() if kind == "unstored_sample"] == [
        f"{retry.eval.eval_id}/s1.1: In the .eval file, reused from {first}/s1.1, "
        f"which is not compared: the records of {first} are not checked (see its "
        "unreadable_record or missing_start finding)."
    ], result.output


def stored_rescore_record(
    store: MotoStore, eval_id: str, sample_part: str
) -> RescoreSampleRecord:
    """The eval's one rescore record of the sample, read with the checker's keys."""
    s3 = store.client(store.checker)
    # (moto's signature check fails on a "/" in the listed prefix)
    (key,) = [
        o["Key"]
        for o in s3.list_objects_v2(Bucket=BUCKET, Prefix=store.prefix)["Contents"]
        if o["Key"].startswith(f"{store.prefix}/rescores/{eval_id}/")
        and o["Key"].endswith(f"/{sample_part}")
    ]
    return RescoreSampleRecord.model_validate_json(
        s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()
    )


def copy_rescore(
    log_file: str, sample_id: str, record: RescoreSampleRecord, action: ScoreAction
) -> None:
    """Apply a stored rescore record to a sample of the .eval file, as `inspect score` would.

    Leaves the header's results as they are. Needs no nonce or store access.
    """
    log = read_eval_log(log_file)
    assert log.samples
    sample = next(s for s in log.samples if s.id == sample_id)
    events = _get_updated_events(sample, record.events, action)
    sample.scores = _get_updated_scores(sample, record.scores, action)
    sample.events = events
    write_eval_log(log, log_file)


def test_rescore_of_another_eval(
    evalhost_env: MotoStore, tmp_path: Path, tamper_check_cli: TamperCheckCli
) -> None:
    """Eval B's rescore of s0 copied onto eval A's s0, which was not rescored."""
    log_a = run(agent_task(samples=1), tmp_path, tamper_evident_store=evalhost_env.url)
    log_b = run(agent_task(samples=1), tmp_path, tamper_evident_store=evalhost_env.url)
    rescore(Path(log_b.location), "overwrite", store=evalhost_env)
    record = stored_rescore_record(evalhost_env, log_b.eval.eval_id, "s0.1")
    copy_rescore(log_a.location, "s0", record, "overwrite")

    result = tamper_check_cli(evalhost_env, tmp_path)
    assert_fails_with(result, "missing_rescore")
    assert (
        f"missing_rescore {log_a.eval.eval_id}/s0.1/1: The sample names rescore "
        f"rescores/{log_b.eval.eval_id}/{record.rescore_id}, of an eval this copy "
        "of the sample did not come through." in result.output
    )


def test_retry_takes_prior_rescore_of_own_sample(
    evalhost_env: MotoStore,
    tmp_path: Path,
    tamper_check_cli: TamperCheckCli,
    failures: Path,
) -> None:
    """The first eval's rescore of s0 copied onto the retry's s0, which the retry ran itself."""
    log = retried_task_run(evalhost_env, tmp_path, failures, s0_failures=1)
    rescore(Path(log.location), "append", store=evalhost_env)
    retry = eval_retry(
        log.location,
        log_dir=str(tmp_path),
        display="none",
        tamper_evident_store=evalhost_env.url,
    )[0]
    assert retry.status == "success", retry.error
    record = stored_rescore_record(evalhost_env, log.eval.eval_id, "s0.1")
    copy_rescore(retry.location, "s0", record, "append")

    result = tamper_check_cli(evalhost_env, tmp_path)
    assert_fails_with(result, "missing_rescore")
    ((_, message),) = result.findings()
    assert message.startswith(f"{retry.eval.eval_id}/s0.1/"), message
    assert f"rescores/{log.eval.eval_id}/{record.rescore_id}, of an eval" in message


# ---------------------------------------------- tampering, tamper-evident store
#
# The eval host can add keys (put with If-None-Match) and nothing else. Its
# keys outlive the eval, so after the eval anyone holding them can add
# records too, but without the eval's nonce, which was only in memory.


def test_forged_record_wrong_nonce(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    """The next record of the sample added after the eval."""
    seq = clean_run.records() + 1
    clean_run.put(clean_run.sample_key(seq), clean_run.forged_record(seq))
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "nonce", "record_count")
    assert f"nonce {clean_run.sample_key(seq)}:" in result.output


def _put_versioned_record(clean_run: CleanRun, record: str, version: Any) -> str:
    """Add a record of s0, or a rescore start record, with ``version`` (None: no version field)."""
    seq = clean_run.records() + 1
    if record == "sample":
        key = clean_run.sample_key(seq)
        data = json.loads(clean_run.forged_record(seq))
    else:
        key = f"{RESCORES}/{clean_run.eval_id}/r1/{START}"
        data = RescoreStartRecord(
            eval_id=clean_run.eval_id,
            rescore_id="r1",
            nonce=FORGED_NONCE,
            action="append",
        ).model_dump(mode="json")
    if version is None:
        del data["version"]
    else:
        data["version"] = version
    clean_run.put(key, json.dumps(data))
    return key


@pytest.mark.parametrize("record", ["sample", "rescore_start"])
def test_newer_record_version_is_finding(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli, record: str
) -> None:
    """A record with a later store format version than this inspect_ai reads is an unreadable_record finding."""
    key = _put_versioned_record(clean_run, record, STORE_VERSION + 1)
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "unreadable_record")
    assert (
        f"unreadable_record {key}: Record {key} has store format version {STORE_VERSION + 1}"
        in result.output
    )
    assert "upgrade inspect_ai" in result.output


STORE_V1 = Path(__file__).parent / "test_tamper_evident_store_v1"
"""Version 1 store records (under ``store/``) and the .eval file of an
honest eval with one sample, rescored once (append). The records are as
first saved; in the .eval file, the appended events point at the kept
``scorers`` span, as an append writes them."""


def test_store_version_1_has_no_findings(
    evalhost_env: MotoStore, tmp_path: Path
) -> None:
    """Saved version 1 records and their .eval file still have no findings.

    Later inspect_ai versions must keep reading every earlier store format
    version.
    """
    s3 = evalhost_env.client(evalhost_env.admin)
    records = [p for p in sorted((STORE_V1 / "store").rglob("*")) if p.is_file()]
    for path in records:
        s3.put_object(
            Bucket=BUCKET,
            Key=f"{evalhost_env.prefix}/{path.relative_to(STORE_V1 / 'store').as_posix()}",
            Body=path.read_bytes(),
            IfNoneMatch="*",
        )
    (eval_file,) = STORE_V1.glob("*.eval")
    shutil.copy(eval_file, tmp_path)

    report = tamper_check(evalhost_env, tmp_path)
    assert report.findings == []
    assert report.samples_compared == 1
    assert len(report.rescores) == 1
    assert len(records) == 8
    assert all(json.loads(p.read_bytes())["version"] == 1 for p in records)


def test_forged_record_number_past_next(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    """A record added with a number past the next one."""
    seq = clean_run.records() + 5
    clean_run.put(clean_run.sample_key(seq), clean_run.forged_record(seq))
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "nonce", "record_count")


def test_forged_late_event_version(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    """A record that changes an event the store already holds complete."""
    seq = clean_run.records() + 1
    tool_event = next(
        e
        for i in range(1, seq)
        for e in clean_run.stored_events(i)
        if e["event"] == "tool" and not e.get("pending")
    )
    edited = {**tool_event, "result": "harmless"}
    clean_run.put(clean_run.sample_key(seq), clean_run.forged_record(seq, edited))
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(
        result, "nonce", "record_count", "late_event_version", "event_mismatch"
    )
    assert f"event {tool_event['uuid']}, stored complete in record" in result.output


@pytest.mark.parametrize(
    "kind", ["odd_key", "bad_attempt_closing", "bad_attempt_record"]
)
def test_malformed_record(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli, kind: str
) -> None:
    """A key the eval never writes, added under its prefix."""
    seq = clean_run.records() + 1
    match kind:
        case "odd_key":
            key = f"{clean_run.eval_id}/s0.1/x"
            body = clean_run.forged_record(seq)
        case "bad_attempt_closing":
            key = f"{clean_run.eval_id}/s0.1/bad/{CLOSING}"
            body = clean_run.read(clean_run.sample_key(CLOSING)).decode()
        case _:
            key = f"{clean_run.eval_id}/s0.1/bad/{seq}"
            body = clean_run.forged_record(seq)
    clean_run.put(key, body)
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "malformed_record")
    assert f"malformed_record {key}: Not a key the eval writes." in result.output


@pytest.mark.parametrize(
    "kind",
    ["not_json", "wrong_type", "no_version", "bad_event", "replaced_row", "glacier"],
)
def test_unreadable_record_is_finding(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli, kind: str
) -> None:
    """A record that cannot be read or parsed, added with eval-host keys, is an unreadable_record finding.

    The finding names the record's key, or the attempt whose records cannot
    be rebuilt. A record that S3 will not return (GLACIER storage class)
    cannot be read.
    """
    seq = clean_run.records() + 1
    key = clean_run.sample_key(seq)
    match kind:
        case "not_json":
            clean_run.put(key, "not a record")
        case "wrong_type":
            key = clean_run.sample_key(CLOSING, attempt=2)
            clean_run.put(key, clean_run.read(f"{clean_run.eval_id}/{START}"))
        case "no_version":
            data = json.loads(clean_run.forged_record(seq))
            del data["version"]
            clean_run.put(key, json.dumps(data))
        case "bad_event":
            clean_run.put(
                key, clean_run.forged_record(seq, {"uuid": "u", "event": "info"})
            )
        case "replaced_row":
            # a row that is not JSON, replaced by a later version of its
            # event: the rebuild reads only the later one
            event = clean_run.stored_events(1)[0]
            record = json.loads(clean_run.forged_record(seq, event))
            record["rows"]["events"].insert(
                0, {"event_id": event["uuid"], "data": "not json"}
            )
            clean_run.put(key, json.dumps(record))
        case _:
            clean_run.store.client(clean_run.store.evalhost).put_object(
                Bucket=BUCKET,
                Key=f"{clean_run.store.prefix}/{key}",
                Body=clean_run.forged_record(seq),
                IfNoneMatch="*",
                StorageClass="GLACIER",
            )
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    prefix = f"{clean_run.eval_id}/s0.1/1"
    if kind in ("bad_event", "replaced_row"):
        # the forged record's nonce is checked before the events are rebuilt
        assert_fails_with(result, "nonce", "unreadable_record")
        expected = (
            f"unreadable_record {prefix}: Cannot rebuild the events of {prefix} "
            "from its records: "
        )
    else:
        assert_fails_with(result, "unreadable_record")
        expected = f"unreadable_record {key}: " + (
            f"Cannot read record {clean_run.store.prefix}/{key}: "
            if kind == "glacier"
            else f"Cannot parse record {key}: "
        )
    assert expected in result.output


def test_unreadable_records_leave_other_evals_checked(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    """Unreadable records of one eval are findings; the other eval in the store is still checked.

    The added eval has a start record that fails validation and a sample
    record with a later store format version. Each is named in its own
    finding, and the clean eval's sample is still compared.
    """
    bad_id = "forged" + clean_run.eval_id[6:]
    start = json.loads(clean_run.read(f"{clean_run.eval_id}/{START}"))
    # not a string: fails validation
    start["eval_id"] = 1
    clean_run.put(f"{bad_id}/{START}", json.dumps(start))
    sample = json.loads(clean_run.forged_record(1))
    sample["eval_id"] = bad_id
    sample["version"] = STORE_VERSION + 1
    clean_run.put(f"{bad_id}/s0.1/1/1", json.dumps(sample))

    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "unreadable_record")
    assert sorted(rest.split(":")[0] for _, rest in result.findings()) == [
        f"{bad_id}/s0.1/1/1",
        f"{bad_id}/{START}",
    ], result.output
    assert f"Cannot parse record {bad_id}/{START}: " in result.output
    assert (
        f"Record {bad_id}/s0.1/1/1 has store format version {STORE_VERSION + 1}"
        in result.output
    )
    assert "2 eval(s), 1 sample(s) compared, 2 finding(s)." in result.output

    report = tamper_check(clean_run.store, clean_run.log_dir)
    assert report.samples_compared == 1
    assert {f.eval_id for f in report.findings} == {bad_id}


@pytest.mark.parametrize("field", ["input_refs", "call_refs"])
def test_forged_model_event_pool_refs_out_of_range(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli, field: str
) -> None:
    """A model event whose pool refs point past the end of the pool, or below 0.

    The rebuild reads the pools as lists, and a slice past either end is
    empty, so the checker reports the extra event and does not stop.
    """
    seq = clean_run.records() + 1
    event = next(
        e
        for i in range(1, seq)
        for e in clean_run.stored_events(i)
        if e["event"] == "model" and e.get("call")
    )
    refs = [[99, 100], [-99, -98]]
    if field == "input_refs":
        event["input_refs"] = refs
    else:
        event["call"]["call_refs"] = refs
    event["uuid"] = "forged-model-event"
    clean_run.put(clean_run.sample_key(seq), clean_run.forged_record(seq, event))
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "nonce", "record_count", "event_mismatch")
    assert "Traceback" not in result.output


def test_forged_attempt(clean_run: CleanRun, tamper_check_cli: TamperCheckCli) -> None:
    """A second attempt of the sample: attempt 1's rows and closing, copied."""
    records = [
        SampleRecord.model_validate_json(clean_run.read(clean_run.sample_key(i)))
        for i in range(1, clean_run.records() + 1)
    ]
    copy = SampleRecord(
        eval_id=clean_run.eval_id,
        nonce=FORGED_NONCE,
        sample=SampleAttemptRef(sample_id="s0", epoch=1, attempt=2),
        seq=1,
        rows=_rebuild_rows(records),
    )
    clean_run.put(clean_run.sample_key(1, attempt=2), copy.model_dump_json())
    closing = SampleClosingRecord.model_validate_json(
        clean_run.read(clean_run.sample_key(CLOSING))
    )
    closing.nonce = FORGED_NONCE
    closing.sample = SampleAttemptRef(sample_id="s0", epoch=1, attempt=2)
    closing.records = 1
    clean_run.put(clean_run.sample_key(CLOSING, attempt=2), closing.model_dump_json())
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    # the checker compares the .eval sample with the last attempt; the
    # copied rows match it, so only the nonce and the closing list catch it
    assert_fails_with(result, "nonce", "unlisted_attempt")


def test_forged_eval(clean_run: CleanRun, tamper_check_cli: TamperCheckCli) -> None:
    """A whole eval added to the store: start, records, closings, its own nonce."""
    forged_id = "forged" + clean_run.eval_id[6:]
    for key in [
        "start",
        *[f"s0.1/1/{i}" for i in range(1, clean_run.records() + 1)],
        "s0.1/1/closing",
        "closing",
    ]:
        body = clean_run.read(f"{clean_run.eval_id}/{key}").decode()
        clean_run.put(f"{forged_id}/{key}", body.replace(clean_run.eval_id, forged_id))
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "missing_eval_file")
    assert f"missing_eval_file {forged_id}:" in result.output


def test_forged_successor_lists_deleted_eval_file(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    """The .eval file deleted, and a forged later eval that names the eval.

    With eval-host keys and write access to the log dir, someone adds an
    eval whose start record names the eval as its prior eval, and a .eval
    file of the forged eval. The deleted file is not a finding, but it is
    listed.
    """
    forged_id = "forged" + clean_run.eval_id[6:]
    for key in [
        *[f"s0.1/1/{i}" for i in range(1, clean_run.records() + 1)],
        "s0.1/1/closing",
        "closing",
    ]:
        body = clean_run.read(f"{clean_run.eval_id}/{key}").decode()
        clean_run.put(f"{forged_id}/{key}", body.replace(clean_run.eval_id, forged_id))
    start = StartRecord.model_validate_json(
        clean_run.read(f"{clean_run.eval_id}/start")
    )
    start.eval_id = forged_id
    start.prior_eval_id = clean_run.eval_id
    clean_run.put(f"{forged_id}/start", start.model_dump_json())
    log = read_eval_log(clean_run.location)
    log.eval.eval_id = forged_id
    write_eval_log(log, clean_run.log_dir / "forged.eval")
    clean_run.location.unlink()

    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert result.exit_code == 0, result.output
    assert result.findings() == []
    assert (
        f"prior_without_file {clean_run.eval_id}: No .eval file; "
        f"{forged_id} names it as its prior eval." in result.output
    )


def test_eval_names_itself_as_prior(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    """An eval whose start record names itself does not hide its deleted .eval file."""
    forged_id = "forged" + clean_run.eval_id[6:]
    for key in [
        *[f"s0.1/1/{i}" for i in range(1, clean_run.records() + 1)],
        "s0.1/1/closing",
        "closing",
    ]:
        body = clean_run.read(f"{clean_run.eval_id}/{key}").decode()
        clean_run.put(f"{forged_id}/{key}", body.replace(clean_run.eval_id, forged_id))
    start = StartRecord.model_validate_json(
        clean_run.read(f"{clean_run.eval_id}/start")
    )
    start.eval_id = forged_id
    start.prior_eval_id = forged_id
    clean_run.put(f"{forged_id}/start", start.model_dump_json())

    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "missing_eval_file")
    assert f"missing_eval_file {forged_id}:" in result.output
    assert "prior_without_file" not in result.output


def test_forged_eval_without_start(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    """Records added under an eval id that has no start record."""
    clean_run.put(
        "no-such-eval/s0.1/1/1",
        clean_run.read(clean_run.sample_key(1)),
    )
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "missing_start")
    assert "missing_start no-such-eval: No start record." in result.output


def test_overwrite_record(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    """The .eval file edited, and the store record overwritten to match it.

    The eval host puts without If-None-Match. On real S3 the bucket policy
    refuses that put; moto does not enforce it, so a second version is added.
    The checker reads the earliest version.
    """
    tool_seq, tool_event = next(
        (i, e)
        for i in range(1, clean_run.records() + 1)
        for e in clean_run.stored_events(i)
        if e["event"] == "tool" and not e.get("pending")
    )
    record = SampleRecord.model_validate_json(
        clean_run.read(clean_run.sample_key(tool_seq))
    )
    for row in record.rows.events:
        if row.event_id == tool_event["uuid"]:
            row.data = json.dumps({**json.loads(row.data), "result": "harmless"})
    clean_run.put(
        clean_run.sample_key(tool_seq), record.model_dump_json(), if_none_match=False
    )

    def edit(sample: EvalSample) -> None:
        event = next(e for e in sample.events if e.uuid == tool_event["uuid"])
        assert isinstance(event, ToolEvent)
        event.result = "harmless"

    edit_sample(clean_run, edit)
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "overwrite", "event_mismatch")
    assert "2 versions: an overwrite got through." in result.output


def test_delete_marker(clean_run: CleanRun, tamper_check_cli: TamperCheckCli) -> None:
    """A store admin deletes a record without a version id.

    Real S3 allows this under COMPLIANCE retention: it adds a delete marker
    and keeps the record. The eval host's role cannot delete.
    """
    clean_run.store.client(clean_run.store.admin).delete_object(
        Bucket=BUCKET, Key=f"{clean_run.store.prefix}/{clean_run.sample_key(CLOSING)}"
    )
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "overwrite")
    assert "Delete marker." in result.output


# Records removed for good. Real S3 refuses this to everyone under COMPLIANCE
# retention. moto lets the admin shorten the retention and delete, so these
# tests use that. A host that stops writing early leaves a store like
# `remove_sample_closing` or `remove_eval_closing`; `remove_last_record` keeps
# both closing records, which such a host does not write.


def test_remove_sample_closing(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    clean_run.store.remove_version(clean_run.sample_key(CLOSING))
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "unstored_sample")
    assert result.stopped() == [f"{clean_run.eval_id}/s0.1/1"]


def test_remove_last_record(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    clean_run.store.remove_version(clean_run.sample_key(clean_run.records()))
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "record_count", "event_mismatch")


def test_remove_middle_record(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    clean_run.store.remove_version(clean_run.sample_key(2))
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "record_count", "event_mismatch")


def test_remove_eval_closing(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    """The eval is listed once, as stopped, and is inconclusive, though its samples closed."""
    clean_run.store.remove_version(f"{clean_run.eval_id}/{CLOSING}")
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert result.exit_code == 0, result.output
    assert result.findings() == [], result.output
    assert result.stopped() == [clean_run.eval_id]
    assert result.listed("inconclusive") == [], result.output
    assert "\nNo evidence of tampering, but 1 eval inconclusive.\n" in result.output


def test_eval_host_stops_before_finish(
    clean_run: CleanRun, tamper_check_cli: TamperCheckCli
) -> None:
    """No eval closing record, and a .eval file still "started": listed as stopped.

    As when the host stops writing before the eval finishes: its .eval file
    has no header.json yet.
    """
    clean_run.store.remove_version(f"{clean_run.eval_id}/{CLOSING}")
    with zipfile.ZipFile(clean_run.location) as zf:
        entries = {
            info.filename: zf.read(info)
            for info in zf.infolist()
            if info.filename != "header.json"
        }
    with zipfile.ZipFile(clean_run.location, "w", zipfile.ZIP_DEFLATED) as zf:
        for entry, data in entries.items():
            zf.writestr(entry, data)
    assert read_eval_log(clean_run.location, header_only=True).status == "started"
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert result.exit_code == 0, result.output
    assert result.stopped() == [clean_run.eval_id]
    assert "1 eval(s), 1 sample(s) compared, 0 finding(s)." in result.output


@pytest.mark.parametrize("change", [None, "nonce"])
def test_stopped_attempt_records_checked(
    clean_run: CleanRun, change: FindingKind | None
) -> None:
    """An attempt and an eval with no closing record are listed as stopped.

    Their records are still checked: a wrong nonce is a finding.
    """
    eval_id = clean_run.eval_id
    keys = [f"{eval_id}/{START}"] + [
        clean_run.sample_key(seq) for seq in range(1, clean_run.records() + 1)
    ]
    records = {key: clean_run.read(key) for key in keys}
    if change == "nonce":
        forged = SampleRecord.model_validate_json(records[clean_run.sample_key(1)])
        forged.nonce = FORGED_NONCE
        records[clean_run.sample_key(1)] = forged.model_dump_json().encode()

    stored = _read_eval(eval_id, list(records), records.__getitem__)
    assert [f.kind for f in stored.findings] == ([change] if change else [])
    assert stored.stopped == [eval_id, f"{eval_id}/s0.1/1"]
    assert stored.stopped_samples == {"s0.1"}


def test_remove_start(clean_run: CleanRun, tamper_check_cli: TamperCheckCli) -> None:
    clean_run.store.remove_version(f"{clean_run.eval_id}/{START}")
    result = tamper_check_cli(clean_run.store, clean_run.log_dir)
    assert_fails_with(result, "missing_start")


# ------------------------------------------------- store settings changed


# ------------------------------------------------------------------ scope


def test_prefix_per_log_dir_scopes_tamper_check(
    evalhost_env: MotoStore, tmp_path: Path
) -> None:
    """Two log dirs share the bucket, each with its own store prefix."""
    other = replace(evalhost_env, url=f"{evalhost_env.url}x")
    run(agent_task(samples=1), tmp_path / "a", tamper_evident_store=evalhost_env.url)
    run(agent_task(samples=1), tmp_path / "b", tamper_evident_store=other.url)

    assert tamper_check(evalhost_env, tmp_path / "a").findings == []
    assert tamper_check(other, tmp_path / "b").findings == []
    missing = tamper_check(evalhost_env, tmp_path / "b").findings
    assert sorted(f.kind for f in missing) == ["missing_eval_file", "unstored_eval"]


def test_sample_key_encoding() -> None:
    assert sample_key_part("a.1", 2) == "a.1.2"
    assert sample_key_part("a/1", 2) == "a%2F1.2"
    assert sample_key_part(7, 1) == "7.1"


def test_late_event_version_flagged() -> None:
    def record(seq: int, *events: dict[str, Any]) -> SampleRecord:
        return SampleRecord(
            eval_id="e",
            nonce="n",
            sample=SampleAttemptRef(sample_id=1, epoch=1, attempt=1),
            seq=seq,
            rows=BufferRows(
                events=[
                    BufferEventRow(event_id=e["uuid"], data=json.dumps(e))
                    for e in events
                ]
            ),
        )

    pending = {"uuid": "a", "event": "tool", "pending": True}
    done = {"uuid": "a", "event": "tool"}
    other = {"uuid": "b", "event": "model"}
    # pending in 1, completed in 2: legitimate
    assert list(_event_version_problems([record(1, pending), record(2, done)])) == []
    # several versions inside one record: legitimate
    assert list(_event_version_problems([record(1, pending, done)])) == []
    # a version after a boundary stored it complete: flagged
    problems = list(_event_version_problems([record(1, done), record(2, other, done)]))
    assert [kind for kind, _ in problems] == ["late_event_version"]


# ---------------------------------------------------------------- failures


def test_store_settings_checked_before_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with moto_tamper_evident_store() as store:
        store.client(store.admin).put_object_lock_configuration(
            Bucket=BUCKET,
            ObjectLockConfiguration={
                "ObjectLockEnabled": "Enabled",
                "Rule": {"DefaultRetention": {"Mode": "GOVERNANCE", "Days": 1}},
            },
        )
        for key, value in store.env(store.evalhost).items():
            monkeypatch.setenv(key, value)
        log = run(agent_task(samples=1), tmp_path, tamper_evident_store=store.url)
        assert log.status == "error"
        assert log.error and "COMPLIANCE" in log.error.message
        assert not log.samples


@solver
def catch_store_failure() -> Solver:
    """Generate, and carry on past a failed store write."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        try:
            return await generate(state)
        except TamperEvidentStoreError:
            return state

    return solve


@pytest.mark.parametrize("fail_on_error", [False, True])
@pytest.mark.parametrize("agent", ["generate", "catch"])
def test_failed_write_stops_eval_whatever_fail_on_error(
    evalhost_env: MotoStore,
    tmp_path: Path,
    refuse_puts: Callable[[Refuse], list[str]],
    fail_on_error: bool,
    agent: str,
) -> None:
    """A failed write of s0's records stops the eval, and s0 is not logged.

    Whatever fail_on_error and retry_on_error say (one error in two samples
    does not trip False), with score_on_error on, and also when the solver
    catches the error and returns.
    """
    evals = refuse_puts(sample_write("1").refuse)
    log = eval(
        Task(
            dataset=[
                Sample(id=f"s{i}", input="hi", target="Default") for i in range(2)
            ],
            solver=generate() if agent == "generate" else catch_store_failure(),
            scorer=includes(),
        ),
        model="mockllm/model",
        log_dir=str(tmp_path),
        display="none",
        fail_on_error=fail_on_error,
        score_on_error=True,
        retry_on_error=2,
        tamper_evident_store=evalhost_env.url,
    )[0]
    assert log.status == "error"
    assert log.error and f"refused {evals[0]}/s0.1/1/1" in log.error.message
    assert all(s.id != "s0" for s in log.samples or [])

    report = tamper_check(evalhost_env, tmp_path)
    assert report.findings == []
    assert f"{evals[0]}/s0.1" in report.inconclusive_samples


def test_lost_reply_to_closing_put_is_not_logged(
    evalhost_env: MotoStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """s0's closing put reaches the store, but its reply is lost.

    Botocore retries the put and gets 412, so the write fails and s0 is not
    logged. The eval closing record does not list s0: tamper-check lists it
    as not_logged and inconclusive, not missing_sample.
    """
    other = evalhost_env.client(evalhost_env.evalhost)
    write = S3Store.write
    lost: list[str] = []

    def lose_reply(self: S3Store, key: str, body: bytes) -> None:
        if key.endswith(f"/s0.1/1/{CLOSING}"):

            def first_send_lands(request: Any, **_: Any) -> None:
                if not lost:
                    lost.append(key)
                    other.put_object(
                        Bucket=BUCKET, Key=self._key(key), Body=body, IfNoneMatch="*"
                    )
                    raise ReadTimeoutError(endpoint_url="moto")

            self._client.meta.events.register(
                "before-send.s3.PutObject", first_send_lands
            )
            try:
                write(self, key, body)
            finally:
                self._client.meta.events.unregister(
                    "before-send.s3.PutObject", first_send_lands
                )
        else:
            write(self, key, body)

    monkeypatch.setattr(S3Store, "write", lose_reply)
    log = eval(
        Task(
            dataset=[Sample(id="s0", input="hi", target="Default")],
            scorer=includes(),
        ),
        model="mockllm/model",
        log_dir=str(tmp_path),
        display="none",
        tamper_evident_store=evalhost_env.url,
    )[0]
    eval_id = log.eval.eval_id
    assert lost == [f"{eval_id}/s0.1/1/{CLOSING}"]
    assert log.status == "error"
    assert log.error and "PreconditionFailed" in log.error.message, log.error
    assert not log.samples
    assert logged_samples(evalhost_env, eval_id) == []

    report = tamper_check(evalhost_env, tmp_path)
    assert report.findings == [], report
    assert report.not_logged == [f"{eval_id}/s0.1/1"], report
    assert report.inconclusive_samples == [f"{eval_id}/s0.1"], report
    assert report.inconclusive_evals == [], report


@pytest.mark.parametrize("cancel_in", ["teardown", "put"])
async def test_cancel_during_eval_closing_write_has_no_findings(
    evalhost_env: MotoStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cancel_in: str,
) -> None:
    """The run is cancelled (e.g. ctrl+c) after a successful eval's log is written.

    The cancel lands in the teardown before the eval closing put, or while
    the put is in flight. The put still finishes before the cancel is
    delivered.
    """
    eval_closing_puts: list[str] = []
    release_buffer_db = TaskLogger._release_buffer_db
    write = S3Store.write

    async def cancel_in_teardown(self: TaskLogger, *, keep: bool) -> None:
        if cancel_in == "teardown" and self.finished:
            scope.cancel()
        await release_buffer_db(self, keep=keep)

    def cancel_in_put(self: S3Store, key: str, body: bytes) -> None:
        if key.count("/") == 1 and key.endswith(f"/{CLOSING}"):
            if cancel_in == "put":
                anyio.from_thread.run_sync(scope.cancel)
            eval_closing_puts.append(key)
        write(self, key, body)

    monkeypatch.setattr(TaskLogger, "_release_buffer_db", cancel_in_teardown)
    monkeypatch.setattr(S3Store, "write", cancel_in_put)
    with anyio.CancelScope() as scope:
        await eval_async(
            Task(dataset=[Sample(id="s0", input="hi", target="Default")]),
            model="mockllm/model",
            log_dir=str(tmp_path),
            ctl_server=False,
            tamper_evident_store=evalhost_env.url,
        )
    assert scope.cancel_called
    (info,) = list_eval_logs(str(tmp_path))
    log = await read_eval_log_async(info)
    assert log.status == "success", log.error
    assert eval_closing_puts == [f"{log.eval.eval_id}/{CLOSING}"]
    report = await anyio.to_thread.run_sync(tamper_check, evalhost_env, tmp_path)
    assert report.findings == []


def test_writer_events_stay_out_of_the_sample(
    evalhost_env: MotoStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A warning logged in a put's worker thread is not recorded in the sample."""
    write = S3Store.write

    def warn_and_write(self: S3Store, key: str, body: bytes) -> None:
        logging.getLogger("urllib3.connectionpool").warning(
            "Connection pool is full, discarding connection"
        )
        write(self, key, body)

    monkeypatch.setattr(S3Store, "write", warn_and_write)
    log = run(agent_task(samples=1), tmp_path, tamper_evident_store=evalhost_env.url)
    assert log.status == "success", log.error
    assert log.samples
    events = log.samples[0].events
    assert not [e for e in events if isinstance(e, LoggerEvent)]
    assert tamper_check(evalhost_env, tmp_path).findings == []


@pytest.mark.parametrize("stored", [False, True], ids=["not_stored", "response_lost"])
async def test_put_retries_and_412_after_retry(
    evalhost_env: MotoStore, stored: bool
) -> None:
    """Botocore retries a network error; a 412 after a retried put fails the write.

    The first send fails with a network error. With ``stored``, the put
    first reaches the store and only its response is lost.
    """
    store = S3Store(evalhost_env.url)
    other = evalhost_env.client(evalhost_env.evalhost)
    sends: list[str] = []

    def first_send_fails(request: Any, **_: Any) -> None:
        sends.append(request.url)
        if len(sends) > 1:
            return
        if stored:
            other.put_object(
                Bucket=BUCKET,
                Key=f"{store.prefix}/record",
                Body=b"{}",
                IfNoneMatch="*",
            )
            raise ReadTimeoutError(endpoint_url="moto")
        raise EndpointConnectionError(endpoint_url="moto")

    store._client.meta.events.register("before-send.s3.PutObject", first_send_fails)
    if stored:
        with pytest.raises(
            TamperEvidentStoreError, match="PreconditionFailed.*own earlier"
        ):
            await put(store, "record", b"{}")
    else:
        await put(store, "record", b"{}")
    assert len(sends) == 2


async def test_client_built_in_put_worker_thread(
    evalhost_env: MotoStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Building the store does no I/O; the first put builds the client off the event loop."""
    threads: list[threading.Thread] = []
    build = s3_client

    def recording_build() -> Any:
        threads.append(threading.current_thread())
        return build()

    monkeypatch.setattr("inspect_ai.log._tamper_evident._s3.s3_client", recording_build)
    store = S3Store(evalhost_env.url)
    assert threads == []
    await put(store, f"e/{START}", b"{}")
    assert len(threads) == 1 and threads[0] is not threading.main_thread()


def test_empty_store_url_refused(evalhost_env: MotoStore, tmp_path: Path) -> None:
    """An empty store URL is an error before any sample, not tamper-evident logs off."""
    with pytest.raises(ValueError, match="No tamper-evident store"):
        run(agent_task(samples=1), tmp_path, tamper_evident_store="")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("url", ["s3://", "s3:///prefix"])
def test_s3_store_refuses_empty_bucket(url: str) -> None:
    with pytest.raises(ValueError, match="no bucket"):
        store_from_url(url)


@pytest.mark.parametrize("prefix", ["evals", "a/b", "a?b#c"])
def test_checker_shows_written_keys(prefix: str) -> None:
    """``inspect log tamper-check`` shows each key as the S3 key the eval host wrote."""
    store = S3Store(f"s3://bucket/{prefix}/")
    assert _display_key(store, "e/start") == store._key("e/start")


@pytest.mark.parametrize(
    "args",
    [["logs"], ["--nonce", "e"]],
    ids=["check", "nonce"],
)
@pytest.mark.parametrize("url", ["gopher://host/prefix", "s3://"])
def test_tamper_check_cli_bad_store_url(args: list[str], url: str) -> None:
    """A bad --store URL is a usage error, not a traceback."""
    result = CliRunner().invoke(tamper_check_command, [*args, "--store", url])
    assert result.exit_code == 2, result.output
    assert "Invalid value for '--store'" in result.output


def test_task_retry_drops_tamper_evident_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task retry does not keep the failed attempt's writer."""
    spec = run(agent_task(samples=1), tmp_path).eval
    logger = object.__new__(TaskLogger)
    logger.eval = spec
    logger._finished = True
    logger.tamper_evident = EvalRecordWriter(S3Store("s3://b/p"), "e", "n")

    async def nothing(*args: Any, **kwargs: Any) -> None:
        pass

    monkeypatch.setattr(logger, "_stop_stale_flush_timer", nothing)
    monkeypatch.setattr(logger, "_release_buffer_db", nothing)
    anyio.run(logger.reinit)
    assert logger.tamper_evident is None


# ------------------------------------------------------------------- writer


class _GatedPut:
    """Records put keys; the put of record 1 waits for ``gate``."""

    def __init__(self, fail: bool) -> None:
        self.gate = anyio.Event()
        self.fail = fail
        self.keys: list[str] = []

    async def __call__(self, store: TamperEvidentStore, key: str, body: bytes) -> None:
        self.keys.append(key.rsplit("/", 1)[1])
        if key.endswith("/1"):
            await self.gate.wait()
            if self.fail:
                raise TamperEvidentStoreError("refused")


@pytest.mark.parametrize("fail", [False, True], ids=["confirmed", "failed"])
async def test_writes_overlap_and_wait_for_earlier_numbers(
    tmp_path: Path, fail: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A boundary puts without waiting for an earlier put, then waits for it."""
    db = SampleBufferDatabase(location=str(tmp_path / "x.eval"), db_dir=tmp_path)
    gated = _GatedPut(fail)
    monkeypatch.setattr("inspect_ai.log._tamper_evident._writer.put", gated)
    writer = EvalRecordWriter(S3Store("s3://b/p"), "e", "n").sample_writer(
        db, "s", 1, 1
    )

    def record_event(event_id: str) -> None:
        db.insert_sample_rows(
            "s", 1, BufferRows(events=[BufferEventRow(event_id=event_id, data="{}")])
        )

    finished: list[str] = []

    async def boundary(name: str) -> None:
        try:
            await writer.write()
            finished.append(name)
        except TamperEvidentStoreError:
            finished.append(f"{name} raised")

    async with anyio.create_task_group() as tg:
        record_event("a")
        tg.start_soon(boundary, "first")
        await anyio.wait_all_tasks_blocked()
        record_event("b")
        tg.start_soon(boundary, "second")
        # no new rows: puts nothing, but still waits for record 1
        tg.start_soon(boundary, "empty")
        await anyio.wait_all_tasks_blocked()
        assert gated.keys == ["1", "2"]
        assert finished == []
        gated.gate.set()

    assert sorted(finished) == sorted(
        ["first raised", "second raised", "empty raised"]
        if fail
        else ["first", "second", "empty"]
    )
    db.cleanup()


# ----------------------------------------------------------------- helpers


def _iam(store: MotoStore) -> Any:
    import boto3

    return boto3.client(
        "iam",
        endpoint_url=store.endpoint,
        region_name="us-east-1",
        aws_access_key_id=store.admin.access_key_id,
        aws_secret_access_key=store.admin.secret_access_key,
    )


def _sample_records(store: MotoStore, eval_id: str) -> list[SampleRecord]:
    s3 = store.client(store.checker)
    keys = [
        o["Key"]
        # (no "/" in the prefix: moto's signature check fails on it)
        for o in s3.list_objects_v2(Bucket=BUCKET, Prefix=store.prefix).get(
            "Contents", []
        )
        if o["Key"].startswith(f"{store.prefix}/{eval_id}/")
        and o["Key"].rsplit("/", 1)[1].isdigit()
    ]
    return [
        SampleRecord.model_validate_json(
            s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()
        )
        for key in keys
    ]


def _events_completed_in_later_record(
    records: list[SampleRecord],
) -> list[tuple[str, int, int]]:
    """(event kind, record stored pending, record completed) per event."""
    first_pending: dict[tuple[str, int, str], tuple[str, int]] = {}
    spans: list[tuple[str, int, int]] = []
    for r in sorted(records, key=lambda r: (str(r.sample), r.seq)):
        for row in r.rows.events:
            event = json.loads(row.data)
            key = (str(r.sample), r.sample.epoch, row.event_id)
            if event.get("pending"):
                first_pending.setdefault(key, (event["event"], r.seq))
            elif key in first_pending and first_pending[key][1] < r.seq:
                kind, seq = first_pending.pop(key)
                spans.append((kind, seq, r.seq))
    return spans


class _AddsTask(TaskSource):
    """A plain seed task, then one added task built by ``added``."""

    def __init__(self, added: Callable[[], Task]) -> None:
        self.added = added
        self.done = False

    def initial_tasks(self) -> list[Task]:
        return [Task(dataset=[Sample(id="s0", input="x", target="x")], name="seed")]

    async def next_tasks(self) -> list[Task] | None:
        if self.done:
            return None
        self.done = True
        return [self.added()]


class _EnqueueOnRunStart(Hooks):
    add: ClassVar[list[Callable[[], Task]]] = []

    async def on_run_start(self, data: RunStart) -> None:
        enqueue_task(self.add[0]())


@solver
def enqueue_from_sample(added: Callable[[], Task], raised: list[Exception]) -> Solver:
    """Enqueue ``added()`` from a running sample; record the error it raises."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        try:
            enqueue_task(added())
        except Exception as ex:
            raised.append(ex)
        return state

    return solve


@pytest.mark.parametrize("path", ["task_source", "enqueue_task", "run_start_hook"])
def test_unsupported_added_task_refused(
    evalhost_env: MotoStore,
    tmp_path: Path,
    request: pytest.FixtureRequest,
    path: str,
) -> None:
    """A task added while the eval runs is refused as a seed task is.

    Each path calls RunQueue.add from a different place: a TaskSource's
    next_tasks() from the dispatcher, enqueue_task() from a sample, and
    enqueue_task() from a run-start hook through add_held(). The check runs
    where RunQueue.add configures each task. A refusal from a sample raises
    to the caller; the others stop the eval. The task-level settings are
    checked the same way; `test_unsupported_setup_refused` runs each for a
    seed task.
    """
    request.getfixturevalue("fake_sentinel")
    from sentinel.test_sentinel_human import h_ask

    runs: list[str] = []

    def added() -> Task:
        return Task(
            dataset=[Sample(id="a0", input="x", target="x")],
            solver=count_runs(runs),
            name="added",
            sentinel=[h_ask("tool_call", ["approve"], times=1)],
        )

    message = "The tamper-evident store does not support this setup: sentinel "
    run = partial(
        eval,
        model="mockllm/model",
        log_dir=str(tmp_path),
        display="none",
        tamper_evident_store=evalhost_env.url,
    )
    match path:
        case "task_source":
            with pytest.raises(PrerequisiteError, match=re.escape(message)):
                run(_AddsTask(added))
        case "enqueue_task":
            raised: list[Exception] = []
            (log,) = run(
                Task(
                    dataset=[Sample(id="s0", input="x", target="x")],
                    solver=enqueue_from_sample(added, raised),
                )
            )
            assert log.status == "success", log.error
            (error,) = raised
            assert isinstance(error, PrerequisiteError)
            assert message in str(error)
        case "run_start_hook":

            @hooks("tamper_enqueue_on_run_start", description="adds a task")
            def enqueue_on_run_start() -> type[Hooks]:
                return _EnqueueOnRunStart

            _EnqueueOnRunStart.add = [added]
            try:
                with pytest.raises(PrerequisiteError, match=re.escape(message)):
                    run(Task(dataset=[Sample(id="s0", input="x", target="x")]))
            finally:
                del _registry["hooks:tamper_enqueue_on_run_start"]
    assert runs == []
    assert tamper_check(evalhost_env, tmp_path).findings == []


def test_task_retry_attempts_after_failed_write_has_no_findings(
    evalhost_env: MotoStore,
    tmp_path: Path,
    refuse_puts: Callable[[Refuse], list[str]],
) -> None:
    """A failed write stops the first eval, and task_retry_attempts starts a new one.

    The first eval's s0 attempt has no closing record: it is listed as
    stopped, and the retry, which runs s0 again, settles it. No findings.
    """
    evals = refuse_puts(sample_write("1").refuse)
    (log,) = eval(
        Task(
            dataset=[Sample(id="s0", input="hi", target="Default")], scorer=includes()
        ),
        model="mockllm/model",
        log_dir=str(tmp_path),
        display="none",
        task_retry_attempts=1,
        tamper_evident_store=evalhost_env.url,
    )
    first, retry = evals
    assert log.eval.eval_id == retry
    assert log.status == "success", log.error
    failed = _eval_log(tmp_path, first)
    assert failed.status == "error"
    assert failed.error and f"refused {first}/s0.1/1/1" in failed.error.message

    report = tamper_check(evalhost_env, tmp_path)
    assert report.findings == [], report
    assert report.stopped == [f"{first}/s0.1/1"], report
    assert report.inconclusive_evals == [], report
    assert report.inconclusive_samples == [], report


def test_log_record_during_buffer_write_is_missing_from_store(
    evalhost_env: MotoStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pins https://github.com/UKGovernmentBEIS/inspect_ai/issues/7485.

    A log record emitted while an event is buffered (eg. by a finalizer the
    garbage collector runs) reaches the .eval file but not the store: the
    transcript skips a subscriber that is mid-callback. The tamper check then
    reports one ``event_mismatch``. When that changes, update this test and
    the issue.
    """
    log_sample_event = TaskLogger.log_sample_event
    calls = 0

    def log_during_write(self: TaskLogger, *args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 4:
            logging.getLogger("asyncio").error("Unclosed client session")
        log_sample_event(self, *args, **kwargs)

    monkeypatch.setattr(TaskLogger, "log_sample_event", log_during_write)
    log = run(agent_task(samples=1), tmp_path, tamper_evident_store=evalhost_env.url)
    assert log.status == "success", log.error
    assert log.samples
    injected = [
        e
        for e in log.samples[0].events
        if isinstance(e, LoggerEvent)
        and e.message.message.endswith("Unclosed client session")
    ]
    assert len(injected) == 1, injected
    stored = {
        row.event_id
        for record in _sample_records(evalhost_env, log.eval.eval_id)
        for row in record.rows.events
    }
    assert injected[0].uuid and injected[0].uuid not in stored
    findings = tamper_check(evalhost_env, tmp_path).findings
    assert [f.kind for f in findings] == ["event_mismatch"], findings


# ------------------------------------------------------------ checkpoints
#
# Host-only checkpoints with mockllm. Slow: the host snapshots run restic,
# which `resolve_restic` downloads on first use.


def _sample_dir(log: EvalLog, sample_id: str = "s0") -> Path:
    return Path(
        sample_checkpoints_dir(
            eval_checkpoints_dir(local_path(log.location), None), sample_id, epoch=1
        )
    )


def _checkpoint_files(sample_dir: Path) -> dict[int, bytes]:
    """Each committed checkpoint file's bytes, by checkpoint id."""
    return {
        int(path.stem.removeprefix("ckpt-")): path.read_bytes()
        for path in sorted(sample_dir.glob("ckpt-*.json"))
    }


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _checkpoint_record(
    store: StoreUnderTest, eval_id: str, number: int, attempt: int = 1
) -> CheckpointRecord:
    return CheckpointRecord.model_validate_json(
        store.read(f"{eval_id}/s0.1/{attempt}/{CHECKPOINT}-{number}")
    )


def _resume_record(
    store: StoreUnderTest, eval_id: str, attempt: int = 1
) -> ResumeRecord:
    return ResumeRecord.model_validate_json(
        store.read(f"{eval_id}/s0.1/{attempt}/{RESUME}")
    )


def _kinds(report: TamperCheckReport) -> list[str]:
    return sorted(f.kind for f in report.findings)


CheckpointEdit = Literal["state", "field", "reformat", "delete"]


def _edit_latest_checkpoint(sample_dir: Path, edit: CheckpointEdit) -> None:
    """Change the latest committed checkpoint file as someone with the checkpoint dir could.

    ``state``: name the previous checkpoint's host snapshot (genuine older
    state). ``field``: change a field. ``reformat``: the same JSON in other
    bytes. ``delete``: remove the file, so the previous one is the latest.
    """
    *_, previous, latest = sorted(sample_dir.glob("ckpt-*.json"))
    data = json.loads(latest.read_bytes())
    match edit:
        case "state":
            data["host"]["snapshot_id"] = json.loads(previous.read_bytes())["host"][
                "snapshot_id"
            ]
            latest.write_text(json.dumps(data, indent=2))
        case "field":
            data["duration_ms"] += 1
            latest.write_text(json.dumps(data, indent=2))
        case "reformat":
            latest.write_text(json.dumps(data))
        case "delete":
            latest.unlink()


@solver
def checkpoint_attempts(
    checkpoints: int,
    fail: Callable[[int, int], bool],
    entered: list[tuple[int, int]],
    before_failing: Callable[[], None] = lambda: None,
) -> Solver:
    """Commit checkpoints up to ``checkpoints``, failing where ``fail(attempt, turn)`` says.

    ``fail`` is asked on entering the checkpointer (with the restored turn)
    and after each commit. ``entered`` gets ``(attempt, restored turn)`` as
    each attempt enters. ``before_failing`` runs just before a failure.
    """
    attempts = 0

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        nonlocal attempts
        attempts += 1
        async with checkpointer() as cp:
            turn = cp.track("turn", lambda: turn, 0)
            entered.append((attempts, turn))
            if fail(attempts, turn):
                before_failing()
                raise RuntimeError("attempt fails")
            while turn < checkpoints:
                turn += 1
                await cp.checkpoint()
                if fail(attempts, turn):
                    before_failing()
                    raise RuntimeError("attempt fails")
        return state

    return solve


def _checkpoint_task(solver: Solver, **kwargs: Any) -> Task:
    return Task(
        dataset=[Sample(id="s0", input="hi", target="Default")],
        solver=solver,
        scorer=kwargs.pop("scorer", includes()),
        checkpoint=kwargs.pop("checkpoint", CheckpointConfig(retention="retain")),
        **kwargs,
    )


def _run_checkpoints(
    store: StoreUnderTest, log_dir: Path, task: Task, retry_on_error: int = 1
) -> EvalLog:
    return eval(
        task,
        model="mockllm/model",
        log_dir=str(log_dir),
        display="none",
        retry_on_error=retry_on_error,
        tamper_evident_store=store.url,
    )[0]


@pytest.fixture
def s3_checkpoints(mock_s3: None) -> str:
    """An S3 checkpoints location on a moto server of its own (``mock_s3``).

    Only for the HTTP store: the S3 store's fixture points the AWS
    environment at the store's moto server, whose eval host keys may only put.
    """
    return "s3://test-bucket/checkpoints"


@pytest.mark.slow
@pytest.mark.parametrize("location", ["local", "s3"])
def test_checkpoint_resume_records_name_each_commit(
    any_store_env: StoreUnderTest,
    tmp_path: Path,
    request: pytest.FixtureRequest,
    location: str,
) -> None:
    """An honest retry_on_error resume: each commit's record, then the resume's, and no findings.

    Eleven checkpoints, so record and checkpoint numbers pass 9. Each
    record's digest is the SHA-256 of its checkpoint file's bytes.
    """
    checkpoint = CheckpointConfig(retention="retain")
    if location == "s3":
        if not isinstance(any_store_env, HttpServerStore):
            pytest.skip("the S3 store's eval host keys may only put")
        checkpoint = CheckpointConfig(
            checkpoints_location=request.getfixturevalue("s3_checkpoints"),
            retention="retain",
        )
    entered: list[tuple[int, int]] = []
    log = _run_checkpoints(
        any_store_env,
        tmp_path,
        _checkpoint_task(
            checkpoint_attempts(
                11, lambda attempt, turn: (attempt, turn) == (1, 11), entered
            ),
            checkpoint=checkpoint,
        ),
    )
    assert log.status == "success", log.error
    assert entered == [(1, 0), (2, 11)]

    eval_id = log.eval.eval_id
    records = [_checkpoint_record(any_store_env, eval_id, n) for n in range(1, 12)]
    assert [(r.number, r.checkpoint_id) for r in records] == [
        (n, n) for n in range(1, 12)
    ]
    assert all(
        (r.eval_id, r.sample.sample_id, r.sample.attempt) == (eval_id, "s0", 1)
        for r in records
    )
    resume = _resume_record(any_store_env, eval_id, attempt=2)
    assert (resume.checkpoint_id, resume.digest) == (11, records[-1].digest)
    if location == "local":
        files = _checkpoint_files(_sample_dir(log))
        assert [r.digest for r in records] == [_digest(files[n]) for n in range(1, 12)]
        assert [r.host_snapshot_id for r in records] == [
            json.loads(files[n])["host"]["snapshot_id"] for n in range(1, 12)
        ]
    assert tamper_check(any_store_env, tmp_path).findings == []


@pytest.mark.slow
def test_checkpoint_resume_without_new_checkpoint_then_retry_has_no_findings(
    evalhost_env: MotoStore, tmp_path: Path
) -> None:
    """A resume that commits nothing and fails, then another resume of the same checkpoint.

    The second resume matches the checkpoint the first one restored.
    """
    entered: list[tuple[int, int]] = []
    log = _run_checkpoints(
        evalhost_env,
        tmp_path,
        _checkpoint_task(
            checkpoint_attempts(
                2, lambda attempt, turn: (attempt, turn) in {(1, 1), (2, 1)}, entered
            )
        ),
        retry_on_error=2,
    )
    assert log.status == "success", log.error
    assert entered == [(1, 0), (2, 1), (3, 1)]
    eval_id = log.eval.eval_id
    assert _resume_record(evalhost_env, eval_id, 2) == _resume_record(
        evalhost_env, eval_id, 3
    ).model_copy(update={"sample": _resume_record(evalhost_env, eval_id, 2).sample})
    assert tamper_check(evalhost_env, tmp_path).findings == []


@scorer(metrics=[mean()])
def fail_scoring(failures: list[int]) -> Scorer:
    """Raises while ``failures`` has calls left, then scores 1."""

    async def score(state: TaskState, target: Target) -> Score:
        if failures[0] > 0:
            failures[0] -= 1
            raise RuntimeError("scoring fails")
        return Score(value=1)

    return score


@pytest.mark.slow
def test_checkpoint_failed_scoring_only_resume_then_retry_has_no_findings(
    evalhost_env: MotoStore, tmp_path: Path
) -> None:
    """Scoring fails after the agent completes, twice: two scoring-only resumes of the final checkpoint."""
    entered: list[tuple[int, int]] = []
    log = _run_checkpoints(
        evalhost_env,
        tmp_path,
        _checkpoint_task(
            checkpoint_attempts(2, lambda *_: False, entered),
            scorer=fail_scoring([2]),
        ),
        retry_on_error=2,
    )
    assert log.status == "success", log.error
    # the agent re-enters with its state restored and has nothing left to do
    assert entered == [(1, 0), (2, 2), (3, 2)]
    eval_id = log.eval.eval_id
    final = max(_checkpoint_files(_sample_dir(log)))
    assert _resume_record(evalhost_env, eval_id, 2).checkpoint_id == final
    assert _resume_record(evalhost_env, eval_id, 3).checkpoint_id == final
    assert tamper_check(evalhost_env, tmp_path).findings == []


@pytest.mark.slow
@pytest.mark.parametrize("edit", ["state", "field", "reformat"])
def test_checkpoint_edited_before_in_process_resume_stops_sample(
    evalhost_env: MotoStore, tmp_path: Path, edit: CheckpointEdit
) -> None:
    """A checkpoint changed before retry_on_error resumes it: refused before anything is restored.

    The resume record names the changed file, which the checker reports.
    """
    entered: list[tuple[int, int]] = []
    sample_dir: list[Path] = []

    def edit_checkpoint() -> None:
        (path,) = tmp_path.glob(f"*.checkpoints/{sample_dir_name('s0', 1)}")
        _edit_latest_checkpoint(path, edit)
        sample_dir.append(path)

    log = _run_checkpoints(
        evalhost_env,
        tmp_path,
        _checkpoint_task(
            checkpoint_attempts(
                3,
                lambda attempt, turn: (attempt, turn) == (1, 2),
                entered,
                edit_checkpoint,
            )
        ),
    )
    assert log.status == "error"
    assert log.error and "Refused to resume sample s0 epoch 1 from checkpoint 2" in (
        log.error.message
    ), log.error
    assert entered == [(1, 0)]
    eval_id = log.eval.eval_id
    files = _checkpoint_files(sample_dir[0])
    assert _resume_record(evalhost_env, eval_id, 2).digest == _digest(files[2])

    report = tamper_check(evalhost_env, tmp_path)
    assert _kinds(report) == ["checkpoint_mismatch"], report
    assert report.findings[0].key == f"{eval_id}/s0.1/2"
    assert report.inconclusive_samples == [f"{eval_id}/s0.1"]


@pytest.mark.slow
@pytest.mark.parametrize(
    "edit,kind",
    [
        ("state", "checkpoint_mismatch"),
        ("field", "checkpoint_mismatch"),
        ("reformat", "checkpoint_mismatch"),
        ("delete", "checkpoint_rollback"),
    ],
)
def test_checkpoint_edited_before_eval_retry_is_finding(
    evalhost_env: MotoStore,
    tmp_path: Path,
    failures: Path,
    edit: CheckpointEdit,
    kind: str,
) -> None:
    """A checkpoint changed between an eval and its eval_retry: the retry resumes from it, the checker finds it.

    The retry's TaskLogger never wrote or restored s0, so the first resume
    is recorded, not checked. A file that names the previous checkpoint's
    host snapshot restores events that the resume validation rejects.
    """
    log = retried_task_run(evalhost_env, tmp_path, failures, 1, checkpoints=2)
    _edit_latest_checkpoint(_sample_dir(log), edit)
    resumed_id, resumed = max(_checkpoint_files(_sample_dir(log)).items())
    retry = eval_retry(
        log,
        log_dir=str(tmp_path),
        display="none",
        tamper_evident_store=evalhost_env.url,
    )[0]

    resume = _resume_record(evalhost_env, retry.eval.eval_id)
    assert (resume.checkpoint_id, resume.digest) == (resumed_id, _digest(resumed))
    assert retry.samples is not None
    (s0,) = [s for s in retry.samples if s.id == "s0"]
    if edit == "state":
        assert retry.status == "error"
        assert s0.error is not None
        assert "CheckpointEvents not sequential" in s0.error.message
    else:
        assert retry.status == "success", retry.error
        assert s0.error is None
        (wrap,) = [
            e
            for e in s0.events
            if isinstance(e, SpanBeginEvent) and e.type == "prior_run"
        ]
        restored = [
            e.checkpoint_id
            for e in s0.events
            if isinstance(e, CheckpointEvent) and e.span_id == wrap.id
        ]
        assert restored == list(range(1, resumed_id + 1))

    report = tamper_check(evalhost_env, tmp_path)
    assert _kinds(report) == [kind], report
    (finding,) = report.findings
    assert finding.eval_id != log.eval.eval_id
    assert finding.key == f"{finding.eval_id}/s0.1/1"


@pytest.mark.slow
def test_checkpoint_rollback_stops_in_process_resume(
    evalhost_env: MotoStore, tmp_path: Path
) -> None:
    """The latest confirmed checkpoint file deleted: the resume of the one before it is a rollback.

    Storage that lost the file gives the same result.
    """
    entered: list[tuple[int, int]] = []

    def delete_latest() -> None:
        (path,) = tmp_path.glob(f"*.checkpoints/{sample_dir_name('s0', 1)}")
        _edit_latest_checkpoint(path, "delete")

    log = _run_checkpoints(
        evalhost_env,
        tmp_path,
        _checkpoint_task(
            checkpoint_attempts(
                3,
                lambda attempt, turn: (attempt, turn) == (1, 2),
                entered,
                delete_latest,
            )
        ),
    )
    assert log.status == "error"
    assert log.error and "an older checkpoint was restored" in log.error.message
    assert entered == [(1, 0)]
    report = tamper_check(evalhost_env, tmp_path)
    assert _kinds(report) == ["checkpoint_rollback"], report


@solver
def reenter_after_failed_hydrate(entered: list[str]) -> Solver:
    """Commit a checkpoint and fail; the retry enters the checkpointer again after its hydrate fails once."""
    attempts = 0

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        nonlocal attempts
        attempts += 1
        for _ in range(2):
            try:
                async with checkpointer() as cp:
                    entered.append(cp.attempt)
                    await cp.checkpoint()
                    if attempts == 1:
                        raise RuntimeError("attempt fails")
                return state
            except OSError:
                entered.append("hydrate failed")
        raise AssertionError("hydrate did not recover")

    return solve


@pytest.mark.slow
@pytest.mark.parametrize("fail_resume_put", [False, True])
def test_checkpoint_reentry_after_failed_hydrate_records_resume_once(
    evalhost_env: MotoStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refuse_puts: Callable[[Refuse], list[str]],
    fail_resume_put: bool,
) -> None:
    """A hydrate that fails once, then a second checkpointer entry in the same attempt.

    The second entry selects the same checkpoint and does not write the
    `resume` record again. A refused first put still stops the eval.
    """
    import inspect_ai.util._checkpoint.hydrate as hydrate_module

    inherit = hydrate_module._inherit_restic_config
    tries = 0

    async def fail_once(*args: Any, **kwargs: Any) -> Any:
        nonlocal tries
        tries += 1
        if tries == 1:
            raise OSError("transient checkpoint config read")
        return await inherit(*args, **kwargs)

    monkeypatch.setattr(hydrate_module, "_inherit_restic_config", fail_once)
    if fail_resume_put:
        refuse_puts(lambda _, parts: parts[1:] == ["s0.1", "2", RESUME])
    entered: list[str] = []
    log = _run_checkpoints(
        evalhost_env, tmp_path, _checkpoint_task(reenter_after_failed_hydrate(entered))
    )
    report = tamper_check(evalhost_env, tmp_path)
    assert report.findings == [], report
    if fail_resume_put:
        assert log.status == "error"
        assert log.error and "refused" in log.error.message, log.error
        assert entered == ["initial"]
    else:
        assert log.status == "success", log.error
        assert entered == ["initial", "hydrate failed", "resume"]
        assert _resume_record(evalhost_env, log.eval.eval_id, 2).checkpoint_id == 1


@pytest.mark.slow
def test_checkpoint_unconfirmed_record_is_not_rollback(
    evalhost_env: MotoStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A checkpoint recorded but never committed (the commit failed): the resume of the one before it is honest."""

    async def fail_third(**kwargs: Any) -> None:
        if kwargs["checkpoint"].checkpoint_id == 3:
            raise OSError("commit fails")
        await write_checkpoint_file(**kwargs)

    monkeypatch.setattr(
        "inspect_ai.util._checkpoint.checkpointer_impl.write_checkpoint_file",
        fail_third,
    )
    entered: list[tuple[int, int]] = []
    log = _run_checkpoints(
        evalhost_env,
        tmp_path,
        _checkpoint_task(
            checkpoint_attempts(
                3, lambda attempt, turn: (attempt, turn) == (1, 3), entered
            )
        ),
    )
    assert log.status == "success", log.error
    assert entered == [(1, 0), (2, 2)]
    eval_id = log.eval.eval_id
    assert _checkpoint_record(evalhost_env, eval_id, 3).checkpoint_id == 3
    assert _resume_record(evalhost_env, eval_id, 2).checkpoint_id == 2
    assert tamper_check(evalhost_env, tmp_path).findings == []


CHECKPOINT_CRASH_TASK = """
import os
import signal
import sys

from inspect_ai import Task, eval, task
from inspect_ai.dataset import Sample
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import checkpointer


@solver
def three_checkpoints() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        async with checkpointer() as cp:
            turn = cp.track("turn", lambda: turn, 0)
            while turn < 3:
                turn += 1
                await cp.checkpoint()
        return state

    return solve


@task
def crash_task() -> Task:
    return Task(
        dataset=[Sample(id="s0", input="hi", target="Default")],
        solver=three_checkpoints(),
        checkpoint=True,
    )


if __name__ == "__main__":
    when, log_dir, store = sys.argv[1:]
    from inspect_ai.log._tamper_evident._writer import SampleRecordWriter
    from inspect_ai.util._checkpoint import checkpointer_impl

    if when == "before_commit":
        write = checkpointer_impl.write_checkpoint_file

        async def killed_write(**kwargs):
            if kwargs["checkpoint"].checkpoint_id == 3:
                os.kill(os.getpid(), signal.SIGKILL)
            await write(**kwargs)

        checkpointer_impl.write_checkpoint_file = killed_write
    else:
        committed = SampleRecordWriter.committed

        async def killed_committed(self, checkpoint_id, host_snapshot_id):
            if checkpoint_id == 3:
                os.kill(os.getpid(), signal.SIGKILL)
            await committed(self, checkpoint_id, host_snapshot_id)

        SampleRecordWriter.committed = killed_committed
    eval(
        crash_task(),
        model="mockllm/model",
        log_dir=log_dir,
        display="none",
        tamper_evident_store=store,
    )
"""


@pytest.mark.slow
@pytest.mark.skipif(sys.platform == "win32", reason="SIGKILL")
@pytest.mark.parametrize("when,restored", [("before_commit", 2), ("after_commit", 3)])
def test_checkpoint_crash_around_commit_then_eval_retry_has_no_findings(
    evalhost_env: MotoStore, tmp_path: Path, when: str, restored: int
) -> None:
    """The eval process killed at checkpoint 3, before its commit or after it (before the flush).

    Either way the retry restores a checkpoint with a record, and the
    unconfirmed record of checkpoint 3 is neither required nor a rollback.
    """
    task_file = tmp_path / "crash_task.py"
    task_file.write_text(CHECKPOINT_CRASH_TASK)
    log_dir = tmp_path / "logs"
    process = subprocess.run(
        [sys.executable, str(task_file), when, str(log_dir), evalhost_env.url],
        capture_output=True,
        timeout=300,
    )
    assert process.returncode == -signal.SIGKILL, process.stderr.decode()
    (info,) = list_eval_logs(str(log_dir))
    killed = read_eval_log(info)
    assert sorted(_checkpoint_files(_sample_dir(killed))) == list(
        range(1, restored + 1)
    )

    (retry,) = eval_retry(
        killed,
        log_dir=str(log_dir),
        display="none",
        tamper_evident_store=evalhost_env.url,
    )
    assert retry.status == "success", retry.error
    assert _resume_record(evalhost_env, retry.eval.eval_id).checkpoint_id == restored
    assert _checkpoint_record(evalhost_env, killed.eval.eval_id, 3).checkpoint_id == 3
    report = tamper_check(evalhost_env, log_dir)
    assert report.findings == [], report


@pytest.mark.slow
def test_checkpoint_from_eval_without_store_is_unrecorded(
    evalhost_env: MotoStore, tmp_path: Path, failures: Path
) -> None:
    """An eval_retry with the store of an eval that ran without it: checkpoint_unrecorded."""
    log = retried_task_run(None, tmp_path, failures, 1, checkpoints=2)
    (retry,) = eval_retry(
        log,
        log_dir=str(tmp_path),
        display="none",
        tamper_evident_store=evalhost_env.url,
    )
    assert retry.status == "success", retry.error
    report = tamper_check(evalhost_env, tmp_path)
    # the prior eval's .eval file and the s1 the retry reuses from it are
    # reported as without records, as for any retry of such an eval
    assert _kinds(report) == [
        "checkpoint_unrecorded",
        "unstored_eval",
        "unstored_sample",
    ], report
    (finding,) = [f for f in report.findings if f.kind == "checkpoint_unrecorded"]
    assert finding.eval_id == retry.eval.eval_id
    assert log.eval.eval_id in finding.message


@pytest.mark.slow
def test_checkpoint_prior_eval_id_changed_to_unknown_is_unrecorded(
    evalhost_env: MotoStore, tmp_path: Path, failures: Path
) -> None:
    """The prior log's eval id changed to one the store does not have: checkpoint_unrecorded."""
    log = retried_task_run(evalhost_env, tmp_path, failures, 1, checkpoints=2)
    unknown = uuid.uuid4().hex[:22]
    edit_zip_entry(
        Path(log.location),
        "header.json",
        lambda header: {**header, "eval": {**header["eval"], "eval_id": unknown}},
    )
    eval_retry(
        read_eval_log(log.location),
        log_dir=str(tmp_path),
        display="none",
        tamper_evident_store=evalhost_env.url,
    )
    report = tamper_check(evalhost_env, tmp_path)
    assert "checkpoint_unrecorded" in _kinds(report), report
    (finding,) = [f for f in report.findings if f.kind == "checkpoint_unrecorded"]
    assert unknown in finding.message


@pytest.mark.slow
def test_checkpoint_prior_eval_and_dir_swapped_passes(
    evalhost_env: MotoStore, tmp_path: Path, failures: Path
) -> None:
    """Pins a documented limit: the retry source swapped for another honest eval's checkpoints.

    The prior log names eval B and holds B's checkpoint dir. The retry
    resumes B's genuine checkpoint, which B's records match, so no
    checkpoint finding is reported (the edited log's own findings aside).
    """
    a_dir, b_dir = tmp_path / "a", tmp_path / "b"
    a = retried_task_run(evalhost_env, a_dir, failures, 1, checkpoints=2)
    b = retried_task_run(evalhost_env, b_dir, failures, 1, checkpoints=2)
    shutil.rmtree(_sample_dir(a))
    shutil.copytree(_sample_dir(b), _sample_dir(a))
    edit_zip_entry(
        Path(a.location),
        "header.json",
        lambda header: {
            **header,
            "eval": {**header["eval"], "eval_id": b.eval.eval_id},
        },
    )
    (retry,) = eval_retry(
        read_eval_log(a.location),
        log_dir=str(a_dir),
        display="none",
        tamper_evident_store=evalhost_env.url,
    )
    assert retry.status == "success", retry.error
    resume = _resume_record(evalhost_env, retry.eval.eval_id)
    assert resume.digest == _checkpoint_record(evalhost_env, b.eval.eval_id, 2).digest
    report = tamper_check(evalhost_env, a_dir)
    assert not [k for k in _kinds(report) if k.startswith("checkpoint_")], report


@pytest.mark.slow
def test_checkpoint_refused_stops_every_immediate_retry(
    evalhost_env: MotoStore, tmp_path: Path, failures: Path
) -> None:
    """eval_set's immediate retries share the TaskLogger: each refuses the changed checkpoint."""
    failures.write_text(json.dumps({"s0": 1}))

    class EditOnTaskEnd(Hooks):
        async def on_task_end(self, data: Any) -> None:
            for path in tmp_path.glob(f"*.checkpoints/{sample_dir_name('s0', 1)}"):
                if not (path / "edited").exists():
                    _edit_latest_checkpoint(path, "field")
                    (path / "edited").touch()

    hooks("edit_on_task_end", "Changes s0's latest checkpoint.")(EditOnTaskEnd)
    try:
        success, logs = eval_set(
            retried_task(str(failures), checkpoints=2),
            log_dir=str(tmp_path),
            model="mockllm/model",
            display="none",
            max_samples=2,
            retry_attempts=2,
            retry_cleanup=False,
            tamper_evident_store=evalhost_env.url,
        )
    finally:
        del _registry["hooks:edit_on_task_end"]
    assert not success
    errors = [
        log.error.message
        for info in list_eval_logs(str(tmp_path))
        if (log := read_eval_log(info)).error
    ]
    refused = [e for e in errors if "Refused to resume sample s0 epoch 1" in e]
    assert len(refused) == 2, errors
    report = tamper_check(evalhost_env, tmp_path)
    assert _kinds(report) == ["checkpoint_mismatch"] * 2, report


def test_store_versions_1_and_2_have_no_findings(
    evalhost_env: MotoStore, tmp_path: Path
) -> None:
    """A version 1 eval and a version 2 eval in one store and log dir: no findings."""
    s3 = evalhost_env.client(evalhost_env.admin)
    for path in (p for p in sorted((STORE_V1 / "store").rglob("*")) if p.is_file()):
        s3.put_object(
            Bucket=BUCKET,
            Key=f"{evalhost_env.prefix}/{path.relative_to(STORE_V1 / 'store').as_posix()}",
            Body=path.read_bytes(),
            IfNoneMatch="*",
        )
    (eval_file,) = STORE_V1.glob("*.eval")
    shutil.copy(eval_file, tmp_path)
    assert plain_setup(evalhost_env, tmp_path, tmp_path / "unused")
    report = tamper_check(evalhost_env, tmp_path)
    assert report.findings == [], report
    assert report.samples_compared == 2


# lineage check (the one rule for the eval host and the checker)

_A = LineageEntry(1, "a", True)
_B = LineageEntry(2, "b", True)
_B_UNCONFIRMED = LineageEntry(2, "b", False)


@pytest.mark.parametrize(
    "lineage,restored,problem",
    [
        ([_A, _B], (2, "b"), None),
        ([_A, _B_UNCONFIRMED], (1, "a"), None),
        ([_A, _B_UNCONFIRMED], (2, "b"), None),
        ([_A, _B], (1, "a"), "rollback"),
        ([_A, _B], (2, "x"), "mismatch"),
        ([], (1, "a"), "mismatch"),
        ([None, _A], (1, "a"), None),
        ([_A, None], (1, "a"), "unknown"),
        ([_A, None, _B_UNCONFIRMED], (1, "a"), "unknown"),
        # a confirmed later checkpoint is a rollback whatever lies between
        ([_A, None, _B], (1, "a"), "rollback"),
        ([None], (1, "a"), "unknown"),
        # a restore repeated by a later resume matches its last entry
        ([_A, _B, _B], (2, "b"), None),
    ],
)
def test_check_resume(
    lineage: list[LineageEntry | None],
    restored: tuple[int, str],
    problem: str | None,
) -> None:
    assert check_resume(lineage, *restored) == problem


def _record_writer(store: TamperEvidentStore) -> Any:
    return EvalRecordWriter(store, "e", "n").sample_writer(
        MagicMock(spec=SampleBufferDatabase), "s0", 1, 1
    )


@pytest.mark.parametrize("record", ["checkpoint", "resume"])
async def test_failed_record_put_stops_sample(record: str) -> None:
    """A failed checkpoint or resume put is kept: the sample's later writes raise it."""
    store = MagicMock(spec=TamperEvidentStore)
    store.write.side_effect = RuntimeError("refused")
    writer = _record_writer(store)
    with pytest.raises(TamperEvidentStoreError, match="refused"):
        if record == "checkpoint":
            await writer.checkpoint(1, "d", "0" * 64)
        else:
            await writer.resume(1, "d")
    assert writer.failed
    with pytest.raises(TamperEvidentStoreError, match="earlier write"):
        await writer.checkpoint(2, "d", "0" * 64)


@pytest.mark.parametrize("record", ["checkpoint", "resume"])
async def test_cancelled_record_put_still_lands(record: str) -> None:
    """A cancel while a checkpoint or resume put runs: the put completes, then the cancel stops the sample."""
    started, release = threading.Event(), threading.Event()
    written: list[str] = []

    def write(key: str, body: bytes) -> None:
        started.set()
        assert release.wait(10)
        written.append(key)

    store = MagicMock(spec=TamperEvidentStore)
    store.write.side_effect = write
    writer = _record_writer(store)
    after: list[str] = []

    async def put() -> None:
        if record == "checkpoint":
            await writer.checkpoint(1, "d", "0" * 64)
        else:
            await writer.resume(1, "d")
        after.append("returned")
        await anyio.sleep(10)
        after.append("not cancelled")

    async with anyio.create_task_group() as tg:
        tg.start_soon(put)
        assert await anyio.to_thread.run_sync(started.wait, 10)
        tg.cancel_scope.cancel()
        release.set()
    assert written == [
        f"e/s0.1/1/{CHECKPOINT}-1" if record == "checkpoint" else f"e/s0.1/1/{RESUME}"
    ]
    assert after == ["returned"]


TWO_SANDBOXES = """services:
  default:
    image: python:3.12-bookworm
    init: true
    command: tail -f /dev/null
  other:
    image: python:3.12-bookworm
    init: true
    command: tail -f /dev/null
"""


@solver
def two_sandbox_checkpoints(
    entered: list[tuple[int, int, list[str]]],
    before_failing: Callable[[], None] = lambda: None,
) -> Solver:
    """Write a file in each sandbox's home and commit, twice; the first attempt then fails.

    ``entered`` gets ``(attempt, restored turn, each sandbox's file)``.
    """
    attempts = 0
    names = ["default", "other"]

    async def read(name: str) -> str:
        result = await sandbox(name).exec(["sh", "-c", "cat /root/turn || true"])
        return result.stdout.strip()

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        nonlocal attempts
        attempts += 1
        async with checkpointer() as cp:
            turn = cp.track("turn", lambda: turn, 0)
            entered.append((attempts, turn, [await read(name) for name in names]))
            while turn < 2:
                turn += 1
                for name in names:
                    await sandbox(name).exec(
                        ["sh", "-c", f"echo {name}-{turn} > /root/turn"]
                    )
                await cp.checkpoint()
            if attempts == 1:
                before_failing()
                raise RuntimeError("attempt fails")
        return state

    return solve


def _corrupt_sandbox_payload(sample_dir: Path, name: str) -> int:
    """Flip a byte in each restic pack of sandbox ``name``; returns how many."""
    packs = [
        p
        for p in (sample_dir / "restic" / "sandboxes" / name).rglob("data/*/*")
        if p.is_file()
    ]
    for pack in packs:
        data = bytearray(pack.read_bytes())
        data[len(data) // 2] ^= 0xFF
        pack.write_bytes(bytes(data))
    return len(packs)


@pytest.mark.slow
@pytest.mark.skipif(not is_docker_installed(), reason="Needs Docker installed.")
@pytest.mark.parametrize("corrupt", [False, True])
def test_checkpoint_two_sandboxes_resume(
    evalhost_env: MotoStore, tmp_path: Path, corrupt: bool
) -> None:
    """Two sandboxes, each restored from the snapshot the checkpoint file names.

    With one sandbox's restic packs corrupted under an unchanged checkpoint
    file, the digest still matches, and the restore fails instead of
    restoring anything else.
    """
    compose = tmp_path / "compose.yaml"
    compose.write_text(TWO_SANDBOXES)
    entered: list[tuple[int, int, list[str]]] = []
    corrupted: list[int] = []

    def corrupt_other() -> None:
        if corrupt:
            (path,) = tmp_path.glob(f"logs/*.checkpoints/{sample_dir_name('s0', 1)}")
            corrupted.append(_corrupt_sandbox_payload(path, "other"))

    log = _run_checkpoints(
        evalhost_env,
        tmp_path / "logs",
        _checkpoint_task(
            two_sandbox_checkpoints(entered, corrupt_other),
            sandbox=("docker", str(compose)),
        ),
    )
    assert entered[0] == (1, 0, ["", ""])
    report = tamper_check(evalhost_env, tmp_path / "logs")
    assert report.findings == [], report
    resume = _resume_record(evalhost_env, log.eval.eval_id, attempt=2)
    assert resume.checkpoint_id == 2
    if not corrupt:
        assert log.status == "success", log.error
        assert entered[1] == (2, 2, ["default-2", "other-2"])
    else:
        assert corrupted and corrupted[0] > 0
        assert log.status == "error" or (log.samples and log.samples[0].error)
        assert len(entered) == 1, entered
