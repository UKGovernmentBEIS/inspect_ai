import asyncio
import contextlib
import functools
import importlib.util
import inspect
import os
import signal
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from random import random
from types import FrameType
from typing import Awaitable, Callable, Generator, ParamSpec, Sequence, TypeVar
from unittest import mock

import anyio
import pytest
from _pytest.outcomes import OutcomeException, Skipped, XFailed

from inspect_ai import Task, eval, task
from inspect_ai._cli.util import parse_sandbox
from inspect_ai._util._async import unwrap_exception_group
from inspect_ai._util.entrypoints import clear_entry_points_state, ensure_entry_points
from inspect_ai.dataset import Sample
from inspect_ai.event import ModelEvent
from inspect_ai.model import ChatMessage, ModelName, ModelOutput
from inspect_ai.scorer import includes, match
from inspect_ai.solver import Generate, TaskState, generate, solver
from inspect_ai.tool import ToolError
from inspect_ai.util import SandboxEnvironmentSpec, collect
from inspect_ai.util._concurrency import (
    AdaptiveConcurrency,
    AdaptiveConcurrencyController,
    get_or_create_semaphore,
)

F = TypeVar("F", bound=Callable)
P = ParamSpec("P")
R = TypeVar("R")


def _rearm_pytest_timeout() -> None:
    """Re-arm pytest-timeout's signal timer for the next retry attempt.

    When pytest-timeout uses the signal method, SIGALRM fires once and is
    consumed. We need to re-arm it so the next retry attempt also has a
    timeout. We read the original timeout from the SIGALRM handler that
    pytest-timeout installed and re-arm with the same duration.
    """
    if not hasattr(signal, "SIGALRM"):
        return
    # If the current SIGALRM handler is a python function (not SIG_DFL/SIG_IGN),
    # pytest-timeout is active. Re-arm the timer with the same timeout by reading
    # the remaining time — but since it already fired, we need to get the original
    # timeout from the handler's closure.
    try:
        # pytest_timeout stores the settings on the item in the handler closure.
        # The simplest reliable approach: look at the current handler and re-arm
        # using setitimer. We get the timeout from the handler's closure.
        handler = signal.getsignal(signal.SIGALRM)
        if (
            callable(handler)
            and hasattr(handler, "__closure__")
            and handler.__closure__
        ):
            for cell in handler.__closure__:
                try:
                    val = cell.cell_contents
                    if hasattr(val, "timeout"):
                        signal.setitimer(signal.ITIMER_REAL, val.timeout)
                        return
                except ValueError:
                    continue
    except (ImportError, Exception):
        pass


def flaky_retry(
    max_retries: int,
    item: pytest.Item | None = None,
    deadline: float = 800,
) -> Callable[[F], F]:
    """
    Decorator to retry flaky tests up to max_retries times.

    Deliberate test outcomes -- ``pytest.skip()`` and ``pytest.xfail()`` --
    are re-raised immediately rather than retried.

    **Use with discretion and as a last resort.** This decorator should only be used
    for tests that require specific model behavior to trigger the code under test,
    where the flakiness is due to inherent non-determinism in model responses
    rather than bugs in our code.

    Before using this decorator, consider:
    - Can the test be made more deterministic?
    - Is the flakiness due to a bug that should be fixed?
    - Can more lenient assertions be used?

    Args:
        max_retries: Maximum number of retry attempts
        item: The collected pytest item, when known (conftest's auto-wrap
            passes it). A test whose item carries an ``xfail`` marker -- even
            one added during fixture setup -- fails without retrying: the
            failure is expected, and a flaky pass on a retry would surface as
            a hard ``XPASS(strict)`` failure.
        deadline: Seconds allowed for all attempts together. No retry starts
            once it is spent, and the last error is raised. An async attempt
            still running at the deadline is cancelled, and fails with
            ``TimeoutError`` even if it absorbs the cancellation and returns.
            The default sets an 800 s budget for cooperative async test
            bodies, under the scheduled live-test run's 900 s
            pytest-timeout, which otherwise kills the xdist worker.
            Cancellation takes effect at checkpoints; blocking code and
            shielded cleanup can exceed this budget. Fixture setup and
            teardown are outside it. A sync attempt cannot be cancelled and
            runs to completion, so sync retries can still outlast the
            worker timeout.

    Returns:
        Decorated test function that retries on failure
    """

    def expected_to_fail() -> bool:
        return item is not None and item.get_closest_marker("xfail") is not None

    def decorator(func: F) -> F:
        if asyncio.iscoroutinefunction(func):

            @functools.wraps(func)
            async def async_wrapper(*args, **kwargs):
                end = anyio.current_time() + deadline
                last_exception = None
                for attempt in range(max_retries + 1):
                    deadline_scope = anyio.CancelScope(deadline=end)
                    # kept as the deadline error's cause, so its traceback
                    # shows where the attempt was blocked
                    cancelled: BaseException | None = None
                    try:
                        with deadline_scope:
                            try:
                                result = await func(*args, **kwargs)
                            except anyio.get_cancelled_exc_class() as ex:
                                cancelled = ex
                                raise
                        # an attempt can absorb the cancellation (or shield
                        # it) and still return; past the deadline it fails
                        if deadline_scope.cancel_called or anyio.current_time() >= end:
                            raise TimeoutError(
                                f"flaky_retry deadline of {deadline}s spent "
                                f"during attempt {attempt + 1}"
                            ) from cancelled
                        return result
                    except (Skipped, XFailed):
                        # pytest.skip()/xfail() are deliberate outcomes, not
                        # flakiness -- honor them without retrying
                        raise
                    except (Exception, OutcomeException) as e:
                        last_exception = e
                        if (
                            attempt < max_retries
                            and not expected_to_fail()
                            and not deadline_scope.cancel_called
                        ):
                            _rearm_pytest_timeout()
                            # checked last, so no attempt starts past the deadline
                            if anyio.current_time() < end:
                                continue
                        raise last_exception

            async_wrapper._flaky_retry = True  # type: ignore[attr-defined]
            return async_wrapper  # type: ignore

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            end = time.monotonic() + deadline
            last_exception = None
            for attempt in range(max_retries + 1):
                try:
                    return func(*args, **kwargs)
                except (Skipped, XFailed):
                    # pytest.skip()/xfail() are deliberate outcomes, not
                    # flakiness -- honor them without retrying
                    raise
                except (Exception, OutcomeException) as e:
                    last_exception = e
                    if attempt < max_retries and not expected_to_fail():
                        _rearm_pytest_timeout()
                        # checked last, so no attempt starts past the deadline
                        if time.monotonic() < end:
                            continue
                    raise last_exception

        wrapper._flaky_retry = True  # type: ignore[attr-defined]
        return wrapper  # type: ignore

    return decorator


def with_timeout(
    seconds: float,
) -> Callable[[Callable[P, Awaitable[R]]], Callable[P, Awaitable[R]]]:
    """Decorator that enforces a per-call timeout on an async test function.

    Cancels the coroutine via ``anyio.fail_after`` at the next checkpoint,
    raising ``TimeoutError``. Async-only — all tests that need timeout
    enforcement in this repo are async.
    """

    def decorator(func: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
        @functools.wraps(func)
        async def async_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            with anyio.fail_after(seconds):
                return await func(*args, **kwargs)

        async_wrapper._has_default_timeout = True  # type: ignore[attr-defined]
        return async_wrapper

    return decorator


def setenv_if_unset(name: str, value: str) -> None:
    """Set an environment variable unless it already has a non-empty value.

    Unlike `os.environ.setdefault`, this also overrides empty values: CI
    environments sometimes export variables set to "" (e.g. AWS_REGION), and
    an empty region makes anthropic >= 1.0 Bedrock client construction fail.
    """
    if not os.environ.get(name):
        os.environ[name] = value


def skip_if_env_var(var: str, exists=True):
    """
    Pytest mark to skip the test if the var environment variable is not defined.

    Use in combination with `pytest.mark.api` if the environment variable in
    question corresponds to a paid API. For example, see `skip_if_no_openai`.
    """
    condition = (var in os.environ.keys()) if exists else (var not in os.environ.keys())
    return pytest.mark.skipif(
        condition,
        reason=f"Test doesn't work without {var} environment variable defined.",
    )


def skip_if_no_groq(func):
    func._needs_flaky_retry = True
    return pytest.mark.api(skip_if_env_var("GROQ_API_KEY", exists=False)(func))


def skip_if_no_package(package):
    return pytest.mark.skipif(
        importlib.util.find_spec(package) is None,
        reason=f"Test doesn't work without package {package} installed",
    )


def skip_if_no_mcp_package(func):
    return skip_if_no_package("mcp")(func)


def skip_if_no_vllm(func):
    return skip_if_no_package("vllm")(func)


def skip_if_no_transformers(func):
    return skip_if_no_package("transformers")(func)


def skip_if_no_accelerate(func):
    return skip_if_no_package("accelerate")(func)


def skip_if_no_torch(func):
    return skip_if_no_package("torch")(func)


def skip_if_no_transformer_lens(func):
    return skip_if_no_package("transformer_lens")(func)


def skip_if_no_nnterp(func):
    return skip_if_no_package("nnterp")(func)


def no_flaky_retry(func: F) -> F:
    """Run a provider test once, without the flaky retry its skip decorator adds.

    For paid live tests whose attempts are costly. Apply it above the
    provider's `skip_if_no_*` decorator, which opts the test in.
    """
    func.__dict__["_needs_flaky_retry"] = False
    return func


def skip_if_no_openai(func):
    func._needs_flaky_retry = True
    return pytest.mark.api(
        pytest.mark.skipif(
            importlib.util.find_spec("openai") is None
            or os.environ.get("OPENAI_API_KEY") is None,
            reason="Test requires both OpenAI package and OPENAI_API_KEY environment variable",
        )(func)
    )


def skip_if_no_openai_azure(func):
    func._needs_flaky_retry = True
    return pytest.mark.skipif(
        importlib.util.find_spec("openai") is None
        or os.environ.get("AZUREAI_OPENAI_API_KEY") is None
        or os.environ.get("AZUREAI_OPENAI_BASE_URL") is None,
        reason="Test requires both OpenAI package and AZUREAI_OPENAI_API_KEY and AZUREAI_OPENAI_BASE_URL environment variables",
    )(func)


def skip_if_no_openai_bedrock(func):
    func._needs_flaky_retry = True
    return pytest.mark.api(
        pytest.mark.skipif(
            importlib.util.find_spec("openai") is None
            or (
                os.environ.get("BEDROCK_OPENAI_API_KEY") is None
                and os.environ.get("AWS_BEARER_TOKEN_BEDROCK") is None
            ),
            reason="Test requires the OpenAI package and a Bedrock bearer key (BEDROCK_OPENAI_API_KEY or AWS_BEARER_TOKEN_BEDROCK)",
        )(func)
    )


def skip_if_no_mistral_azure(func):
    func._needs_flaky_retry = True
    return pytest.mark.skipif(
        importlib.util.find_spec("mistral") is None
        or os.environ.get("AZUREAI_MISTRAL_BASE_URL") is None,
        reason="Test requires both mistral package and AZUREAI_MISTRAL_BASE_URL environment variable",
    )(func)


def skip_if_no_openai_package(func):
    return skip_if_no_package("openai")(func)


def skip_if_no_openai_reasoning_summaries(func):
    func._needs_flaky_retry = True
    return pytest.mark.api(
        skip_if_env_var("ENABLE_OPENAI_REASONING_SUMMARIES", exists=False)(func)
    )


# model name -> skip reason (None when the account has access); probed once per
# process so stacking the gate on several tests costs a single request.
_openai_model_access: dict[str, str | None] = {}


async def _openai_model_access_error(model: str) -> str | None:
    """Return why the current OpenAI account can't use `model`, or None if it can.

    Access-gated models (e.g. gpt-6-astra) answer the models endpoint with a
    404 `model_not_found` (or a 403) for accounts without entitlement, so
    retrieving the model is a cheap, token-free way to tell access apart from a
    real provider failure. Anything else -- a bad key, a network error, a 404
    from a gateway that doesn't implement the endpoint -- propagates so the
    test fails loudly instead of skipping forever.
    """
    if model not in _openai_model_access:
        import openai

        client = openai.AsyncOpenAI()
        try:
            await client.models.retrieve(model)
            _openai_model_access[model] = None
        except openai.PermissionDeniedError as ex:
            _openai_model_access[model] = _no_access_reason(model, ex)
        except openai.NotFoundError as ex:
            if ex.code != "model_not_found":
                raise
            _openai_model_access[model] = _no_access_reason(model, ex)
        finally:
            await client.close()
    return _openai_model_access[model]


def _no_access_reason(model: str, ex: Exception) -> str:
    return f"OpenAI account has no access to model {model}: {ex}"


def skip_if_no_openai_model(model: str):
    """Skip an async live test at runtime if the OpenAI account can't use `model`.

    Unlike an env-var gate this needs no configuration: an account that gains
    access to the model regains the coverage automatically. Stack it under
    `skip_if_no_openai`, which supplies the `api` marker, flaky retry, and the
    package/key check the probe relies on.
    """

    def decorator(func):
        if not inspect.iscoroutinefunction(func):
            raise TypeError("skip_if_no_openai_model only supports async tests")

        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            reason = await _openai_model_access_error(model)
            if reason is not None:
                pytest.skip(reason)
            return await func(*args, **kwargs)

        return wrapper

    return decorator


def skip_if_no_anthropic(func):
    func._needs_flaky_retry = True
    return pytest.mark.api(skip_if_env_var("ANTHROPIC_API_KEY", exists=False)(func))


def skip_if_no_anthropic_package(func):
    return skip_if_no_package("anthropic")(func)


def skip_if_no_google(func):
    func._needs_flaky_retry = True
    return pytest.mark.api(skip_if_env_var("GOOGLE_API_KEY", exists=False)(func))


def skip_if_no_mistral(func):
    # the mistralai SDK uses asyncio.to_thread internally, so always skip
    # live Mistral tests under trio
    func._needs_flaky_retry = True
    return pytest.mark.api(
        skip_if_env_var("MISTRAL_API_KEY", exists=False)(skip_if_trio(func))
    )


def skip_if_no_mistral_package(func):
    return skip_if_no_package("mistralai")(func)


def skip_if_no_grok(func):
    # gRPC is asyncio-only, so always skip under trio
    func._needs_flaky_retry = True
    return pytest.mark.api(
        skip_if_env_var("GROK_API_KEY", exists=False)(skip_if_trio(func))
    )


def skip_if_no_cloudflare(func):
    func._needs_flaky_retry = True
    return pytest.mark.api(skip_if_env_var("CLOUDFLARE_API_KEY", exists=False)(func))


def skip_if_no_together(func):
    func._needs_flaky_retry = True
    return pytest.mark.api(skip_if_env_var("TOGETHER_API_KEY", exists=False)(func))


def skip_if_no_openrouter(func):
    func._needs_flaky_retry = True
    return pytest.mark.api(skip_if_env_var("OPENROUTER_API_KEY", exists=False)(func))


def skip_if_no_fireworks(func):
    func._needs_flaky_retry = True
    return pytest.mark.api(skip_if_env_var("FIREWORKS_API_KEY", exists=False)(func))


def skip_if_no_moonshot(func):
    func._needs_flaky_retry = True
    return pytest.mark.api(skip_if_env_var("MOONSHOT_API_KEY", exists=False)(func))


def skip_if_no_deepseek(func):
    func._needs_flaky_retry = True
    return pytest.mark.api(skip_if_env_var("DEEPSEEK_API_KEY", exists=False)(func))


def skip_if_no_meta(func):
    func._needs_flaky_retry = True
    has_key = "META_API_KEY" in os.environ or "MODEL_API_KEY" in os.environ
    return pytest.mark.api(
        pytest.mark.skipif(
            not has_key,
            reason="Test doesn't work without META_API_KEY or MODEL_API_KEY defined.",
        )(func)
    )


def skip_if_no_sambanova(func):
    func._needs_flaky_retry = True
    return pytest.mark.api(skip_if_env_var("SAMBANOVA_API_KEY", exists=False)(func))


def skip_if_no_perplexity(func):
    func._needs_flaky_retry = True
    missing_requirements = []
    if importlib.util.find_spec("openai") is None:
        missing_requirements.append("openai package")
    if os.environ.get("PERPLEXITY_API_KEY") is None:
        missing_requirements.append("PERPLEXITY_API_KEY environment variable")

    return pytest.mark.api(
        pytest.mark.skipif(
            len(missing_requirements) > 0,
            reason=f"Test requires: {', '.join(missing_requirements)}",
        )(func)
    )


def skip_if_no_perplexity_package(func):
    return skip_if_no_package("openai")(func)


def skip_if_no_azureai(func):
    func._needs_flaky_retry = True
    return pytest.mark.api(skip_if_env_var("AZUREAI_API_KEY", exists=False)(func))


def skip_if_no_llama_cpp_python(func):
    func._needs_flaky_retry = True
    return pytest.mark.api(
        skip_if_env_var("ENABLE_LLAMA_CPP_PYTHON_TESTS", exists=False)(func)
    )


def skip_if_no_bedrock(func):
    func._needs_flaky_retry = True
    return pytest.mark.api(skip_if_env_var("ENABLE_BEDROCK_TESTS", exists=False)(func))


def skip_if_no_vertex(func):
    func._needs_flaky_retry = True
    return pytest.mark.api(skip_if_env_var("ENABLE_VERTEX_TESTS", exists=False)(func))


def skip_if_no_hf_token(func):
    func._needs_flaky_retry = True
    return pytest.mark.api(skip_if_env_var("HF_TOKEN", exists=False)(func))


def skip_if_github_action(func):
    return skip_if_env_var("GITHUB_ACTIONS", exists=True)(func)


def is_docker_installed() -> bool:
    try:
        return (
            subprocess.run(
                ["docker", "--version"],
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ).returncode
            == 0
        )
    except FileNotFoundError:
        return False


def skip_if_no_docker(func):
    func._needs_flaky_retry = True
    return pytest.mark.skipif(
        not is_docker_installed(), reason="Test doesn't work without Docker installed."
    )(func)


LIVE_SANDBOX_ENV = "INSPECT_TEST_LIVE_SANDBOX"


def live_sandbox() -> SandboxEnvironmentSpec | None:
    """Sandbox override for a test in which a live model's tool calls run in a sandbox.

    Pass it to `eval(sandbox=...)`. Returns `None`, which leaves the task's own
    sandbox in place, unless `INSPECT_TEST_LIVE_SANDBOX` is set. It takes the
    same form as `--sandbox` (e.g. `k8s` or `k8s:values.yaml`), for contributors
    who can't run model-generated commands in a local Docker container.
    """
    return parse_sandbox(os.environ.get(LIVE_SANDBOX_ENV) or None)


def skip_if_no_live_sandbox(func):
    """Skip without Docker, unless `INSPECT_TEST_LIVE_SANDBOX` names another sandbox."""
    func._needs_flaky_retry = True
    return pytest.mark.skipif(
        not os.environ.get(LIVE_SANDBOX_ENV) and not is_docker_installed(),
        reason=f"Test needs Docker installed or {LIVE_SANDBOX_ENV} set.",
    )(func)


def skip_if_async_backend(backend):
    """Skip the given backend variant of an anyio test.

    This is a runtime check using sniffio so it works correctly with anyio's
    parametrised [asyncio]/[trio] variants (unlike pytest.mark.skipif which
    evaluates at collection time before the backend is known).

    For sync functions this is a no-op — they never run under an async backend.
    """
    import sniffio

    def decorator(func):
        if not inspect.iscoroutinefunction(func):
            return func

        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            if sniffio.current_async_library() == backend:
                pytest.skip(f"Test not compatible with {backend} async backend.")
            return await func(*args, **kwargs)

        return wrapper

    return decorator


def collide_murmur3(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every Murmur3 hash the same, so an identity resting on one collides."""
    import mmh3

    monkeypatch.setattr(mmh3, "hash_bytes", lambda *args, **kwargs: bytes(16))
    monkeypatch.setattr(mmh3, "hash64", lambda *args, **kwargs: (0, 0))
    monkeypatch.setattr(mmh3, "hash128", lambda *args, **kwargs: 0)
    monkeypatch.setattr(mmh3, "hash", lambda *args, **kwargs: 0)


def skip_if_trio(func):
    return skip_if_async_backend("trio")(func)


def skip_if_asyncio(func):
    return skip_if_async_backend("asyncio")(func)


def run_example(example: str, model: str):
    example_file = os.path.join("examples", example)
    return eval(example_file, model=model, limit=1)


# The intention of this `simple_task_state` helper is to remove some of the
# boiler plate of creating a task for use in solver checks where we just need
# "some" state. Over time this will likely expand and need to be extracted into
# its own helper file with multiple options.
def simple_task_state(
    choices: list[str] | None = None,
    messages: list[ChatMessage] | None = None,
    model_output: str = "",
) -> TaskState:
    return TaskState(
        choices=choices,
        epoch=0,
        input=[],
        messages=messages if messages is not None else [],
        model=ModelName(model="fake/model"),
        output=ModelOutput.from_content(model="model", content=model_output),
        sample_id=0,
    )


@solver
def file_check(file: str):
    async def solve(state: TaskState, generate: Generate):
        if not Path(file).exists():
            raise FileNotFoundError(f"File {file} does not exist.")

        return state

    return solve


@solver
def failing_solver(rate=0.5):
    async def solve(state: TaskState, generate: Generate):
        value = random()
        if value < rate:
            raise ValueError("Eval failed!")

        return state

    return solve


@task
def failing_task(rate=0.5, samples=1) -> Task:
    dataset: list[Sample] = []
    for _ in range(0, samples):
        dataset.append(Sample(input="Say hello", target="hello"))
    return Task(
        dataset=dataset,
        solver=[failing_solver(rate), generate()],
        scorer=match(),
    )


@solver
def failing_solver_deterministic(should_fail: Sequence[bool]):
    it = iter(should_fail)

    async def solve(state: TaskState, generate: Generate):
        should_fail_this_time = it.__next__()
        if should_fail_this_time:
            raise ValueError("Eval failed!")
        return state

    return solve


@task
def failing_task_deterministic(should_fail: Sequence[bool]) -> Task:
    dataset: list[Sample] = []
    for _ in range(0, len(should_fail)):
        dataset.append(Sample(input="Say hello", target="hello"))
    return Task(
        dataset=dataset,
        plan=[failing_solver_deterministic(should_fail), generate()],
        scorer=match(),
    )


@solver
def failing_once_solver(marker: str, sample_id: int | str):
    """Fail `sample_id` the first time it runs.

    A `marker` file records the failure, so a retry that reloads the task passes.
    """

    async def solve(state: TaskState, generate: Generate):
        if state.sample_id == sample_id and not Path(marker).exists():
            Path(marker).touch()
            raise ValueError("Eval failed!")
        return state

    return solve


@task
def named_scorers_failing_once_task(marker: str) -> Task:
    """A dict-scored task whose second sample fails on the first attempt only."""
    return Task(
        dataset=[
            Sample(input="Say hello", target="hello", id=1),
            Sample(input="Say hello", target="hello", id=2),
        ],
        solver=[failing_once_solver(marker, sample_id=2), generate()],
        scorer={"strict": match(), "loose": includes()},
    )


@task
def changing_named_scorer_failing_once_task(marker: str) -> Task:
    """As `named_scorers_failing_once_task`, with one score whose scorer changes.

    `primary` is `match()` when the task is first made and `includes()` once the
    first attempt has failed, as when a task's code changes between runs.
    """
    return Task(
        dataset=[
            Sample(input="Say hello", target="hello", id=1),
            Sample(input="Say hello", target="hello", id=2),
        ],
        solver=[failing_once_solver(marker, sample_id=2), generate()],
        scorer={"primary": includes() if Path(marker).exists() else match()},
    )


@solver
def sleep_for_solver(seconds: int):
    async def solve(state: TaskState, generate: Generate):
        await anyio.sleep(seconds)
        return state

    return solve


@solver
def identity_solver(arg: int = 0):
    async def solve(state: TaskState, generate: Generate):
        return state

    return solve


def ensure_test_package_installed():
    lock_path = Path(tempfile.gettempdir()) / "inspect-test-package-install.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as lock_file:
        if os.name == "posix":
            import fcntl

            fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            clear_entry_points_state()
            if importlib.util.find_spec("inspect_package") is None:
                raise ImportError
        except ImportError:
            subprocess.check_call(
                [
                    sys.executable,
                    "-m",
                    "pip",
                    "install",
                    "--no-deps",
                    "tests/test_package",
                ]
            )
        finally:
            if os.name == "posix":
                fcntl.flock(lock_file, fcntl.LOCK_UN)
    ensure_entry_points("inspect_package")


@contextlib.contextmanager
def keyboard_interrupt(seconds: int) -> Generator[None, None, None]:
    def handler(signum: int, frame: FrameType | None) -> None:
        raise KeyboardInterrupt

    original_handler = signal.signal(signal.SIGALRM, handler)
    signal.alarm(seconds)

    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, original_handler)


@contextlib.contextmanager
def no_network() -> Generator[tuple[mock.Mock, mock.Mock], None, None]:
    """Fail any DNS lookup or socket connection made inside the block.

    Yields the `socket.getaddrinfo` and `socket.socket.connect` mocks so a test
    can assert that neither was called.
    """
    with (
        mock.patch(
            "socket.getaddrinfo",
            new=mock.Mock(side_effect=AssertionError("unexpected DNS lookup")),
        ) as getaddrinfo,
        mock.patch(
            "socket.socket.connect",
            new=mock.Mock(side_effect=AssertionError("unexpected connection")),
        ) as connect,
    ):
        yield getaddrinfo, connect


async def register_adaptive_controller(
    name: str = "openai/gpt-4", max: int = 100, start: int = 50
) -> AdaptiveConcurrencyController:
    """Register an adaptive connection controller in the concurrency registry.

    Mirrors what a model's first generate does, so control-channel and
    adaptive-connections tests can exercise controller-backed paths without a
    real model. Caller is responsible for registry reset (init_concurrency).
    """
    ctrl = await get_or_create_semaphore(
        name, 10, None, True, AdaptiveConcurrency(min=1, max=max, start=start)
    )
    assert isinstance(ctrl, AdaptiveConcurrencyController)
    return ctrl


async def fail_in_a_group_with_handled_context(outer_cause: bool) -> None:
    """Raise `ExceptionGroup("inner", [RuntimeError("fatal")])` from a task group.

    The group is raised while handling `ToolError("handled context")`, so the
    group's own context is a recoverable error that is not what failed. With
    `outer_cause`, the task group's wrapper also has its own cause, so the
    unwrapped group's context also holds the wrapper.
    """

    async def fail() -> None:
        try:
            raise ToolError("handled context")
        except ToolError:
            raise ExceptionGroup("inner", [RuntimeError("fatal")])

    try:
        await collect(fail())
    except ExceptionGroup as inner:
        if not outer_cause:
            raise
        outer = ExceptionGroup("outer", [inner])
        outer.__cause__ = ValueError("outer cause")
        with unwrap_exception_group():
            raise outer


@contextlib.contextmanager
def preserve_process_display_type() -> Generator[None, None, None]:
    """Restore the process display type that an in-process CLI run sets.

    The CLI records its --display (``--json`` forces "none") as the default
    for later eval calls in the process, so a CLI run in one test would
    otherwise decide the display of a bare eval in a later one.
    """
    from inspect_ai.util import _display

    saved = _display._process_display_type
    try:
        yield
    finally:
        _display._process_display_type = saved


skip_if_link_followed = pytest.mark.skipif(
    not hasattr(os, "O_NOFOLLOW"),
    reason="Windows follows a link at a generated log directory file",
)


def symlink_or_skip(link: Path, target: Path, directory: bool = False) -> None:
    """Make `link` a symbolic link to `target`.

    Skips the test on Windows when this user may not create links (it takes
    administrator rights or Developer Mode).
    """
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError as ex:
        # 1314: a required privilege is not held
        if sys.platform != "win32" or getattr(ex, "winerror", None) != 1314:
            raise
        pytest.skip(f"this Windows user cannot create a symbolic link: {ex}")


def written_text(directory: Path) -> str:
    """Everything written beneath `directory` (zip members included)."""
    text: list[str] = []
    for path in directory.rglob("*"):
        if not path.is_file():
            continue
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as zip:
                text.extend(
                    zip.read(name).decode(errors="replace") for name in zip.namelist()
                )
        else:
            text.append(path.read_bytes().decode(errors="replace"))
    return "\n".join(text)


def recorded_kind(event: ModelEvent) -> str | None:
    """A model call's `origin`, or `"utility"` for an agent turn recorded with `ModelEvent.utility` set."""
    if event.utility:
        assert event.origin == "agent"
        return "utility"
    return event.origin
