"""Run a LiteLLM proxy in Docker for tests, optionally capturing upstream traffic.

The proxy runs from a locally available image (it is never pulled), so tests
work offline once the image is present. `compose.yaml` in this directory pins
the images:

    docker compose -f tests/test_helpers/litellm_proxy/compose.yaml pull

Set `LITELLM_PROXY_IMAGE` to use a different image or tag.

With capture enabled, a LiteLLM callback mounted into the container writes the
exact request body LiteLLM sends to each upstream provider, and the raw
upstream response for non-streaming calls, to a host directory. LiteLLM keeps
no raw bytes for streamed responses. Send an `x-litellm-call-id` header with a
request to find its records with `upstream_exchange()`.

Containers and networks belong to the process that started them. A reaper
process removes them when that process exits, including when it is killed, so
a killed test run leaves none behind. Two cases still leave them: a run whose
reaper is killed with it (SIGKILL to every process), and a `docker run` that
finishes more than 30 seconds after its process died.

Each proxy holds about 1 GB, so `proxy_slots()` test processes run proxies at
a time and the rest wait. A process holds the proxies of one test module's
fixtures, 7 for the largest module, so about `7 * proxy_slots()` run at once
across one user's test runs that share a temp directory. Windows has no cap.

`shared_litellm_proxy()` is outside that cap: the test processes that name
one directory use one proxy between them, so none of them waits for a slot.
That proxy belongs to all of them and is removed when the last one is gone.
"""

import functools
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from typing import IO, Any, Callable, NamedTuple, TypeVar

import httpx
import pytest
import yaml

F = TypeVar("F", bound=Callable[..., Any])

PINNED_IMAGES: dict[str, str] = {
    name: service["image"]
    for name, service in yaml.safe_load(
        (Path(__file__).parent / "compose.yaml").read_text()
    )["services"].items()
}

LITELLM_PROXY_IMAGE = os.environ.get("LITELLM_PROXY_IMAGE", PINNED_IMAGES["litellm"])

# The proxy refuses to start with a weak master key.
MASTER_KEY = "sk-inspect-litellm-test-6f3a9c2e8b1d4705a"

# Host name a fake upstream running on the test host is reachable at from
# inside the proxy container.
DOCKER_HOST_ALIAS = "host.docker.internal"

CALL_ID_HEADER = "x-litellm-call-id"

# LiteLLM loads `custom_callbacks.proxy_handler_instance` from the directory
# holding the config file. Kept as source text because `litellm` is not
# installed in the test environment (it runs only inside the container).
CAPTURE_CALLBACK_SOURCE = """\
import json
import os
import time

from litellm.integrations.custom_logger import CustomLogger

CAPTURE_DIR = "/capture"
STREAM_PLACEHOLDER = "first stream response received"


def _json(value):
    if isinstance(value, (bytes, bytearray)):
        value = value.decode()
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _write(call_id, kind, record):
    # serialize immediately: LiteLLM mutates the logging kwargs after hooks return
    path = os.path.join(CAPTURE_DIR, f"{call_id}.{time.time_ns()}.{kind}.json")
    with open(path + ".tmp", "w") as f:
        json.dump(record, f, default=str)
    os.replace(path + ".tmp", path)


class InspectCapture(CustomLogger):
    def log_pre_api_call(self, model, messages, kwargs):
        args = kwargs.get("additional_args") or {}
        _write(
            kwargs.get("litellm_call_id"),
            "request",
            {
                "model": model,
                "url": args.get("api_base"),
                "call_type": kwargs.get("call_type"),
                "body": _json(args.get("complete_input_dict")),
            },
        )

    def log_post_api_call(self, kwargs, response_obj, start_time, end_time):
        raw = kwargs.get("original_response")
        if raw is None or raw == STREAM_PLACEHOLDER:
            return
        _write(kwargs.get("litellm_call_id"), "response", {"body": _json(raw)})


proxy_handler_instance = InspectCapture()
"""


def isolate_model_info(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep model info the provider registers out of other tests."""
    from inspect_ai.model import _model_info
    from inspect_ai.model._providers import litellm_proxy

    monkeypatch.setattr(_model_info, "_custom_models", dict(_model_info._custom_models))
    monkeypatch.setattr(_model_info, "_result_cache", {})
    monkeypatch.setattr(litellm_proxy, "_registrations", {})


@functools.cache
def litellm_proxy_image_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        result = subprocess.run(
            ["docker", "image", "inspect", LITELLM_PROXY_IMAGE],
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


_TIME_THE_TEST_ALONE = pytest.mark.timeout(func_only=True)
"""Keeps fixture setup out of a proxy test's `--timeout`.

A test waits there for a machine slot for as long as other test processes hold
them all, which under xdist is as long as those processes' proxy tests take.
The Docker commands a fixture runs have their own deadline (see `_docker`).
"""


def _docker(*args: str, check: bool = False) -> subprocess.CompletedProcess[str]:
    """Run a Docker command, giving it 2 minutes.

    `--timeout` does not cover a proxy test's fixtures, and a command that
    hung there would keep the process's machine slot.
    """
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=check, timeout=120
    )


def skip_if_no_litellm_proxy(func: F) -> F:
    return pytest.mark.slow(
        _TIME_THE_TEST_ALONE(
            pytest.mark.skipif(
                not litellm_proxy_image_available(),
                reason=f"Requires Docker and the {LITELLM_PROXY_IMAGE} image available locally.",
            )(func)
        )
    )


POSTGRES_IMAGE = os.environ.get(
    "LITELLM_PROXY_POSTGRES_IMAGE", PINNED_IMAGES["postgres"]
)
"""Database image for `run_litellm_proxy(database=True)` (virtual keys)."""


@functools.cache
def postgres_image_available() -> bool:
    if not litellm_proxy_image_available():
        return False
    try:
        result = subprocess.run(
            ["docker", "image", "inspect", POSTGRES_IMAGE],
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def skip_if_no_litellm_proxy_database(func: F) -> F:
    return pytest.mark.slow(
        _TIME_THE_TEST_ALONE(
            pytest.mark.skipif(
                not postgres_image_available(),
                reason=f"Requires Docker and the {LITELLM_PROXY_IMAGE} and "
                f"{POSTGRES_IMAGE} images available locally.",
            )(func)
        )
    )


OWNER_LABEL = "inspect-litellm-proxy-test.owner"

# Waits until its stdin closes, which is when the owner exits, then removes the
# owner's containers and networks. Given a lock file, each pass waits instead
# until no process holds that file's lock, and keeps the lock while it runs,
# so that the next process to take it finds the containers gone. Processes
# wait for a pass, so its Docker commands have a deadline. It ignores SIGTERM
# so that whatever terminates the owner does not stop it first, and says so
# on stdout once it does. A `docker run` the owner had in flight can finish
# after the owner is gone, hence the later passes.
_REAPER_SOURCE = """\
import signal
import subprocess
import sys
import time

signal.signal(signal.SIGTERM, signal.SIG_IGN)
print(flush=True)
users = None
if len(sys.argv) > 2:
    import fcntl

    users = open(sys.argv[2])
else:
    sys.stdin.read()
label = "label=" + sys.argv[1]
for delay in (0, 5, 25):
    time.sleep(delay)
    if users:
        fcntl.flock(users, fcntl.LOCK_EX)
    try:
        for list_args, remove_args in (
            (["ps", "-aq"], ["rm", "-f", "-v"]),
            (["network", "ls", "-q"], ["network", "rm"]),
        ):
            ids = subprocess.run(
                ["docker", *list_args, "--filter", label],
                capture_output=True,
                text=True,
                timeout=120,
            ).stdout.split()
            if ids:
                subprocess.run(
                    ["docker", *remove_args, *ids], capture_output=True, timeout=120
                )
    except subprocess.TimeoutExpired:
        pass
    if users:
        fcntl.flock(users, fcntl.LOCK_UN)
"""

_reapers: list[subprocess.Popen[bytes]] = []


def start_reaper(label: str, users: Path | None = None) -> subprocess.Popen[bytes]:
    """Start a reaper for `label` and wait until it ignores SIGTERM.

    Args:
        label: Label of the containers and networks to remove.
        users: Lock file that every process using them holds a shared lock
            on. The reaper then acts when none holds it, not when this
            process exits.
    """
    reaper = subprocess.Popen(
        [sys.executable, "-c", _REAPER_SOURCE, label, *([str(users)] if users else [])],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    assert reaper.stdout is not None
    if not reaper.stdout.readline():
        reaper.communicate()
        raise RuntimeError("The LiteLLM proxy test reaper did not start.")
    return reaper


@functools.cache
def owner_label() -> str:
    """Label for this process's containers and networks, which a reaper removes when the process exits."""
    label = f"{OWNER_LABEL}={uuid.uuid4().hex}"
    # held open so the reaper's stdin closes only when this process exits
    _reapers.append(start_reaper(label))
    return label


@functools.cache
def proxy_slots() -> int:
    """How many test processes may run proxies at once: one per 15 GiB of the Docker host's memory."""
    memory = _docker("info", "--format", "{{.MemTotal}}", check=True).stdout
    return max(1, int(memory) // (15 * 2**30))


def take_slot(directory: Path, slots: int) -> IO[str] | None:
    """Lock one of the user's `slots` lock files in `directory`, if one is free.

    The lock lasts until the file is closed or the process dies.
    """
    import fcntl

    for index in range(slots):
        name = f"inspect-litellm-proxy-test-{os.getuid()}-{index}.lock"
        file = open(directory / name, "a")
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            file.close()
            continue
        return file
    return None


@contextmanager
def machine_slot(directory: Path, slots: int) -> Iterator[None]:
    """Hold one of the user's `slots` in `directory`, waiting until one is free.

    Windows has no such lock, so nothing is held there.
    """
    if sys.platform == "win32":
        yield
        return
    while (file := take_slot(directory, slots)) is None:
        time.sleep(0.5)
    with file:
        yield


_running_proxies = 0
_held_slot = ExitStack()


@contextmanager
def proxy_slot() -> Iterator[None]:
    """Hold a machine slot while this process has a proxy running.

    The slot is taken with the first proxy and released with the last, so a
    process never waits for one while holding one.
    """
    global _running_proxies
    if _running_proxies == 0:
        _held_slot.enter_context(
            machine_slot(Path(tempfile.gettempdir()), proxy_slots())
        )
    _running_proxies += 1
    try:
        yield
    finally:
        _running_proxies -= 1
        if _running_proxies == 0:
            _held_slot.close()


class LiteLLMProxy(NamedTuple):
    base_url: str
    """OpenAI-compatible base URL (ends in `/v1`)."""

    api_key: str

    capture_dir: Path | None
    """Directory holding upstream capture records (None when capture is off)."""


@contextmanager
def run_litellm_proxy(
    work_dir: Path,
    config: dict[str, Any],
    *,
    capture: bool = False,
    env_vars: Sequence[str] = (),
    database: bool = False,
) -> Iterator[LiteLLMProxy]:
    """Run a LiteLLM proxy container for the duration of the context.

    Args:
        work_dir: Empty directory for the config and capture records.
        config: Proxy config (`model_list` etc.). The master key is added.
        capture: Record upstream requests and responses (see module docstring).
        env_vars: Host environment variables to pass through to the proxy
            (e.g. provider API keys). Names that are unset are skipped.
        database: Back the proxy with a Postgres container, which virtual
            keys and teams (`/key/generate`, `/team/new`) require.
    """
    config_dir = work_dir / "config"
    capture_dir = work_dir / "capture" if capture else None
    _write_config(config_dir, capture_dir, config)

    with proxy_slot(), _postgres() if database else nullcontext(None) as db:
        container = _start_proxy(config_dir, capture_dir, env_vars, db)
        try:
            base_url = _wait_for_proxy(container)
            yield LiteLLMProxy(
                base_url=f"{base_url}/v1", api_key=MASTER_KEY, capture_dir=capture_dir
            )
        finally:
            _docker("rm", "-f", "-v", container)


SHARED_LABEL = "inspect-litellm-proxy-test.shared"


def shared_label(directory: Path) -> str:
    """Label of the proxy that `shared_litellm_proxy(directory)` runs.

    Kept in a file the first call writes, not derived from the path, so a
    directory made again at the same path does not find an earlier one's
    proxy.
    """
    file = directory / "label"
    if not file.exists():
        file.write_text(uuid.uuid4().hex)
    return f"{SHARED_LABEL}={file.read_text()}"


@contextmanager
def shared_litellm_proxy(
    directory: Path, config: dict[str, Any], *, env_vars: Sequence[str] = ()
) -> Iterator[LiteLLMProxy]:
    """Run one capturing LiteLLM proxy for every process that names `directory`.

    The first process to enter starts the proxy and the others use it, so
    xdist workers that run the same tests need no machine slot each. A reaper
    removes the proxy once no process is inside, including when they were
    killed. The next process to enter starts another. Windows has no file
    locks to count the processes with, so each runs its own there.

    Args:
        directory: Directory the processes share, for the config, the capture
            records and the locks. Every process must pass the same config.
        config: Proxy config (`model_list` etc.). The master key is added.
        env_vars: Host environment variables to pass through to the proxy
            (e.g. provider API keys). Names that are unset are skipped.
    """
    directory.mkdir(exist_ok=True)
    if sys.platform == "win32":
        with run_litellm_proxy(
            Path(tempfile.mkdtemp(dir=directory)),
            config,
            capture=True,
            env_vars=env_vars,
        ) as proxy:
            yield proxy
        return
    import fcntl

    config_dir, capture_dir = directory / "config", directory / "capture"
    users_lock = directory / "users.lock"
    with open(users_lock, "a") as users:
        # shared, so the reaper's exclusive lock waits for every process inside
        fcntl.flock(users, fcntl.LOCK_SH)
        with open(directory / "start.lock", "a") as starting:
            fcntl.flock(starting, fcntl.LOCK_EX)
            shared = shared_label(directory)
            running = _docker(
                "ps", "-q", "--filter", f"label={shared}", check=True
            ).stdout.split()
            if running:
                container = running[0]
            else:
                _write_config(config_dir, capture_dir, config)
                # its own owner: the process that starts it may leave first
                owner = f"{OWNER_LABEL}={uuid.uuid4().hex}"
                _reapers.append(start_reaper(owner, users_lock))
                container = _start_proxy(
                    config_dir, capture_dir, env_vars, labels=(owner, shared)
                )
            base_url = _wait_for_proxy(container)
        yield LiteLLMProxy(
            base_url=f"{base_url}/v1", api_key=MASTER_KEY, capture_dir=capture_dir
        )


class _Database(NamedTuple):
    network: str
    url: str


@contextmanager
def _postgres(timeout: float = 60) -> Iterator[_Database]:
    name = f"inspect-litellm-db-{uuid.uuid4().hex[:8]}"
    _docker("network", "create", "--label", owner_label(), name, check=True)
    try:
        _docker(
            "run",
            "-d",
            "--pull=never",
            "--label",
            owner_label(),
            "--name",
            name,
            "--network",
            name,
            "-e",
            "POSTGRES_PASSWORD=litellm",
            "-e",
            "POSTGRES_DB=litellm",
            POSTGRES_IMAGE,
            check=True,
        )
        deadline = time.monotonic() + timeout
        while _docker("exec", name, "pg_isready", "-U", "postgres").returncode != 0:
            if time.monotonic() > deadline:
                raise TimeoutError(f"Postgres did not start within {timeout:g}s")
            time.sleep(0.5)
        yield _Database(
            network=name, url=f"postgresql://postgres:litellm@{name}:5432/litellm"
        )
    finally:
        _docker("rm", "-f", "-v", name)
        _docker("network", "rm", name)


def _write_config(
    config_dir: Path, capture_dir: Path | None, config: dict[str, Any]
) -> None:
    """Write the proxy's config, and the capture callback when there is a capture directory."""
    config = _with_master_key(config)
    config_dir.mkdir(exist_ok=True)
    if capture_dir is not None:
        capture_dir.mkdir(exist_ok=True)
        # the image runs as a non-root user, which is not this directory's owner
        capture_dir.chmod(0o777)
        config = _with_capture(config)
        (config_dir / "custom_callbacks.py").write_text(CAPTURE_CALLBACK_SOURCE)
    (config_dir / "config.yaml").write_text(yaml.safe_dump(config))


def _with_master_key(config: dict[str, Any]) -> dict[str, Any]:
    general_settings = dict(config.get("general_settings") or {})
    general_settings["master_key"] = MASTER_KEY
    return config | {"general_settings": general_settings}


def _with_capture(config: dict[str, Any]) -> dict[str, Any]:
    litellm_settings = dict(config.get("litellm_settings") or {})
    litellm_settings["callbacks"] = "custom_callbacks.proxy_handler_instance"
    litellm_settings["turn_off_message_logging"] = False
    return config | {"litellm_settings": litellm_settings}


def _start_proxy(
    config_dir: Path,
    capture_dir: Path | None,
    env_vars: Sequence[str],
    database: "_Database | None" = None,
    labels: Sequence[str] | None = None,
) -> str:
    args = [
        "run",
        "-d",
        "--pull=never",
        *(f"--label={label}" for label in labels or [owner_label()]),
        "-p",
        "127.0.0.1::4000",
        f"--add-host={DOCKER_HOST_ALIAS}:host-gateway",
        "-v",
        f"{config_dir}:/app/config:ro",
    ]
    if capture_dir is not None:
        args += ["-v", f"{capture_dir}:/capture"]
    if database is not None:
        args += ["--network", database.network, "-e", f"DATABASE_URL={database.url}"]
    for name in env_vars:
        # `-e NAME` passes the host value without putting it on the command line
        if os.environ.get(name):
            args += ["-e", name]
    args += [
        LITELLM_PROXY_IMAGE,
        "--config",
        "/app/config/config.yaml",
        "--port",
        "4000",
    ]
    return _docker(*args, check=True).stdout.strip()


def _wait_for_proxy(container: str, timeout: float = 120) -> str:
    port = (
        _docker("port", container, "4000/tcp", check=True).stdout.split(":")[-1].strip()
    )
    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"{base_url}/health/liveliness").status_code == 200:
                return base_url
        except httpx.TransportError:
            pass
        time.sleep(1)
    logs = _docker("logs", container)
    raise RuntimeError(
        f"LiteLLM proxy did not become healthy within {timeout}s:\n"
        f"{logs.stdout}{logs.stderr}"
    )


class UpstreamExchange(NamedTuple):
    """One upstream call made by the proxy on behalf of a client request."""

    url: str | None
    request: Any
    """Request body LiteLLM sent upstream (parsed JSON)."""

    response: Any | None
    """Raw upstream response body (parsed JSON), or None for streamed calls.

    For providers LiteLLM calls through the OpenAI SDK, this is the SDK's
    parsed response re-serialized, so fields the provider omitted appear as
    nulls. Other providers record the response text as received.
    """


def upstream_exchange(capture_dir: Path, call_id: str) -> UpstreamExchange:
    """Return the final upstream exchange recorded for a client call id.

    Retries record one request per attempt; the last one is returned together
    with the response recorded after it.
    """
    records = sorted(
        capture_dir.glob(f"{call_id}.*.json"),
        key=lambda path: int(path.name.split(".")[-3]),
    )
    request: dict[str, Any] | None = None
    response: dict[str, Any] | None = None
    for path in records:
        kind = path.name.split(".")[-2]
        record = json.loads(path.read_text())
        if kind == "request":
            request, response = record, None
        elif kind == "response":
            response = record
    if request is None:
        raise AssertionError(f"No upstream request captured for call id {call_id}")
    response_body = response.get("body") if response is not None else None
    return UpstreamExchange(
        url=request.get("url"),
        request=_wire_body(request.get("body")),
        # for some streamed calls LiteLLM records a placeholder string (e.g. the
        # repr of a coroutine) rather than a response body
        response=response_body if isinstance(response_body, (dict, list)) else None,
    )


def _wire_body(body: Any) -> Any:
    """The request body as sent on the wire.

    For providers that use the OpenAI SDK, LiteLLM records the SDK's
    `extra_body` argument as a key, which the SDK merges into the JSON body.
    """
    if isinstance(body, dict) and isinstance(body.get("extra_body"), dict):
        body = {k: v for k, v in body.items() if k != "extra_body"} | body["extra_body"]
    return body
