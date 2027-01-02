import contextlib
import itertools
import json
import logging
import re
import traceback
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from math import inf, nan
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast
from urllib.parse import unquote, unquote_plus, urlsplit

import anyio
import httpx2
import pytest
from tenacity import wait_none
from test_helpers import fake_sentinel as fake
from test_helpers.service_dispatch import (
    dispatching_service,
    serve_beside_failure_monitor,
)
from test_helpers.stand_in_sidecar import (
    ENDPOINT,
    GEMINI,
    GEMINI_INTERACTIONS,
    GEMINI_STREAM,
    WINDOW,
    StandInSidecar,
    Turn,
)
from test_helpers.utils import recorded_kind, skip_if_trio

from inspect_ai import Task, eval_async
from inspect_ai import eval as inspect_eval
from inspect_ai import score as score_log
from inspect_ai._sentinel._sidecar import _events as events_module
from inspect_ai._sentinel._sidecar._call import INSPECT_HEADERS, SidecarCall
from inspect_ai._sentinel._sidecar._endpoint import (
    REDACTED,
    EvalAccess,
    NoSidecar,
    SentinelProxyError,
    Sidecar,
    SidecarCallError,
    _Client,
    _origin,
    probe,
    proxy_client,
)
from inspect_ai._sentinel._sidecar._events import (
    record_cancelled_call,
    record_sidecar_reports,
)
from inspect_ai._sentinel._sidecar._lookup import (
    RESULT_WAIT,
    Looked,
    ProviderFailure,
    StageOutcome,
    ask_request_result,
    epoch_seconds,
    request_result,
)
from inspect_ai._sentinel._sidecar._received import (
    CancelledCall,
    Judgment,
    ReceivedCall,
    SentinelStep,
    keep_resolved_reviews,
    receiving_call,
    sending,
)
from inspect_ai._sentinel._sidecar._review import (
    FAILED_TRY_HEADER,
    check_reviews,
    finish_paused_call,
    log_reviews,
    warn_reviews_unavailable,
)
from inspect_ai._sentinel._sidecar._sign import model_request_message, sign
from inspect_ai._sentinel._sidecar._stats import (
    AttemptTally,
    parse_sample_totals,
    with_sidecar_stats,
)
from inspect_ai._sentinel._sidecar._task import (
    MONITOR_STATE_COPY,
    SDK_DEBUG_LOGGERS,
    SampleFacts,
    TaskFacts,
    TaskSidecars,
    _redact_eval_tokens,
    task_sidecars,
)
from inspect_ai._sentinel._stats import restore_sentinel_stats, sample_resumed
from inspect_ai._util import logger as inspect_logger
from inspect_ai._util._async import tg_collect
from inspect_ai._util.exception import SampleRefusedError, TerminateSampleError
from inspect_ai.agent import AgentState, react
from inspect_ai.agent._bridge.sandbox.service import (
    _forward_provider_errors,
    generate_anthropic,
)
from inspect_ai.agent._bridge.sandbox.types import SandboxAgentBridge
from inspect_ai.agent._bridge.util import bridge_model_generate
from inspect_ai.approval import Approval, ApprovalPolicy, Approver, approver
from inspect_ai.dataset import Sample
from inspect_ai.event import InfoEvent, ModelEvent, SentinelEvent, ToolEvent
from inspect_ai.event._sentinel import SentinelStage
from inspect_ai.log import EvalLog, EvalSample
from inspect_ai.log._samples import sample_active
from inspect_ai.log._sentinel_stats import (
    SentinelHumanReviewCounts,
    SentinelRemoteStats,
    SentinelStats,
    SentinelStepCounts,
    eval_sentinel_stats,
)
from inspect_ai.log._transcript import Transcript, init_transcript, transcript
from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageTool,
    ChatMessageUser,
    GenerateConfig,
    GenerateFilter,
    Model,
    ModelOutput,
    get_model,
)
from inspect_ai.model._model_data.model_data import ModelCost, ModelInfo
from inspect_ai.model._model_info import (
    clear_model_info_cache,
    set_model_cost,
    set_model_info,
)
from inspect_ai.model._providers.util.hooks import HttpxHooks
from inspect_ai.scorer import (
    Score,
    Scorer,
    Target,
    includes,
    mean,
    score,
    scorer,
)
from inspect_ai.solver import Generate, Solver, TaskState, generate, solver, use_tools
from inspect_ai.tool import Tool, ToolCall, ToolChoice, ToolInfo, tool
from inspect_ai.util import LimitExceededError, Store, StoreModel
from inspect_ai.util._limit import UnmeteredCallError, cost_limit

_MODELS = {
    "anthropic": "anthropic/claude-haiku-4-5",
    # no reasoning options, so no side request to check for reasoning summaries
    "openai": "openai/gpt-4.1-mini",
    # the generic OpenAI-compatible provider, which has no address of its own
    "openai-api": "openai-api/together/meta-llama-3",
}


def eval(tasks: Any, **kwargs: Any) -> list[EvalLog]:
    # each test opts in, as an eval that uses a sidecar must; one of the
    # default passes None
    kwargs.setdefault("sentinel_proxy", "auto")
    return inspect_eval(tasks, **kwargs)


@pytest.fixture(autouse=True)
def _nothing_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    # no base URL or credential but the test's own reaches the stand-in
    for name in [
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_AUTH_TOKEN",
        "OPENAI_BASE_URL",
        "TOGETHER_BASE_URL",
        "HF_INFERENCE_PROVIDERS_BASE_URL",
        "VLLM_BASE_URL",
        "INSPECT_EVAL_MODEL_BASE_URL",
        "GOOGLE_BASE_URL",
        "GOOGLE_VERTEX_BASE_URL",
        "VERTEX_BASE_URL",
        "GOOGLE_GEMINI_BASE_URL",
    ]:
        monkeypatch.delenv(name, raising=False)


def _model(
    stand_in: StandInSidecar,
    provider: str = "anthropic",
    base_url: str | None = "http://proxy.test",
) -> Model:
    return get_model(
        _MODELS[provider],
        base_url=base_url,
        api_key="test-key",
        memoize=False,
        http_client=stand_in.http_client(),
    )


async def _send_request(
    sidecars: TaskSidecars,
    sidecar: Sidecar,
    sample: SampleFacts,
    sample_uuid: str,
    attempt: int,
    request_id: str = "irid-1",
    taken_by: StandInSidecar | None = None,
) -> bool:
    # as the HTTP request hook does when a request of the attempt is sent:
    # the sample's registration is made sure of, then the request recorded,
    # and the stand-in `taken_by` took it
    registration = sidecars.attempt_registration(
        sidecar, sample, sample_uuid, attempt, attempt_id=f"attempt_{attempt}"
    )
    fixed = await registration.ensure_registered(sidecar)
    registration.record_request(sidecar, request_id)
    if taken_by is not None:
        taken_by.attempts[sample_uuid] = f"attempt_{attempt}"
    return fixed


async def _probed(model: Model) -> Sidecar | NoSidecar:
    client = await proxy_client(model.api)
    assert client is not None
    return await probe(client)


async def test_a_sidecar_speaks_the_highest_version_both_know() -> None:
    # true is no version, though Python counts it as 1
    info = {"service": "inspect_sentinel", "versions": [True, 1]}

    found = await _probed(_model(StandInSidecar(info=info)))

    assert isinstance(found, Sidecar)
    assert type(found.version) is int


@pytest.mark.parametrize(
    ("provider", "base_url"),
    [("anthropic", "http://proxy.test"), ("openai", "http://proxy.test/v1")],
)
async def test_a_sidecar_behind_the_models_base_url_is_found(
    provider: str, base_url: str
) -> None:
    stand_in = StandInSidecar()

    found = await _probed(_model(stand_in, provider, base_url))

    assert isinstance(found, Sidecar)
    assert (found.origin, found.release) == ("http://proxy.test", "whole")
    # at the proxy's root, not on the end of an OpenAI base URL, and with the
    # credentials the model's calls carry
    [asked] = stand_in.probes
    assert str(asked.url) == "http://proxy.test/sentinel/info"
    assert asked.headers["authorization"] == "Bearer test-key"


@pytest.mark.parametrize(
    ("provider", "base_url", "origin", "proxy_url", "secrets"),
    [
        # each part of the user info, and the Basic authorization httpx sends
        (
            "anthropic",
            "http://user:secret@proxy.test/v1",
            "http://user:secret@proxy.test",
            "http://proxy.test",
            ["secret", "user", "dXNlcjpzZWNyZXQ="],
        ),
        # a token alone, as the user
        (
            "anthropic",
            "http://secret@proxy.test",
            "http://secret@proxy.test",
            "http://proxy.test",
            ["secret"],
        ),
        # a key in the query, or a fragment, of a base URL with no path, which
        # the openai SDK keeps as given
        (
            "openai",
            "http://proxy.test?api_key=secret",
            "http://proxy.test",
            "http://proxy.test",
            ["secret"],
        ),
        (
            "openai",
            "http://proxy.test#secret",
            "http://proxy.test",
            "http://proxy.test",
            ["secret"],
        ),
        # the anthropic SDK's errors show the page, which can repeat them
        (
            "anthropic",
            "http://proxy.test?api_key=secret",
            "http://proxy.test",
            "http://proxy.test",
            ["secret"],
        ),
        (
            "anthropic",
            "http://proxy.test/v1#se%40cret",
            "http://proxy.test",
            "http://proxy.test",
            ["se%40cret", "se@cret"],
        ),
        # a short value inside a longer one, which is repeated form-decoded
        # too, after a `;`, and a name with an empty value
        (
            "anthropic",
            "http://proxy.test?v=9;key=pass9word+two&sk-abc=",
            "http://proxy.test",
            "http://proxy.test",
            ["pass", "word", "two", "sk-abc"],
        ),
        # a value that holds a `;`, as a parser that doesn't split at it reads
        # it, and one decoded as Latin-1
        (
            "anthropic",
            "http://proxy.test?key=pw7;c2VjcmV0IQ==&sig=caf%E9-token",
            "http://proxy.test",
            "http://proxy.test",
            ["c2VjcmV0IQ", "caf\xe9-token"],
        ),
        # a password that isn't ASCII, on a page labelled Windows-1252
        (
            "anthropic",
            "http://agent:p%E2%82%ACss@proxy.test",
            "http://agent:p%E2%82%ACss@proxy.test",
            "http://proxy.test",
            ["p\u20acss", "p\xe2\u201a\xacss"],
        ),
        # a name alone
        (
            "anthropic",
            "http://proxy.test?sk-abc",
            "http://proxy.test",
            "http://proxy.test",
            ["sk-abc"],
        ),
        # a bare query, after which the anthropic SDK puts its slash, has no
        # secret, so nothing else is redacted
        (
            "anthropic",
            "http://proxy.test/v1?",
            "http://proxy.test",
            "http://proxy.test",
            [],
        ),
        # escapes that aren't UTF-8, a byte or a cut-off sequence, repeated as
        # given, in lower case, or decoded with U+FFFD
        (
            "anthropic",
            "http://proxy.test?key=abc%FFdef&sig=ghi%E2%82jkl",
            "http://proxy.test",
            "http://proxy.test",
            ["abc%FFdef", "abc%ffdef", "abc�def", "ghi%e2%82jkl", "ghi�jkl"],
        ),
        # a value that matches one character before another, and an escape
        # repeated in lower case
        (
            "anthropic",
            "http://proxy.test?tag=%3Dd&key=demo%2Ftoken",
            "http://proxy.test",
            "http://proxy.test",
            ["demo", "token"],
        ),
        (
            "anthropic",
            "http://user:secret@[::1]:8080/v1",
            "http://user:secret@[::1]:8080",
            "http://[::1]:8080",
            ["secret"],
        ),
        # repeated percent-encoded, as in the URL, or decoded, as sent
        (
            "anthropic",
            "http://user:se%40cret@proxy.test",
            "http://user:se%40cret@proxy.test",
            "http://proxy.test",
            ["se%40cret", "se@cret"],
        ),
    ],
)
async def test_a_sidecar_is_called_with_the_credentials_its_base_url_holds_and_shown_without_them(
    provider: str, base_url: str, origin: str, proxy_url: str, secrets: list[str]
) -> None:
    # a proxy's error page may repeat the URL Inspect asked for, credentials
    # and all, and its authorization, or the base URL as configured, with its
    # query and fragment, as given or decoded; the anthropic SDK's errors show
    # the page. The proxy
    # fails the first probe, answers the second as a sidecar, and fails the
    # call to the sidecar that probe found.
    asked: list[httpx2.URL] = []

    def echo(request: httpx2.Request) -> httpx2.Response:
        asked.append(request.url)
        if len(asked) == 2:
            return httpx2.Response(
                200, json={"service": "inspect_sentinel", "versions": [1]}
            )
        # and names the user and each query item it rejects
        authorization = request.headers.get("authorization", "")
        items = " ".join(re.split("[&;]", urlsplit(base_url).query))
        repeated = (
            f"{request.url} {base_url} {authorization} {request.url.username} {items}"
        )
        lowered = re.sub("%[0-9A-F]{2}", lambda escape: escape[0].lower(), repeated)
        decoded = [
            unquote(repeated, encoding=encoding, errors="replace")
            for encoding in ("utf-8", "latin-1", "cp1252")
        ]
        page = f"upstream failed for {repeated} ({') ('.join(decoded)}) ({unquote_plus(repeated)}) ({lowered})"
        # the openai SDK's errors show a JSON error's body, and not a page
        if provider == "openai":
            return httpx2.Response(500, json={"error": {"message": page}})
        return httpx2.Response(500, text=page)

    model = get_model(
        _MODELS[provider],
        base_url=base_url,
        api_key="test-key",
        memoize=False,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(echo)),
    )
    client = await proxy_client(model.api)
    assert client is not None

    found = await probe(client)
    assert isinstance(found, NoSidecar)
    sidecar = await probe(client)
    assert isinstance(sidecar, Sidecar)
    assert (sidecar.origin, sidecar.proxy_url) == (origin, proxy_url)
    with pytest.raises(SidecarCallError) as raised:
        await sidecar.call("end_sample", {})

    # each call at the proxy's root, with the credentials and no query
    assert [(_origin(url), url.raw_path) for url in asked] == [
        (origin, b"/sentinel/info"),
        (origin, b"/sentinel/info"),
        (origin, b"/sentinel/v1"),
    ]
    assert proxy_url in found.reason
    # nor anywhere a traceback of the call's error would print
    shown = [found.reason, "".join(traceback.format_exception(raised.value))]
    if provider == "anthropic":
        assert f"{proxy_url}/sentinel/info" in found.reason
        assert f"{proxy_url}/sentinel/v1" in shown[1]
    # each error shows the proxy's page, so that it is the redaction that
    # takes the secrets out
    assert all("upstream failed for" in text for text in shown)
    assert not [secret for secret in secrets if any(secret in text for text in shown)]


class _FalseError(ValueError):
    def __bool__(self) -> bool:
        return False


class _Answer:
    def __init__(self, answer: dict[str, Any]) -> None:
        self.answer = answer

    def json(self) -> dict[str, Any]:
        return self.answer


@pytest.mark.parametrize(
    ("where", "key", "secret", "described"),
    [
        ("message", "abc%FFdef", "abc\udcffdef", "for http://proxy.test?<>"),
        (
            "cause",
            "demo-token",
            "demo-token",
            "denied <- ValueError: for http://proxy.test?<>",
        ),
        # a secret that ends in a space
        (
            "cause",
            "demo-token%20",
            "demo-token ",
            "denied <- ValueError: for http://proxy.test?<>",
        ),
        ("error answer", "demo-token", "demo-token", "denied"),
        # trimmed, as the anthropic SDK trims an error page, of a space that
        # is encoded, or form-encoded
        ("trimmed", "demo-token%20", "demo-token ", "for http://proxy.test?<>"),
        ("trimmed", "demo-token+", "demo-token ", "for http://proxy.test?<>"),
        # raised from an error that is false
        (
            "false cause",
            "demo-token",
            "demo-token",
            "denied <- {false}: for http://proxy.test?<>",
        ),
        (
            "attribute",
            "demo-token",
            "demo-token",
            "Expecting value: line 1 column 1 (char 0)",
        ),
        (
            "hidden context",
            "demo-token",
            "demo-token",
            "Error code: 500 <- ValueError: for http://proxy.test?<>",
        ),
        (
            "note",
            "demo-token",
            "demo-token",
            "denied <- ValueError: upstream failed\nfor http://proxy.test?<>",
        ),
    ],
)
async def test_a_failed_call_to_a_sidecar_names_its_causes_without_a_secret(
    where: str, key: str, secret: str, described: str
) -> None:
    # the error keeps no error it was raised from, which may keep the request,
    # its credentials and the eval's token; it names each, as a traceback
    # does, notes and all. An error may keep a byte that isn't UTF-8 as its
    # surrogate, and an SDK raises its status error `from None`, which hides
    # the HTTP error that names the URL.
    class Failing:
        async def post(self, *args: Any, **kwargs: Any) -> Any:
            repeated = f"for http://proxy.test?key={secret}"
            if where == "message":
                raise ValueError(repeated)
            if where == "cause":
                raise RuntimeError("denied") from ValueError(repeated)
            if where == "trimmed":
                raise ValueError(repeated.strip())
            if where == "false cause":
                raise RuntimeError("denied") from _FalseError(repeated)
            if where == "error answer":
                return _Answer({"error": {"code": -32000, "message": "denied"}})
            if where == "attribute":
                # a message that names no secret, of an error that keeps one
                raise json.JSONDecodeError("Expecting value", repeated, 0)
            if where == "hidden context":
                try:
                    raise ValueError(repeated)
                except ValueError:
                    raise RuntimeError("Error code: 500") from None
            noted = ValueError("upstream failed")
            noted.add_note(repeated)
            raise RuntimeError("denied") from noted

    sidecar = Sidecar(
        "http://proxy.test",
        "whole",
        Failing(),
        base_url=f"http://proxy.test?key={key}",
    )

    # called as the model does after its call failed, while handling that
    # call's error, which keeps the request to the proxy
    with pytest.raises(SidecarCallError) as raised:
        try:
            raise ValueError("http://proxy.test?key=demo-token")
        except ValueError:
            await sidecar.call("end_sample", {})

    false = f"{_FalseError.__module__}.{_FalseError.__qualname__}"
    shown = described.replace("<>", REDACTED).replace("{false}", false)
    assert str(raised.value) == f"The sidecar's end_sample failed: {shown}"
    assert (raised.value.__cause__, raised.value.__context__) == (None, None)


@pytest.mark.parametrize("method", ["eval_call", "answer_question"])
async def test_a_call_before_the_eval_registered_keeps_no_error_it_was_made_in(
    method: str,
) -> None:
    sidecar = Sidecar("http://proxy.test", "whole", None)

    # as the model calls the sidecar, while handling its call's error
    with pytest.raises(SidecarCallError, match="hasn't registered") as raised:
        try:
            raise ValueError("http://proxy.test?key=demo-token")
        except ValueError:
            if method == "eval_call":
                await sidecar.eval_call("end_sample", {})
            else:
                await sidecar.answer_question("q1", "approve", None)

    assert raised.value.__context__ is None


@pytest.mark.parametrize(
    ("value", "repeated"),
    # repeated over itself, and with a `%` that a `%25` spells
    [("aba", "ababa"), ("abc%25", "abc%25")],
)
async def test_a_secret_is_redacted_whole(value: str, repeated: str) -> None:
    class Failing:
        async def post(self, *args: Any, **kwargs: Any) -> Any:
            raise ValueError(repeated)

    sidecar = Sidecar(
        "http://proxy.test",
        "whole",
        Failing(),
        base_url=f"http://proxy.test?key={value}",
    )

    with pytest.raises(SidecarCallError) as raised:
        await sidecar.call("end_sample", {})

    assert str(raised.value) == f"The sidecar's end_sample failed: {REDACTED}"


async def test_a_sidecar_behind_an_openai_compatible_models_base_url_is_found() -> None:
    stand_in = StandInSidecar()

    found = await _probed(_model(stand_in, "openai-api", "http://proxy.test/v1"))

    assert isinstance(found, Sidecar)
    [asked] = stand_in.probes
    assert str(asked.url) == "http://proxy.test/sentinel/info"


@pytest.mark.parametrize("provider", ["anthropic", "openai"])
async def test_a_model_whose_base_url_was_not_set_is_not_probed(
    provider: str,
) -> None:
    stand_in = StandInSidecar()

    assert await proxy_client(_model(stand_in, provider, base_url=None).api) is None


_GOOGLE: dict[str, tuple[str, dict[str, Any]]] = {
    "gemini": ("google/gemini-2.5-flash", {}),
    # with an API key, as Vertex AI's express mode has, and a project and
    # location, which its paths name
    "vertex": (
        "google/vertex/gemini-2.5-flash",
        {"project": "proj", "location": "us-central1"},
    ),
}


def _google_model(
    stand_in: StandInSidecar,
    monkeypatch: pytest.MonkeyPatch,
    backend: str = "gemini",
    base_url: str | None = "http://proxy.test",
    api_key: str | None = "test-key",
    env: dict[str, str] | None = None,
    **model_args: Any,
) -> Model:
    # google-genai takes no HTTP client as a model arg, so the stand-in's is
    # what the model's calls through a sidecar and its calls to the sidecar
    # are sent with
    from inspect_ai._sentinel._sidecar import _http
    from inspect_ai.model._providers import google

    for name in [
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY",
        "VERTEX_API_KEY",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "GOOGLE_GENAI_API_VERSION",
        "GOOGLE_USE_ADC",
    ]:
        monkeypatch.delenv(name, raising=False)
    for name, value in (env or {}).items():
        monkeypatch.setenv(name, value)

    def client(**kwargs: Any) -> httpx2.AsyncClient:
        return stand_in.http_client()

    monkeypatch.setattr(google, "default_async_client", client)
    monkeypatch.setattr(_http, "default_async_client", client)
    name, args = _GOOGLE[backend]
    return get_model(
        name,
        base_url=base_url,
        api_key=api_key,
        memoize=False,
        **(args | model_args),
    )


@pytest.mark.parametrize("backend", ["gemini", "vertex"])
async def test_a_sidecar_behind_a_google_models_base_url_is_found(
    backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inspect_ai._util._async import current_async_backend

    if backend == "vertex" and current_async_backend() == "trio":
        pytest.skip("Google Vertex AI is not supported with the trio async backend.")
    stand_in = StandInSidecar()
    model = _google_model(stand_in, monkeypatch, backend, "http://proxy.test/gemini")

    found = await _probed(model)

    assert isinstance(found, Sidecar)
    assert found.origin == "http://proxy.test"
    [asked] = stand_in.probes
    assert str(asked.url) == "http://proxy.test/sentinel/info"
    assert asked.headers["x-goog-api-key"] == "test-key"
    # the model reaches the sidecar through one client, call after call
    again = await proxy_client(model.api)
    assert again is not None and again.sdk is found.client
    # a model at Google's own address is not probed
    at_google = _google_model(stand_in, monkeypatch, backend, base_url=None)
    assert await proxy_client(at_google.api) is None


class _GoogleToken:
    """Google credentials whose token is fresh, as `google-auth` gives them."""

    valid = True
    token = "adc-token"
    quota_project_id = "quota-project"


async def test_a_google_models_calls_to_a_sidecar_carry_its_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from inspect_ai._util._async import current_async_backend
    from inspect_ai.model._providers import google
    from inspect_ai.model._providers.util import GoogleOAuthCredentials

    stand_in = StandInSidecar()

    async def sent(model: Model) -> dict[str, str]:
        client = await proxy_client(model.api)
        assert client is not None
        stand_in.requests.clear()
        await probe(client)
        [asked] = stand_in.probes
        return {
            name: asked.headers[name]
            for name in ("x-goog-api-key", "authorization", "x-goog-user-project")
            if name in asked.headers
        }

    # an API key google-genai reads from the environment: GEMINI_API_KEY, or
    # GOOGLE_API_KEY before it, as from a `.env` file that `eval()` loaded
    # after the model was made
    model = _google_model(
        stand_in, monkeypatch, api_key=None, env={"GEMINI_API_KEY": "env-key"}
    )
    assert await sent(model) == {"x-goog-api-key": "env-key"}
    monkeypatch.setenv("GOOGLE_API_KEY", "google-key")
    assert await sent(model) == {"x-goog-api-key": "google-key"}
    by_sdk = await _sent_by_google_genai(model, stand_in)
    assert by_sdk.headers["x-goog-api-key"] == "google-key"

    # the bearer token and quota project of OAuth on the Gemini API
    monkeypatch.setattr(
        google,
        "resolve_google_credentials",
        lambda scopes: GoogleOAuthCredentials(_GoogleToken()),
    )
    oauth = _google_model(
        stand_in, monkeypatch, api_key=None, use_adc=True, quota_project_id="billed"
    )
    assert await sent(oauth) == {
        "authorization": "Bearer adc-token",
        "x-goog-user-project": "billed",
    }

    # on Vertex AI without an API key, the token of the credentials it uses
    # (Vertex AI requires asyncio)
    if current_async_backend() != "trio":
        vertex = _google_model(
            stand_in, monkeypatch, "vertex", api_key=None, credentials=_GoogleToken()
        )
        assert await sent(vertex) == {
            "authorization": "Bearer adc-token",
            "x-goog-user-project": "quota-project",
        }


async def test_only_a_google_call_through_a_sidecar_is_sent_with_httpx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # other calls keep google-genai's own transport, aiohttp under asyncio
    model = _google_model(StandInSidecar(), monkeypatch)
    given: list[Any] = []

    class _Built(Exception):
        pass

    def model_client(http_options: Any = None) -> Any:
        given.append(http_options.httpx_async_client)
        raise _Built()

    async def generate() -> None:
        for through_sidecar in (False, True):
            with receiving_call() if through_sidecar else contextlib.nullcontext():
                with pytest.raises(_Built):
                    await model.api.generate(
                        [ChatMessageUser(content="Hi.")], [], "auto", GenerateConfig()
                    )

    monkeypatch.setattr(model.api, "model_client", model_client)
    await generate()
    assert given[0] is None
    assert given[1] is not None

    # an httpx client the HTTP options already carry is the one used
    from inspect_ai.model._providers.google import GoogleGenAIAPI

    assert isinstance(model.api, GoogleGenAIAPI)
    http_options = model.api._http_options
    async with httpx2.AsyncClient() as carried:
        monkeypatch.setattr(
            model.api,
            "_http_options",
            lambda config=None: http_options(config).model_copy(
                update={"httpx_async_client": carried}
            ),
        )
        given.clear()
        await generate()
    assert given == [carried, carried]


async def _sent_by_google_genai(
    model: Model, stand_in: StandInSidecar
) -> httpx2.Request:
    # a model request as google-genai sends it, through the stand-in
    from google.genai.types import HttpOptions

    from inspect_ai.model._providers.google import GoogleGenAIAPI

    api = model.api
    assert isinstance(api, GoogleGenAIAPI)
    client = api.model_client(
        HttpOptions(base_url=api.base_url, httpx_async_client=stand_in.http_client())
    )
    stand_in.requests.clear()
    with contextlib.suppress(Exception):
        await client.aio.models.generate_content(
            model="gemini-2.5-flash", contents="Hi."
        )
    [sent] = stand_in.requests
    return sent


@skip_if_trio
async def test_a_vertex_gateway_is_probed_without_a_token_as_google_genai_sends_it_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # With a base URL that isn't Google's and a project and location only
    # from the environment, google-genai sends Vertex AI requests to an API
    # gateway at the URL, which takes credentials from headers someone set,
    # and sends no token. The probe needs none either.
    from inspect_ai.model._providers import google

    def no_adc(scopes: Any) -> Any:
        raise AssertionError("Application Default Credentials were looked for")

    monkeypatch.setattr(google, "resolve_google_credentials", no_adc)
    stand_in = StandInSidecar()
    model = _google_model(
        stand_in,
        monkeypatch,
        "vertex",
        "http://proxy.test/gateway",
        api_key=None,
        env={
            "GOOGLE_CLOUD_PROJECT": "proj",
            "GOOGLE_CLOUD_LOCATION": "us-central1",
            # google-genai finds no credentials, were it to look
            "GOOGLE_APPLICATION_CREDENTIALS": "/nonexistent/adc.json",
        },
        project=None,
        location=None,
    )

    found = await _probed(model)

    assert isinstance(found, Sidecar)
    [asked] = stand_in.probes
    assert "authorization" not in asked.headers
    sent = await _sent_by_google_genai(model, stand_in)
    assert "authorization" not in sent.headers


@pytest.mark.parametrize(
    ("backend", "variable", "env"),
    [
        ("gemini", "GOOGLE_GEMINI_BASE_URL", {}),
        ("vertex", "GOOGLE_VERTEX_BASE_URL", {}),
        # Inspect's base URL is then empty, which google-genai takes for none
        ("gemini", "GOOGLE_GEMINI_BASE_URL", {"INSPECT_EVAL_MODEL_BASE_URL": ""}),
    ],
    ids=["gemini", "vertex", "an empty INSPECT_EVAL_MODEL_BASE_URL"],
)
async def test_a_sidecar_behind_the_base_url_google_genai_reads_is_found(
    backend: str, variable: str, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # google-genai reads the variable, for each client it makes, where
    # Inspect has no base URL: as where the model was made before `eval()`
    # loaded the `.env` file that sets it
    from inspect_ai._util._async import current_async_backend

    if backend == "vertex" and current_async_backend() == "trio":
        pytest.skip("Google Vertex AI is not supported with the trio async backend.")
    stand_in = StandInSidecar()
    model = _google_model(stand_in, monkeypatch, backend, base_url=None, env=env)
    monkeypatch.setenv(variable, "http://proxy.test/google")

    found = await _probed(model)

    assert isinstance(found, Sidecar)
    assert found.origin == "http://proxy.test"
    sent = await _sent_by_google_genai(model, stand_in)
    assert sent.url.host == "proxy.test"


@skip_if_trio
async def test_vertex_models_with_other_credentials_at_one_address_are_each_probed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # with no API key to tell them apart, a probe refused with one model's
    # credentials says nothing of another's, and holds for its own
    stand_in = StandInSidecar(probe_statuses=[403])
    refused = _GoogleToken()
    first = _google_model(
        stand_in, monkeypatch, "vertex", api_key=None, credentials=refused
    )
    other = _google_model(
        stand_in, monkeypatch, "vertex", api_key=None, credentials=_GoogleToken()
    )
    same = _google_model(
        stand_in, monkeypatch, "vertex", api_key=None, credentials=refused
    )
    sidecars = TaskSidecars("auto", _FACTS)

    assert await sidecars.sidecar(first.api) is None
    assert isinstance(await sidecars.sidecar(other.api), Sidecar)
    assert await sidecars.sidecar(same.api) is None
    assert len(stand_in.probes) == 2


@skip_if_trio
async def test_a_vertex_gateways_refused_probe_leaves_a_model_with_a_token_to_be_probed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # google-genai sends an API gateway no token (a project and location only
    # from the environment), and sends one for Application Default
    # Credentials where both were given: a probe refused without a token says
    # nothing of one sent with a token
    from inspect_ai.model._providers import google
    from inspect_ai.model._providers.util import GoogleOAuthCredentials

    monkeypatch.setattr(
        google,
        "resolve_google_credentials",
        lambda scopes: GoogleOAuthCredentials(_GoogleToken()),
    )
    stand_in = StandInSidecar(probe_statuses=[403])
    gateway = _google_model(
        stand_in,
        monkeypatch,
        "vertex",
        api_key=None,
        env={"GOOGLE_CLOUD_PROJECT": "proj", "GOOGLE_CLOUD_LOCATION": "us-central1"},
        project=None,
        location=None,
    )
    with_token = _google_model(stand_in, monkeypatch, "vertex", api_key=None)
    sidecars = TaskSidecars("auto", _FACTS)

    assert await sidecars.sidecar(gateway.api) is None
    assert isinstance(await sidecars.sidecar(with_token.api), Sidecar)
    without, with_one = stand_in.probes
    assert "authorization" not in without.headers
    assert with_one.headers["authorization"] == "Bearer adc-token"


async def test_a_reused_gemini_model_sends_each_proxy_only_its_own_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # google-genai reads GOOGLE_GEMINI_BASE_URL and GEMINI_API_KEY again for
    # each client, so one model, kept from one eval to the next, follows both
    stand_in = StandInSidecar()
    model = _google_model(
        stand_in,
        monkeypatch,
        base_url=None,
        api_key=None,
        env={
            "GOOGLE_GEMINI_BASE_URL": "http://one.test",
            "GEMINI_API_KEY": "key-one",
        },
    )
    earlier = await proxy_client(model.api)
    assert earlier is not None
    await probe(earlier)

    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", "http://two.test")
    monkeypatch.setenv("GEMINI_API_KEY", "key-two")
    later = await proxy_client(model.api)
    assert later is not None
    await probe(later)
    # the earlier eval's client, were anything of it still to call
    await probe(earlier)

    assert [(r.url.host, r.headers["x-goog-api-key"]) for r in stand_in.probes] == [
        ("one.test", "key-one"),
        ("two.test", "key-two"),
        ("one.test", "key-one"),
    ]
    sent = await _sent_by_google_genai(model, stand_in)
    assert (sent.url.host, sent.headers["x-goog-api-key"]) == ("two.test", "key-two")


class _RevokedToken:
    """Google credentials whose token was revoked before it expired, which `google-auth` still takes for valid."""

    token: str | None = "revoked-token"
    quota_project_id = None

    @property
    def valid(self) -> bool:
        return self.token is not None

    def refresh(self, request: Any) -> None:
        self.token = "new-token"


async def test_a_probe_refused_for_a_revoked_google_token_is_sent_again_with_a_new_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a model request refused with a 401 gets a new token and is retried
    # (`GoogleGenAIAPI.should_retry`), so a probe's 401 kept for the task
    # would leave every later call unjudged
    from inspect_ai.model._providers import google
    from inspect_ai.model._providers.util import GoogleOAuthCredentials

    monkeypatch.setattr(
        google,
        "resolve_google_credentials",
        lambda scopes: GoogleOAuthCredentials(_RevokedToken()),
    )
    stand_in = StandInSidecar(probe_statuses=[401])
    oauth = _google_model(stand_in, monkeypatch, api_key=None, use_adc=True)
    sidecars = TaskSidecars("auto", _FACTS)

    assert isinstance(await sidecars.sidecar(oauth.api), Sidecar)
    assert [r.headers["authorization"] for r in stand_in.probes] == [
        "Bearer revoked-token",
        "Bearer new-token",
    ]

    # an API key can't be renewed, so its 401 is the answer
    refused = StandInSidecar(probe_status=401)
    with_key = _google_model(refused, monkeypatch)
    found = await _probed(with_key)
    assert isinstance(found, NoSidecar) and found.definite
    assert len(refused.probes) == 1


class _NoOtherToken:
    """Google credentials that hold a token and nothing to get another with, as `google.oauth2.credentials.Credentials(token=...)` are."""

    token: str | None = "given-token"
    quota_project_id = None

    @property
    def valid(self) -> bool:
        return self.token is not None

    def refresh(self, request: Any) -> None:
        raise RuntimeError("The credentials hold nothing to refresh the token with.")


async def test_a_refused_probe_leaves_a_google_model_the_token_its_calls_are_sent_with(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a proxy with no sidecar may answer the probe with a 401 and take the
    # model's calls, which are sent with the same credentials
    from inspect_ai._util._async import current_async_backend
    from inspect_ai.model._providers import google
    from inspect_ai.model._providers.util import GoogleOAuthCredentials

    # the `credentials` model arg is the caller's, and its 401 is the answer
    # (Vertex AI requires asyncio)
    stand_in = StandInSidecar(probe_status=401)
    if current_async_backend() != "trio":
        given = _NoOtherToken()
        vertex = _google_model(
            stand_in, monkeypatch, "vertex", api_key=None, credentials=given
        )
        found = await _probed(vertex)
        assert isinstance(found, NoSidecar) and found.definite
        assert len(stand_in.probes) == 1
        assert given.token == "given-token"

    # Inspect's own for OAuth on the Gemini API, when no new token is to be had
    own = _NoOtherToken()
    monkeypatch.setattr(
        google, "resolve_google_credentials", lambda scopes: GoogleOAuthCredentials(own)
    )
    oauth = _google_model(stand_in, monkeypatch, api_key=None, use_adc=True)
    found = await _probed(oauth)
    assert isinstance(found, NoSidecar) and not found.definite
    assert own.token == "given-token"


async def test_a_google_sidecar_is_called_with_the_api_key_that_replaced_the_one_it_was_found_with(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # an agent call keeps the sidecar it was begun with, and asks it about
    # the call after a 401 had an API key override replace the model's key
    stand_in = StandInSidecar()
    model = _google_model(stand_in, monkeypatch)
    held = await TaskSidecars("auto", _FACTS).sidecar(model.api)
    assert isinstance(held, Sidecar)

    model.api.api_key = "new-key"
    await model.api.refresh_credentials()
    await held.eval_call("request_result", {"id": "irid-1"})

    assert stand_in.requests[-1].url.path == "/sentinel/v1"
    assert stand_in.requests[-1].headers["x-goog-api-key"] == "new-key"


async def test_a_fetched_error_googles_provider_made_its_own_is_known_by_its_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Google's provider makes a `RuntimeError`, which holds no response, from
    # a 429 for a quota of zero. Fetched for a paused call, it is the
    # provider's error that the sidecar marked, so it is fetched once.
    from inspect_ai.model._providers import google
    from inspect_ai.model._response_headers import (
        ResponseHeaders,
        track_response_headers,
    )

    model = _google_model(StandInSidecar(), monkeypatch)
    quota = "You exceeded your current quota. Quota exceeded for metric: generate_content_free_tier_requests, limit: 0"
    fetches: list[httpx2.Request] = []

    def fetched(request: httpx2.Request) -> httpx2.Response:
        fetches.append(request)
        return httpx2.Response(
            429,
            headers={FAILED_TRY_HEADER: "1"},
            json={
                "error": {"code": 429, "message": quota, "status": "RESOURCE_EXHAUSTED"}
            },
        )

    monkeypatch.setattr(
        google,
        "default_async_client",
        lambda **kwargs: httpx2.AsyncClient(transport=httpx2.MockTransport(fetched)),
    )
    headers = ResponseHeaders()

    async def send_again() -> Any:
        with track_response_headers(headers):
            return await model.api.generate(
                [ChatMessageUser(content="Hi.")], [], "auto", GenerateConfig()
            )

    with receiving_call() as received:
        received.reviewed_request_id = "irid-1"
        received.looked = Looked(
            "awaiting_resend", "provider_error", failure=ProviderFailure(1, 429)
        )
        after = await finish_paused_call(received, send_again, False, headers)

    assert len(fetches) == 1
    assert after.returned_error is not None
    error, _ = after.returned_error
    assert type(error) is RuntimeError and str(error) == quota
    assert received.handled_failures == {1}


async def test_a_named_provider_at_its_own_address_is_not_probed() -> None:
    # a service's own default address is no proxy, only a URL someone set is
    model = get_model("together/meta-llama-3", api_key="test-key", memoize=False)

    assert await proxy_client(model.api) is None


async def test_a_provider_that_passes_its_own_address_as_the_base_url_is_not_probed() -> (
    None
):
    # this provider hands its own default to the base class as the base_url
    # argument, which must not count as a URL someone set
    model = get_model(
        "hf-inference-providers/meta-llama/Llama-3.1-8B-Instruct",
        api_key="test-key",
        memoize=False,
    )

    assert await proxy_client(model.api) is None


async def test_a_vllm_server_someone_named_is_probed_without_starting_one() -> None:
    # the client is built lazily, on the first generate; naming a server
    # resolves it with no server started, so the probe has a client to use
    model = get_model(
        "vllm/meta-llama/Llama-3.1-8B-Instruct",
        base_url="http://proxy.test/v1",
        api_key="test-key",
        memoize=False,
    )

    client = await proxy_client(model.api)

    assert client is not None
    assert str(client.base_url).rstrip("/") == "http://proxy.test/v1"
    assert _origin(client.sdk.base_url) == "http://proxy.test"


async def test_a_named_vllm_server_with_an_adapter_is_resolved_off_the_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # loading the adapter makes blocking requests, so the probe resolves the
    # server as a generate does: in a worker thread, under the server's lock
    import threading

    from inspect_ai.model._providers import vllm

    loaded: list[tuple[bool, bool]] = []

    def stand_in_loading(server: Any, adapter: Any) -> None:
        on_loop = threading.current_thread() is threading.main_thread()
        loaded.append((on_loop, server._init_lock.locked()))

    monkeypatch.setattr(vllm, "get_adapter_rank", lambda adapter: None)
    monkeypatch.setattr(vllm, "ensure_adapter_loaded", stand_in_loading)
    model = get_model(
        "vllm/meta-llama/Llama-3.1-8B-Instruct:an-org/an-adapter",
        base_url="http://proxy.test/v1",
        api_key="test-key",
        memoize=False,
    )

    client = await proxy_client(model.api)

    assert client is not None
    assert loaded == [(False, True)]


async def test_a_second_probe_of_a_model_waits_for_its_adapter_to_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # tasks sharing a model probe it at once; the server counts as resolved
    # only once its adapter is loaded, so the second waits on the lock
    import threading
    from functools import partial

    from inspect_ai.model._providers import vllm

    loading = threading.Event()
    release = threading.Event()

    def stand_in_loading(server: Any, adapter: Any) -> None:
        loading.set()
        release.wait()

    monkeypatch.setattr(vllm, "get_adapter_rank", lambda adapter: None)
    monkeypatch.setattr(vllm, "ensure_adapter_loaded", stand_in_loading)
    model = get_model(
        "vllm/meta-llama/Llama-3.1-8B-Instruct:an-org/another-adapter",
        base_url="http://proxy.test/v1",
        api_key="test-key",
        memoize=False,
    )
    assert isinstance(model.api, vllm.VLLMAPI)
    lock = model.api._server._init_lock
    second_returned: bool | None = None

    async def second_probe() -> None:
        nonlocal second_returned
        await proxy_client(model.api)
        second_returned = not release.is_set()

    # the loader is released however the probes end, inside the group: it
    # waits for the first probe's thread, which waits for the release
    async with anyio.create_task_group() as tg:
        try:
            tg.start_soon(proxy_client, model.api)
            assert await anyio.to_thread.run_sync(partial(loading.wait, 5))
            tg.start_soon(second_probe)
            # the second probe either returns at once, or waits on the lock
            while second_returned is None and not lock.statistics().tasks_waiting:
                await anyio.sleep(0)
        finally:
            release.set()

    assert second_returned is False


@pytest.mark.parametrize("how", ["argument", "environment"])
async def test_an_sglang_server_someone_named_is_probed(
    monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    # SGLang passes the named URL as the service's own too, so the provider
    # says itself where a sidecar may be
    if how == "environment":
        monkeypatch.setenv("SGLANG_BASE_URL", "http://proxy.test/v1")
    model = get_model(
        "sglang/meta-llama/Llama-3.1-8B-Instruct",
        base_url="http://proxy.test/v1" if how == "argument" else None,
        api_key="test-key",
        memoize=False,
    )

    client = await proxy_client(model.api)

    assert client is not None
    assert str(client.base_url).rstrip("/") == "http://proxy.test/v1"
    assert _origin(client.sdk.base_url) == "http://proxy.test"


async def test_an_sglang_server_this_process_started_is_not_probed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # no server was named, so the provider starts one, which can't be behind
    # a proxy; starting it is stood in for
    from inspect_ai.model._providers.sglang import SGLangAPI

    monkeypatch.setattr(
        SGLangAPI,
        "_start_server",
        lambda self, model_path, api_key=None: ("http://localhost:30000/v1", "key"),
    )
    model = get_model(
        "sglang/meta-llama/Llama-3.1-8B-Instruct", api_key="test-key", memoize=False
    )

    assert await proxy_client(model.api) is None


async def test_a_vllm_server_this_process_would_start_is_not_probed() -> None:
    # its own base model: vLLM models sharing one are one server entry, and
    # the named-server test above resolves that entry
    model = get_model(
        "vllm/meta-llama/Llama-3.1-70B-Instruct", api_key="test-key", memoize=False
    )

    assert await proxy_client(model.api) is None
    # nothing was resolved, so no server was started
    assert not hasattr(model.api, "client")


@pytest.mark.parametrize(
    ("provider", "variable"),
    [("anthropic", "ANTHROPIC_BASE_URL"), ("openai", "OPENAI_BASE_URL")],
)
async def test_a_base_url_set_in_the_environment_is_probed(
    monkeypatch: pytest.MonkeyPatch, provider: str, variable: str
) -> None:
    monkeypatch.setenv(variable, "http://proxy.test")
    stand_in = StandInSidecar()

    found = await _probed(_model(stand_in, provider, base_url=None))

    assert isinstance(found, Sidecar)


@pytest.mark.parametrize(
    ("stand_in", "says", "definite"),
    [
        (StandInSidecar(info=None), "has no sidecar", True),
        (StandInSidecar(info={"models": []}), "not as a sidecar", True),
        # the endpoint answered, so no sidecar can be reached there
        (StandInSidecar(probe_status=400), "answered the probe with 400", True),
        (StandInSidecar(probe_status=401), "answered the probe with 401", True),
        (StandInSidecar(probe_status=403), "answered the probe with 403", True),
        (StandInSidecar(probe_status=405), "answered the probe with 405", True),
        # may pass next time
        (StandInSidecar(probe_status=408), "failed", False),
        (StandInSidecar(probe_status=429), "failed", False),
        (StandInSidecar(probe_status=500), "failed", False),
        (StandInSidecar(probe_status=502), "failed", False),
        (StandInSidecar(probe_status=503), "failed", False),
    ],
    ids=[
        "404",
        "not a sidecar",
        "400",
        "401",
        "403",
        "405",
        "408",
        "429",
        "500",
        "502",
        "503",
    ],
)
async def test_an_answer_that_isnt_a_sidecar_finds_none(
    stand_in: StandInSidecar, says: str, definite: bool
) -> None:
    found = await _probed(_model(stand_in))

    assert isinstance(found, NoSidecar)
    assert says in found.reason
    assert found.definite is definite


@pytest.mark.parametrize(
    "failure",
    [httpx2.ConnectError("refused"), httpx2.ConnectTimeout("timed out")],
    ids=["no connection", "timeout"],
)
async def test_a_probe_that_got_no_answer_cant_tell(failure: Exception) -> None:
    def fail(request: httpx2.Request) -> httpx2.Response:
        raise failure

    model = get_model(
        _MODELS["anthropic"],
        base_url="http://proxy.test",
        api_key="test-key",
        memoize=False,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(fail)),
    )

    found = await _probed(model)

    assert isinstance(found, NoSidecar)
    assert found.definite is False


async def test_a_probe_that_cant_tell_is_asked_again_on_the_next_call(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # a proxy still warming up at task start fails the probe once; under
    # `auto` the task runs on, says so once, and finds the sidecar next time
    stand_in = StandInSidecar(probe_statuses=[503, 503])
    model = _model(stand_in)
    sidecars = TaskSidecars("auto", _FACTS)

    with caplog.at_level("WARNING", logger="inspect_ai._sentinel._sidecar"):
        await sidecars.start(model)
        assert await sidecars.sidecar(model.api) is None
        found = await sidecars.sidecar(model.api)

    assert isinstance(found, Sidecar)
    assert len(stand_in.probes) == 3
    warned = [r for r in caplog.records if "probed again" in r.getMessage()]
    assert len(warned) == 1


@pytest.mark.parametrize(
    "stand_in",
    [StandInSidecar(info=None), StandInSidecar(info={"models": []})],
    ids=["404", "not a sidecar"],
)
async def test_a_definite_answer_holds_for_the_task(stand_in: StandInSidecar) -> None:
    model = _model(stand_in)
    sidecars = TaskSidecars("auto", _FACTS)

    await sidecars.start(model)
    assert await sidecars.sidecar(model.api) is None

    assert len(stand_in.probes) == 1


async def test_a_first_registration_presents_a_token_the_eval_made() -> None:
    # so the registration can be sent again with it if its answer is lost
    stand_in = StandInSidecar()
    sidecars = TaskSidecars("auto", _FACTS)

    await sidecars.start(_model(stand_in))

    [registered] = [c for c in stand_in.calls if c["method"] == "register_task"]
    assert isinstance(registered["params"]["token"], str)
    assert len(registered["params"]["token"]) >= 32


async def test_a_first_registration_sent_again_sends_the_same_token() -> None:
    # its answer was lost, so the sidecar may already keep the token
    answers = [{"error": {"code": -32008, "message": "the registrations are full"}}]
    stand_in = StandInSidecar(
        methods={
            "register_task": lambda _: answers.pop(0) if answers else {"fixed": False}
        }
    )
    sidecars = TaskSidecars("auto", _FACTS)
    model = _model(stand_in)

    with pytest.raises(SentinelProxyError):
        await sidecars.sidecar(model.api)
    assert await sidecars.sidecar(model.api) is not None

    first, again = _registered(stand_in, "register_task")
    assert again["token"] == first["token"]
    assert "mac" not in again


@pytest.mark.parametrize(
    ("info", "says"),
    [
        (
            {"service": "inspect_sentinel", "versions": [2, "demo-token"]},
            r"serves versions \[2\] ",
        ),
        # true isn't version 1
        ({"service": "inspect_sentinel", "versions": [True]}, r"serves versions \[\] "),
        (
            {"service": "inspect_sentinel", "versions": [1], "release": "prior-token"},
            "releases replies early",
        ),
    ],
    ids=["an unknown version", "true", "early release"],
)
async def test_a_sidecar_inspect_cant_work_with_is_an_error(
    info: dict[str, Any], says: str
) -> None:
    # and the error repeats no secret the answer holds, nor keeps the error
    # the caller was handling, as the model's failed call through the proxy
    base_url = "http://proxy.test?key=demo-token"
    model = _model(StandInSidecar(info=info), base_url=base_url)
    with pytest.raises(SentinelProxyError, match=says) as raised:
        try:
            raise ValueError(base_url)
        except ValueError:
            await _probed(model)
    assert not {"demo-token", "prior-token"} & set(str(raised.value).split())
    assert "token" not in str(raised.value)
    assert raised.value.__context__ is None


async def test_an_answer_too_deep_to_parse_is_no_sidecar() -> None:
    class TooDeep:
        base_url = "http://proxy.test"

        async def get(self, *args: Any, **kwargs: Any) -> Any:
            return self

        def json(self) -> Any:
            raise RecursionError("maximum recursion depth exceeded")

    found = await probe(_Client(TooDeep(), "http://proxy.test"))

    assert isinstance(found, NoSidecar)
    assert "not as a sidecar" in found.reason


async def test_a_task_that_requires_a_sidecar_fails_without_one() -> None:
    sidecars = TaskSidecars("required", _FACTS)

    with pytest.raises(SentinelProxyError, match="has no sidecar"):
        await sidecars.start(_model(StandInSidecar(info=None)))


async def test_a_task_that_requires_a_sidecar_fails_for_a_model_never_probed() -> None:
    sidecars = TaskSidecars("required", _FACTS)

    with pytest.raises(SentinelProxyError, match="base URL was not set"):
        await sidecars.start(_model(StandInSidecar(), base_url=None))


async def test_an_endpoint_is_probed_once_for_samples_asking_at_once() -> None:
    stand_in = StandInSidecar()
    model = _model(stand_in)
    sidecars = TaskSidecars("auto", _FACTS)

    found = await tg_collect([lambda: sidecars.sidecar(model.api)] * 5)

    assert all(isinstance(sidecar, Sidecar) for sidecar in found)
    assert len(stand_in.probes) == 1


@solver
def _nothing() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        return state

    return solve


def _task() -> Task:
    return Task(dataset=[Sample(input="Hi.")], solver=_nothing())


def test_an_eval_that_requires_a_sidecar_fails_its_task_without_one() -> None:
    [log] = eval(
        _task(),
        model=_model(StandInSidecar(info=None)),
        sentinel_proxy="required",
        display="none",
    )

    assert log.status == "error"
    assert log.error is not None
    assert "A sentinel sidecar is required" in log.error.message
    assert log.eval.config.sentinel_proxy == "required"


def test_an_eval_told_to_look_finds_a_sidecar() -> None:
    stand_in = StandInSidecar()

    [log] = eval(_task(), model=_model(stand_in), sentinel_proxy="auto", display="none")

    assert log.status == "success"
    assert len(stand_in.probes) == 1


@pytest.mark.parametrize("sentinel_proxy", [None, "off"], ids=["not set", "off"])
def test_an_eval_not_told_to_look_sends_nothing_new(sentinel_proxy: Any) -> None:
    stand_in = StandInSidecar()
    task = Task(dataset=[Sample(input="Hi.")], solver=generate())

    [log] = eval(
        task, model=_model(stand_in), sentinel_proxy=sentinel_proxy, display="none"
    )

    # a base URL is set, and still no probe, no registration and no header
    assert log.status == "success"
    assert stand_in.probes == []
    assert stand_in.calls == []
    assert [_context(r) for r in stand_in.model_calls] == [None]


def _registered(stand_in: StandInSidecar, method: str) -> list[dict[str, Any]]:
    return [call["params"] for call in stand_in.calls if call["method"] == method]


def _only_attempt(stand_in: StandInSidecar) -> str:
    # the attempt the stand-in holds for the one sample it was sent calls of
    [attempt] = stand_in.attempts.values()
    return attempt


def _unsigned(params: dict[str, Any]) -> dict[str, Any]:
    # a call's params without the signature the stand-in checked, which
    # changes with the time
    unsigned = dict(params)
    assert isinstance(unsigned.pop("timestamp"), int)
    assert isinstance(unsigned.pop("mac"), str)
    if "close_attempt" in unsigned:
        # which the stand-in checked too, where it closes attempts
        assert isinstance(unsigned.pop("close_mac"), str)
    return unsigned


def test_an_eval_registers_its_task_with_the_sidecar_it_finds() -> None:
    stand_in = StandInSidecar()
    task = Task(
        dataset=[Sample(input="Hi.", id="a"), Sample(input="Bye.", id="b")],
        solver=_nothing(),
        metadata={"desk": "weather"},
        name="weather_desk",
    )

    [log] = eval(task, model=_model(stand_in), sample_id="a", epochs=2, display="none")

    assert log.status == "success"
    # the selected samples' ids and the epochs, and no sample's facts, which
    # are sent before each sample runs; the token is the one the eval made
    [registered] = _registered(stand_in, "register_task")
    assert isinstance(registered.pop("token"), str)
    assert registered == {
        "eval_id": log.eval.eval_id,
        "task": "weather_desk",
        "task_description": None,
        "metadata": {"desk": "weather"},
        "sample_ids": ["a"],
        "epochs": 2,
    }


@pytest.mark.parametrize(
    ("error", "says"),
    [
        (
            {"code": -32001, "message": "no runtime registration"},
            "runs only the tasks its admin registered",
        ),
        (
            {"code": -32008, "message": "already keeps the 1000 tasks"},
            "couldn't register the task",
        ),
    ],
    ids=["refused", "full"],
)
def test_a_task_the_sidecar_wont_register_fails(
    error: dict[str, Any], says: str
) -> None:
    stand_in = StandInSidecar(methods={"register_task": lambda _: {"error": error}})

    [log] = eval(_task(), model=_model(stand_in), display="none")

    assert log.status == "error"
    assert log.error is not None
    assert says in log.error.message
    # under `auto` too: a sidecar was found, so the task needs it


def _sample(sample_id: str | int = 1) -> SampleFacts:
    return SampleFacts(
        sample_id=sample_id,
        sample_description="A rainy day.",
        sample_input=[ChatMessageUser(content="File the report.")],
        metadata={"city": "Philadelphia"},
    )


_FACTS = TaskFacts(
    eval_id="eval_789",
    task="weather_desk",
    task_description=None,
    metadata={},
    sample_ids=[1],
    epochs=2,
)


async def test_a_samples_registration_is_completed_once_for_each_attempt() -> None:
    stand_in = StandInSidecar()
    sidecars = TaskSidecars("auto", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None

    # an attempt's calls, at once
    await tg_collect(
        [lambda: _send_request(sidecars, sidecar, _sample(), "sample_123", 1)] * 3
    )

    [completed] = _registered(stand_in, "complete_registration")
    messages = completed.pop("sample_input")
    assert _unsigned(completed) == {
        "eval_id": "eval_789",
        "task": "weather_desk",
        # the run completing it, which the sidecar holds the facts for
        "sample_uuid": "sample_123",
        "sample_id": 1,
        "sample_description": "A rainy day.",
        "metadata": {"city": "Philadelphia"},
    }
    # chat messages as inspect_ai writes them
    [message] = messages
    assert (message["role"], message["content"]) == ("user", "File the report.")


async def test_a_sample_the_sidecar_wont_take_is_an_error() -> None:
    stand_in = StandInSidecar(
        methods={
            "complete_registration": lambda _: {
                "error": {"code": -32001, "message": "not a registered sample"}
            }
        }
    )
    sidecars = TaskSidecars("auto", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None

    # refused, as a sample that would be refused again, not failed
    with pytest.raises(SampleRefusedError, match="the sample 1 of the task"):
        await _send_request(sidecars, sidecar, _sample(), "sample_123", 1)
    # a refusal isn't a forgotten task: nothing is registered again
    assert len(_registered(stand_in, "register_task")) == 1


async def test_a_sample_the_sidecar_cant_register_is_an_error() -> None:
    # any other failure to register the sample is an error, which a retry
    # may get past
    stand_in = StandInSidecar(
        methods={
            "complete_registration": lambda _: {
                "error": {"code": -32008, "message": "the registration is full"}
            }
        }
    )
    sidecars = TaskSidecars("auto", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None

    with pytest.raises(SentinelProxyError, match="couldn't register the sample 1"):
        await _send_request(sidecars, sidecar, _sample(), "sample_123", 1)


def _forgets_the_task(times: int) -> Callable[[dict[str, Any]], dict[str, Any]]:
    # a sidecar that no longer keeps the task's registration, as after a
    # restart, for its first `times` completions
    forgotten = [times]

    def complete(_: dict[str, Any]) -> dict[str, Any]:
        if forgotten[0] > 0:
            forgotten[0] -= 1
            return {"error": {"code": -32009, "message": "no registration"}}
        return {}

    return complete


async def test_a_task_the_sidecar_forgot_is_registered_again() -> None:
    stand_in = StandInSidecar(methods={"complete_registration": _forgets_the_task(1)})
    sidecars = TaskSidecars("auto", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None

    await _send_request(sidecars, sidecar, _sample(), "sample_123", 1)

    # the task's registration again, as first sent but signed rather than
    # sending the token, then the sample's again
    [first, again] = _registered(stand_in, "register_task")
    first.pop("token")
    assert _unsigned(again) == first
    assert [call["method"] for call in stand_in.calls] == [
        "register_task",
        "complete_registration",
        "register_task",
        "complete_registration",
    ]


async def test_only_a_registration_the_sidecar_holds_no_token_for_sends_it() -> None:
    # the eval's first registration sends its token; a later one is signed
    # with it, and the token goes again only to a sidecar that lost it, as
    # after a restart
    stand_in = StandInSidecar(methods={"complete_registration": _forgets_the_task(1)})
    sidecars = TaskSidecars("auto", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None and sidecar.access is not None
    token = sidecar.access.token

    await _send_request(sidecars, sidecar, _sample(), "epoch_1", 1)
    stand_in.tokens.clear()
    await _send_request(sidecars, sidecar, _sample(), "epoch_2", 1)

    assert [
        (call["method"], call["params"].get("token"), "mac" in call["params"])
        for call in stand_in.calls
    ] == [
        ("register_task", token, False),
        ("complete_registration", None, True),
        # the sidecar lost the task and keeps the token
        ("register_task", None, True),
        ("complete_registration", None, True),
        # the sidecar lost the token
        ("complete_registration", None, True),
        ("register_task", None, True),
        ("register_task", token, False),
        ("complete_registration", None, True),
    ]
    assert stand_in.tokens == {"eval_789": token}


async def test_every_call_for_the_eval_is_signed_and_none_carries_its_token() -> None:
    stand_in = StandInSidecar()
    sidecars = TaskSidecars("auto", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None

    await _send_request(
        sidecars, sidecar, _sample(), "sample_123", 1, taken_by=stand_in
    )
    await sidecars.copy_monitor_state("sample_123", 1, Store())
    await sidecars.end_sample("sample_123")

    # the stand-in checked each signature, with the token the registration
    # sent, and refused none
    calls = stand_in.calls[1:]
    assert [call["method"] for call in calls] == [
        "complete_registration",
        "sample_result",
        "end_sample",
    ]
    assert all(
        (params["eval_id"], "token" in params, isinstance(params["mac"], str))
        == ("eval_789", False, True)
        for params in (call["params"] for call in calls)
    )
    assert stand_in.refused == []


async def test_a_copy_from_a_sidecar_that_names_no_attempt_fails() -> None:
    # a sidecar from before `sample_result` named the attempt it is of: its
    # state may be an earlier attempt's, so it isn't copied
    stand_in = StandInSidecar(
        names_attempt=False, methods={"sample_result": _kept({"Tally:lookups": 1})}
    )
    sidecars = TaskSidecars("auto", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None
    await _send_request(
        sidecars, sidecar, _sample(), "sample_123", 1, taken_by=stand_in
    )
    store = Store()

    with pytest.raises(SentinelProxyError, match="without naming the attempt"):
        await sidecars.copy_monitor_state("sample_123", 1, store)
    assert "Tally:lookups" not in store


async def test_samples_that_find_the_task_lost_at_once_register_it_again_once() -> None:
    # every sample's first completion finds the sidecar lost the task and the
    # eval's token, as after a restart
    stand_in = StandInSidecar()
    sidecars = TaskSidecars("auto", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None
    stand_in.tokens.clear()

    def complete(uuid: str) -> Callable[[], Awaitable[bool]]:
        return lambda: _send_request(sidecars, sidecar, _sample(), uuid, 1)

    await tg_collect([complete(uuid) for uuid in ["sample_1", "sample_2", "sample_3"]])

    # registered again by one, signed and then with the token once the
    # sidecar says it holds none, which the others wait for
    registered = _registered(stand_in, "register_task")
    assert ["token" in params for params in registered] == [True, False, True]
    assert len(_registered(stand_in, "complete_registration")) == 6


@pytest.mark.parametrize(
    "lost",
    [
        {"code": -32010, "message": "the timestamp is 400 seconds off"},
        {"code": -32008, "message": "the registration is full"},
    ],
    ids=["unauthorized", "full"],
)
async def test_a_signed_registration_refused_otherwise_doesnt_send_the_token(
    lost: dict[str, Any],
) -> None:
    calls: list[str] = []

    def register(params: dict[str, Any]) -> dict[str, Any]:
        calls.append("token" if "token" in params else "mac")
        return {"fixed": False} if len(calls) == 1 else {"error": lost}

    stand_in = StandInSidecar(
        methods={
            "register_task": register,
            "complete_registration": _forgets_the_task(1),
        }
    )
    sidecars = TaskSidecars("auto", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None

    with pytest.raises(SentinelProxyError):
        await _send_request(sidecars, sidecar, _sample(), "sample_123", 1)

    assert calls == ["token", "mac"]


_UNAUTHORIZED = {"error": {"code": -32010, "message": "another token"}}


def test_a_task_a_sidecar_keeps_another_token_for_fails() -> None:
    stand_in = StandInSidecar(methods={"register_task": lambda _: _UNAUTHORIZED})

    [log] = eval(_task(), model=_model(stand_in), display="none")

    assert log.status == "error"
    assert log.error is not None
    assert "keeps another token for this eval" in log.error.message


@pytest.mark.parametrize(
    "echo", ["an http error", "a json-rpc error"], ids=["http error", "rpc error"]
)
@pytest.mark.parametrize("sentinel_proxy", ["auto", "required"])
def test_an_error_that_repeats_a_registration_never_reports_the_eval_token(
    echo: str, sentinel_proxy: Any, caplog: pytest.LogCaptureFixture
) -> None:
    # A proxy's error page, or an error the endpoint answers, may repeat the
    # request it refused, and a first registration's request holds the eval's
    # token. Neither the task's error nor its traceback, which prints the
    # errors an error is chained to, nor anything logged, holds the token.
    if echo == "an http error":
        stand_in = StandInSidecar(echoed={"register_task": 400})
    else:
        stand_in = StandInSidecar(
            methods={
                "register_task": lambda params: {
                    "error": {"code": -32000, "message": json.dumps(params)}
                }
            }
        )

    with caplog.at_level(logging.DEBUG):
        [log] = eval(
            _task(),
            model=_model(stand_in),
            sentinel_proxy=sentinel_proxy,
            display="none",
        )

    [registration] = _registered(stand_in, "register_task")
    token = registration["token"]
    assert len(token) >= 32
    assert log.status == "error"
    assert log.error is not None
    reported = log.model_dump_json()
    assert token not in reported
    assert "<redacted>" in log.error.message
    assert not any(token in record.getMessage() for record in caplog.records)
    assert not any(
        token in str(record.exc_info[1]) for record in caplog.records if record.exc_info
    )


def test_a_sample_whose_results_a_sidecar_wont_give_fails() -> None:
    stand_in = StandInSidecar(
        turns=[Turn(text="Sunny.")],
        methods={"request_result": lambda _: _UNAUTHORIZED},
    )

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=_model(stand_in),
        display="none",
    )

    assert log.samples is not None
    error = log.samples[0].error
    assert error is not None
    assert "won't say what it decided" in error.message


def test_every_reply_through_a_sidecar_is_looked_up() -> None:
    stand_in = StandInSidecar(
        turns=[Turn(text="Sunny.", judgment={"outcome": "proceed", "steps": []})]
    )

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=_model(stand_in),
        display="none",
    )

    assert log.status == "success"
    # a reply never carries what was decided, so it is always asked for
    [call] = stand_in.model_calls
    assert _looked_up(stand_in) == [call.headers["x-irid"]]


async def test_an_unauthorized_call_is_not_sent_again() -> None:
    stand_in = StandInSidecar(methods={"end_sample": lambda _: _UNAUTHORIZED})
    sidecars = TaskSidecars("auto", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None

    with pytest.raises(SidecarCallError):
        await sidecar.eval_call("end_sample", {"sample_uuid": "sample_123"})

    assert len(_registered(stand_in, "end_sample")) == 1


def test_a_refusal_the_sample_fails_on_is_looked_up_first() -> None:
    # the judgment is recorded before the sample fails on the refusal
    stand_in = StandInSidecar(
        turns=[
            Turn(
                text="I can't help.",
                stop_reason="refusal",
                judgment={"outcome": "proceed", "steps": []},
            )
        ]
    )

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=_model(stand_in),
        display="none",
        fail_on_refusal=True,
    )

    [call] = stand_in.model_calls
    assert _looked_up(stand_in) == [call.headers["x-irid"]]
    assert log.samples is not None
    error = log.samples[0].error
    assert error is not None
    assert "refus" in error.message.lower()


async def test_a_task_the_sidecar_forgets_again_is_an_error() -> None:
    stand_in = StandInSidecar(methods={"complete_registration": _forgets_the_task(2)})
    sidecars = TaskSidecars("auto", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None

    with pytest.raises(SentinelProxyError, match="couldn't register the sample 1"):
        await _send_request(sidecars, sidecar, _sample(), "sample_123", 1)
    # registered again once, not on and on
    assert len(_registered(stand_in, "register_task")) == 2


async def test_each_epoch_and_retry_completes_the_samples_registration_again() -> None:
    stand_in = StandInSidecar()
    sidecars = TaskSidecars("auto", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None

    # the first epoch, its retry, and the second epoch
    for sample_uuid, attempt in [("epoch_1", 1), ("epoch_1", 2), ("epoch_2", 1)]:
        await _send_request(sidecars, sidecar, _sample(), sample_uuid, attempt)

    assert len(_registered(stand_in, "complete_registration")) == 3


async def test_a_later_epoch_registers_a_task_the_sidecar_lost_again() -> None:
    # the sidecar loses the task, as on a restart, after the sample's first
    # epoch completed its registration
    lost = [False]

    def complete(_: dict[str, Any]) -> dict[str, Any]:
        if lost[0]:
            lost[0] = False
            return {"error": {"code": -32009, "message": "no registration"}}
        return {}

    stand_in = StandInSidecar(methods={"complete_registration": complete})
    sidecars = TaskSidecars("auto", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None
    await _send_request(sidecars, sidecar, _sample(), "epoch_1", 1)

    lost[0] = True
    await _send_request(sidecars, sidecar, _sample(), "epoch_2", 1)

    assert len(_registered(stand_in, "register_task")) == 2
    assert len(_registered(stand_in, "complete_registration")) == 3


async def test_an_attempt_completes_its_registration_again_once_its_task_was_registered_again() -> (
    None
):
    # The sidecar holds a sample's facts while a run that named itself is in
    # progress. It loses the task after one sample completed its registration,
    # and another sample, finding it lost, registers it again.
    lost = [False]

    def complete(_: dict[str, Any]) -> dict[str, Any]:
        if lost[0]:
            lost[0] = False
            return {"error": {"code": -32009, "message": "no registration"}}
        return {}

    stand_in = StandInSidecar(methods={"complete_registration": complete})
    sidecars = TaskSidecars("auto", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None
    await _send_request(sidecars, sidecar, _sample(), "sample_a", 1)
    lost[0] = True
    await _send_request(sidecars, sidecar, _sample(), "sample_b", 1)

    # the first sample's next calls: its completion was for the registration
    # the sidecar lost, so it is sent again, once
    for sample_uuid in ["sample_a", "sample_a", "sample_b"]:
        await _send_request(sidecars, sidecar, _sample(), sample_uuid, 1)

    completed = _registered(stand_in, "complete_registration")
    assert [params["sample_uuid"] for params in completed] == [
        "sample_a",
        # refused, and sent again once the task is registered again
        "sample_b",
        "sample_b",
        "sample_a",
    ]


async def test_a_completion_on_its_way_when_the_task_is_registered_again_is_sent_again() -> (
    None
):
    held: list[EvalAccess] = []

    def complete(_: dict[str, Any]) -> dict[str, Any]:
        if held:
            # answered after the eval began to register the task again, for
            # another sample: the sidecar may have lost this registration
            # with the task it lost, so the same request sends it again
            held.pop().registrations_begun += 1
        return {}

    stand_in = StandInSidecar(methods={"complete_registration": complete})
    sidecars = TaskSidecars("auto", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None and sidecar.access is not None
    held.append(sidecar.access)

    for _ in range(2):
        await _send_request(sidecars, sidecar, _sample(), "sample_123", 1)

    assert len(_registered(stand_in, "complete_registration")) == 2


async def test_an_attempt_sends_again_what_it_first_sent() -> None:
    stand_in = StandInSidecar()
    sidecars = TaskSidecars("auto", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None and sidecar.access is not None
    message = ChatMessageUser(content="File the report.")
    sample = _sample()._replace(
        sample_input=[message], metadata={"desk": {"city": "Tokyo"}}
    )
    await _send_request(sidecars, sidecar, sample, "sample_123", 1)

    # The task is registered again, as when another of its models' endpoints
    # is found at the same sidecar. The sample's input and metadata have
    # changed since, in place.
    sidecar.access.registrations_begun += 1
    message.content = "Shred the report."
    sample.metadata["desk"]["city"] = "Oslo"
    await _send_request(sidecars, sidecar, sample, "sample_123", 1)

    first, again = _registered(stand_in, "complete_registration")
    assert _unsigned(again) == _unsigned(first)
    assert first["metadata"] == {"desk": {"city": "Tokyo"}}


def test_each_of_an_attempts_models_makes_sure_of_the_registration_with_its_own_credentials() -> (
    None
):
    stand_in = StandInSidecar()
    # another model reaches the same sidecar, through a client of its own
    # and with other credentials
    other = get_model(
        _MODELS["anthropic"],
        base_url="http://proxy.test",
        api_key="other-key",
        memoize=False,
        http_client=stand_in.http_client(),
    )

    @solver
    def calls_both_models() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            state = await generate(state)
            # Finding the sidecar behind this model registers the task with
            # it again, so the attempt's registration is sent again, with
            # this model's request.
            await other.generate("Hi again.")
            return state

        return solve

    task = Task(dataset=[Sample(input="Hi.")], solver=calls_both_models())

    [log] = eval(task, model=_model(stand_in), sentinel_proxy="auto", display="none")

    assert log.status == "success"
    credentials = [
        request.headers["authorization"]
        for request in stand_in.requests
        if request.url.path == "/sentinel/v1"
        and json.loads(request.content)["method"] == "complete_registration"
    ]
    assert [given.split()[-1] for given in credentials] == ["test-key", "other-key"]


@pytest.mark.parametrize("restarted", [True, False])
async def test_an_attempt_a_restarted_sidecar_had_begun_judging_isnt_scored_on_what_it_holds_since(
    restarted: bool,
) -> None:
    lost = [False]

    def complete(_: dict[str, Any]) -> dict[str, Any]:
        if lost[0]:
            lost[0] = False
            return {"error": {"code": -32009, "message": "no registration"}}
        return {}

    stand_in = StandInSidecar(
        methods={
            "complete_registration": complete,
            "sample_result": _kept({"Tally:lookups": 1}),
        }
    )
    sidecars = TaskSidecars("required", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None
    await _send_request(sidecars, sidecar, _sample(), "sample_a", 1, taken_by=stand_in)
    if restarted:
        # the sidecar loses the eval's token, and with it all it held of the
        # eval: the monitor state of the first sample's calls it had judged
        stand_in.tokens.clear()
    else:
        # the task's registration expires alone, which loses none of that
        lost[0] = True

    # another sample finds the task lost and registers it again, and the
    # first sample goes on, completing its registration again
    await _send_request(sidecars, sidecar, _sample(2), "sample_b", 1, taken_by=stand_in)
    await _send_request(sidecars, sidecar, _sample(), "sample_a", 1, taken_by=stand_in)
    first, other = Store(), Store()

    if restarted:
        # what a restarted sidecar holds of the first sample began after the
        # restart, so the sample isn't scored on it
        with pytest.raises(SentinelProxyError, match="lost the sample partway"):
            await sidecars.copy_monitor_state("sample_a", 1, first)
    else:
        await sidecars.copy_monitor_state("sample_a", 1, first)
    await sidecars.copy_monitor_state("sample_b", 1, other)

    assert first.get(MONITOR_STATE_COPY)["copied"] is not restarted
    assert first.get("Tally:lookups") == (None if restarted else 1)
    # the sample that registered the task again had lost nothing
    assert other.get(MONITOR_STATE_COPY)["copied"] is True


async def test_a_restart_whose_registrations_answer_is_lost_still_isnt_scored_on() -> (
    None
):
    lose_answer = [False]

    def register(params: dict[str, Any]) -> dict[str, Any]:
        if lose_answer[0] and "token" in params:
            # the sidecar takes the registration, and its answer never arrives
            lose_answer[0] = False
            stand_in.tokens[params["eval_id"]] = params["token"]
            raise httpx2.ReadError("the connection was lost")
        return {}

    stand_in = StandInSidecar(
        methods={
            "register_task": register,
            "sample_result": _kept({"Tally:lookups": 1}),
        }
    )
    sidecars = TaskSidecars("required", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None
    await _send_request(sidecars, sidecar, _sample(), "sample_a", 1)

    # the sidecar restarts, and the sample that finds the task lost never
    # hears that the sidecar took it again
    stand_in.tokens.clear()
    lose_answer[0] = True
    with pytest.raises(SentinelProxyError, match="couldn't register the task"):
        await _send_request(sidecars, sidecar, _sample(2), "sample_b", 1)
    # its retry finds the task registered, as does the first sample's next call
    await _send_request(sidecars, sidecar, _sample(2), "sample_b", 2)
    await _send_request(sidecars, sidecar, _sample(), "sample_a", 1)

    # the first sample completed its registration again, for the sidecar that
    # lost it, and isn't scored on what that sidecar holds since
    completed = _registered(stand_in, "complete_registration")
    assert [params["sample_uuid"] for params in completed][-2:] == [
        "sample_b",
        "sample_a",
    ]
    store = Store()
    with pytest.raises(SentinelProxyError, match="lost the sample partway"):
        await sidecars.copy_monitor_state("sample_a", 1, store)
    assert store.get(MONITOR_STATE_COPY)["copied"] is False


@pytest.mark.parametrize("answer", ["arrives", "is lost"])
async def test_a_sample_that_first_sends_while_a_restarts_registration_is_on_its_way_waits_and_lost_nothing(
    answer: str,
) -> None:
    restarted = [False]
    taken, answered = anyio.Event(), anyio.Event()

    def register(params: dict[str, Any]) -> dict[str, Any]:
        if restarted[0] and "token" in params:
            # the sidecar takes the registration, and its answer is slow to
            # arrive, or never does
            restarted[0] = False
            taken.set()
            stand_in.answer_after = answered
            stand_in.answer_lost = answer == "is lost"
        return {}

    stand_in = StandInSidecar(
        methods={
            "register_task": register,
            "sample_result": _kept({"Tally:lookups": 1}),
        }
    )
    sidecars = TaskSidecars("required", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None
    await _send_request(sidecars, sidecar, _sample(), "sample_a", 1)
    stand_in.tokens.clear()
    restarted[0] = True
    failed: list[Exception] = []

    async def finds_the_task_lost() -> None:
        try:
            await _send_request(sidecars, sidecar, _sample(2), "sample_b", 1)
        except SentinelProxyError as ex:
            failed.append(ex)

    def registered_for(sample_uuid: str) -> int:
        completed = _registered(stand_in, "complete_registration")
        return [params["sample_uuid"] for params in completed].count(sample_uuid)

    async with anyio.create_task_group() as tg:
        # one sample finds the task lost, and registers it again
        tg.start_soon(finds_the_task_lost)
        await taken.wait()
        # Another sends its first request while that registration is on its
        # way. Its own could reach the sidecar first, and be lost to the one
        # replacing what the sidecar holds, so it waits.
        tg.start_soon(_send_request, sidecars, sidecar, _sample(3), "sample_c", 1)
        await anyio.wait_all_tasks_blocked()
        assert registered_for("sample_c") == 0
        answered.set()

    # the sample that registered the task fails where the answer never came
    assert len(failed) == (1 if answer == "is lost" else 0)
    # The waiting sample's registration is sent once the task's is over,
    # however it ended. All the sidecar judges of it comes after the restart.
    assert registered_for("sample_c") == 1
    store = Store()
    stand_in.attempts["sample_c"] = "attempt_1"
    await sidecars.copy_monitor_state("sample_c", 1, store)
    assert store.get(MONITOR_STATE_COPY)["copied"] is True
    assert store.get("Tally:lookups") == 1


async def test_a_samples_registration_waits_for_a_registration_of_the_task_and_is_sent_once() -> (
    None
):
    registering = [False]
    taken, answered = anyio.Event(), anyio.Event()

    def register(_: dict[str, Any]) -> dict[str, Any]:
        if registering[0]:
            taken.set()
            stand_in.answer_after = answered
        return {}

    stand_in = StandInSidecar(methods={"register_task": register})
    sidecars = TaskSidecars("auto", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None
    # another of the task's models, with other credentials, reaches the same
    # sidecar, so the task is registered with it again
    other = get_model(
        _MODELS["anthropic"],
        base_url="http://proxy.test",
        api_key="other-key",
        memoize=False,
        http_client=stand_in.http_client(),
    )
    registering[0] = True
    registration = sidecars.attempt_registration(
        sidecar, _sample(), "sample_123", 1, attempt_id="attempt_1"
    )

    async with anyio.create_task_group() as tg:
        tg.start_soon(sidecars.sidecar, other.api)
        await taken.wait()
        # A request of a sample is sent while that registration is on its
        # way. The sample's registration could reach the sidecar first, and
        # be lost to the one replacing what the sidecar holds, so it waits.
        tg.start_soon(registration.ensure_registered, sidecar)
        await anyio.wait_all_tasks_blocked()
        assert _registered(stand_in, "complete_registration") == []
        answered.set()

    # sent once the task's registration was over, and by no request after
    for _ in range(2):
        await registration.ensure_registered(sidecar)

    assert len(_registered(stand_in, "complete_registration")) == 1


async def test_a_restart_loses_the_sample_whose_request_was_sent_and_not_the_one_waiting_to_send() -> (
    None
):
    stand_in = StandInSidecar(methods={"sample_result": _kept({"Tally:lookups": 1})})
    sidecars = TaskSidecars("required", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None
    # Two samples each prepare a call. One's request is sent, and the
    # other's waits for a connection.
    waiting_sample = _sample()._replace(metadata={"desk": {"city": "Tokyo"}})
    for sample_uuid, sample in [
        ("sample_sent", _sample()),
        ("sample_waiting", waiting_sample),
    ]:
        sidecars.attempt_registration(
            sidecar, sample, sample_uuid, 1, attempt_id="attempt_1"
        )
    await _send_request(
        sidecars, sidecar, _sample(), "sample_sent", 1, taken_by=stand_in
    )

    # the sidecar restarts, and another sample registers the task again
    stand_in.tokens.clear()
    await _send_request(sidecars, sidecar, _sample(2), "sample_b", 1)
    # The waiting sample has its connection, its metadata changed since the
    # call was prepared. Its registration is sent with its first request,
    # as the call took the sample's facts.
    waiting_sample.metadata["desk"]["city"] = "Oslo"
    await _send_request(
        sidecars, sidecar, waiting_sample, "sample_waiting", 1, taken_by=stand_in
    )

    [completed] = [
        params
        for params in _registered(stand_in, "complete_registration")
        if params["sample_uuid"] == "sample_waiting"
    ]
    assert completed["metadata"] == {"desk": {"city": "Tokyo"}}
    # what the sidecar held of the sample it had begun judging is incomplete
    sent, waiting = Store(), Store()
    with pytest.raises(SentinelProxyError, match="lost the sample partway"):
        await sidecars.copy_monitor_state("sample_sent", 1, sent)
    assert sent.get(MONITOR_STATE_COPY)["copied"] is False
    # all the sidecar judged of the waiting sample came after the restart
    await sidecars.copy_monitor_state("sample_waiting", 1, waiting)
    assert waiting.get(MONITOR_STATE_COPY)["copied"] is True
    assert waiting.get("Tally:lookups") == 1


@solver
def _waits_for_a_connection_through_a_restart(
    stand_in: StandInSidecar, restart: Callable[[], None]
) -> Solver:
    # a sample one of whose calls waits for the model's one connection while
    # the sidecar restarts and another sample registers the task again
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        model = get_model()
        sidecars = task_sidecars()
        assert sidecars is not None
        sidecar = await sidecars.sidecar(model.api)
        assert sidecar is not None
        failed: list[Exception] = []

        async def waiting() -> None:
            try:
                await model.generate("Bye.")
            except Exception as ex:
                failed.append(ex)

        # the sample's first call completes its registration
        await model.generate("Hi.")
        # its next holds the connection, its reply slow
        answered = anyio.Event()
        stand_in.answer_after = answered
        calls = len(stand_in.model_calls)
        async with anyio.create_task_group() as tg:
            tg.start_soon(model.generate, "Hello.")
            while len(stand_in.model_calls) == calls:
                await anyio.sleep(0.01)
            # and another waits for the connection, its registration complete
            # as far as it knows
            tg.start_soon(waiting)
            await anyio.wait_all_tasks_blocked()
            restart()
            await _send_request(sidecars, sidecar, _sample(2), "other", 1)
            answered.set()
        if failed:
            raise failed[0]
        return state

    return solve


def test_a_call_that_waited_for_a_connection_through_a_restart_registers_again_before_it_is_sent() -> (
    None
):
    stand_in = StandInSidecar(methods={"sample_result": _kept({"Tally:lookups": 1})})
    calls_through_a_restart = _waits_for_a_connection_through_a_restart(
        stand_in, stand_in.tokens.clear
    )

    task = Task(
        dataset=[Sample(input="Hi.", id=1)],
        solver=calls_through_a_restart,
        scorer=_reads_monitor_state(),
    )

    [log] = eval(
        task,
        model=_model(stand_in),
        sentinel_proxy="auto",
        max_connections=1,
        display="none",
    )

    assert log.samples is not None
    [sample] = log.samples
    # the waiting call sent the sample's registration again once it had the
    # connection, before its request
    endpoint = "/sentinel/v1"
    sent = [
        "model"
        if r.url.path != endpoint
        else json.loads(r.content)["params"]["sample_uuid"] != "other"
        for r in stand_in.requests
        if r in stand_in.model_calls
        or (
            r.url.path == endpoint
            and json.loads(r.content)["method"] == "complete_registration"
        )
    ]
    assert sent == [True, "model", "model", False, False, True, "model"]
    # a request of the sample was sent before the restart, so what the
    # sidecar holds of it since isn't copied, and the sample isn't scored
    marker = sample.store[MONITOR_STATE_COPY]
    assert marker["copied"] is False
    assert "lost the sample partway" in marker["reason"]
    assert sample.error is not None and "isn't scored" in sample.error.message


def test_a_call_that_waited_for_a_connection_acts_on_what_the_sidecar_says_of_the_task_since() -> (
    None
):
    # While a call waits for a connection, the sidecar restarts with the task
    # in its tasks folder, which doesn't hold the sample. The call's
    # registration, sent again, is answered that the task is fixed, so its
    # refusal is one a retry would meet again.
    fixed = [False]

    def restart() -> None:
        stand_in.tokens.clear()
        fixed[0] = True

    def result(params: dict[str, Any]) -> dict[str, Any]:
        waited = stand_in.model_calls[2:3]
        if waited and params["id"] == waited[0].headers.get("x-irid"):
            return {
                "id": params["id"],
                "records": "held",
                "state": "not_judged",
                "reason": "unregistered",
            }
        return {}

    stand_in = StandInSidecar(
        turns=[Turn(), Turn(), Turn(status=400)],
        methods={
            "complete_registration": lambda _: {"fixed": fixed[0]},
            "request_result": result,
        },
    )
    task = Task(
        dataset=[Sample(input="Hi.", id=1)],
        solver=_waits_for_a_connection_through_a_restart(stand_in, restart),
        scorer=_graded(),
    )

    [log] = eval(
        task,
        model=_model(stand_in),
        sentinel_proxy="auto",
        max_connections=1,
        retry_on_error=1,
        display="none",
    )

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None
    assert "SampleRefusedError" in sample.error.message
    assert not sample.error_retries
    assert len(stand_in.model_calls) == 3


async def test_a_restart_found_while_monitor_state_is_copied_stops_the_copy() -> None:
    taken, answered = anyio.Event(), anyio.Event()

    def result(params: dict[str, Any]) -> dict[str, Any]:
        # the sidecar's answer is slow to arrive
        taken.set()
        stand_in.answer_after = answered
        return {**_kept({"Tally:lookups": 1})(params), **_COUNTED}

    stand_in = StandInSidecar(methods={"sample_result": result})
    sidecars = TaskSidecars("required", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None
    await _send_request(sidecars, sidecar, _sample(), "sample_a", 1, taken_by=stand_in)
    store = Store()
    failed: list[Exception] = []

    async def copy() -> None:
        try:
            await sidecars.copy_monitor_state("sample_a", 1, store)
        except SentinelProxyError as ex:
            failed.append(ex)

    async with anyio.create_task_group() as tg:
        tg.start_soon(copy)
        await taken.wait()
        # the sidecar restarts while the copy waits for its answer, and
        # another sample registers the task again
        stand_in.tokens.clear()
        await _send_request(sidecars, sidecar, _sample(2), "sample_b", 1)
        answered.set()

    # the answer may hold what began after the restart, so it isn't copied
    [error] = failed
    assert "lost the sample partway" in str(error)
    assert store.get(MONITOR_STATE_COPY)["copied"] is False
    assert store.get("Tally:lookups") is None
    # and neither are its counts
    [(_, stats)] = sidecars.sample_stats("sample_a", 1, cancelled=False)
    assert stats.steps is None and not stats.complete
    assert "lost the sample partway" in (stats.incomplete_reason or "")


async def test_an_attempt_whose_first_registration_was_still_on_its_way_at_a_restart_lost_nothing() -> (
    None
):
    taken, answered = anyio.Event(), anyio.Event()
    completions = [0]

    def complete(_: dict[str, Any]) -> dict[str, Any]:
        completions[0] += 1
        if completions[0] == 1:
            # the first sample's completion, whose answer is slow to arrive
            taken.set()
            stand_in.answer_after = answered
        elif completions[0] == 2:
            # the sidecar has lost the task, which another sample finds
            return {"error": {"code": -32009, "message": "no registration"}}
        return {}

    stand_in = StandInSidecar(
        methods={
            "complete_registration": complete,
            "sample_result": _kept({"Tally:lookups": 1}),
        }
    )
    sidecars = TaskSidecars("required", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None

    async with anyio.create_task_group() as tg:
        tg.start_soon(_send_request, sidecars, sidecar, _sample(), "sample_a", 1)
        await taken.wait()
        # another sample registers the task again, and then the sidecar
        # restarts, before the first sample's completion has returned
        await _send_request(sidecars, sidecar, _sample(2), "sample_b", 1)
        stand_in.tokens.clear()
        answered.set()

    # The first sample found the restart itself, as its first request made
    # sure of its registration. None of its requests had been sent, so the
    # sidecar had judged nothing of it.
    store = Store()
    stand_in.attempts["sample_a"] = "attempt_1"
    await sidecars.copy_monitor_state("sample_a", 1, store)
    assert store.get(MONITOR_STATE_COPY)["copied"] is True
    assert store.get("Tally:lookups") == 1


def test_a_retry_of_a_request_makes_sure_of_the_samples_registration_before_it_is_sent() -> (
    None
):
    def registered_again() -> None:
        # the task is registered with the sidecar again while the request's
        # retry backs off, as when another of the task's models is found
        # there, so the sidecar may have lost the sample's registration
        sidecars = task_sidecars(stand_in.calls[0]["params"]["eval_id"])
        assert sidecars is not None
        access = sidecars.access("http://proxy.test")
        assert access is not None
        access.registrations_begun += 1

    stand_in = StandInSidecar(turns=[Turn(status=503, then=registered_again), Turn()])
    task = Task(dataset=[Sample(input="Hi.")], solver=generate())

    [log] = eval(task, model=_model(stand_in), sentinel_proxy="auto", display="none")

    assert log.status == "success"
    endpoint = "/sentinel/v1"
    sent = [
        "model" if r.url.path != endpoint else json.loads(r.content)["method"]
        for r in stand_in.requests
        if r in stand_in.model_calls
        or (
            r.url.path == endpoint
            and json.loads(r.content)["method"] == "complete_registration"
        )
    ]
    assert sent == ["complete_registration", "model", "complete_registration", "model"]


@pytest.mark.parametrize("backend", ["asyncio", "trio"], ids=["on asyncio", "on trio"])
def test_a_sample_refused_at_its_first_request_fails_at_once_and_isnt_scored(
    backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INSPECT_ASYNC_BACKEND", backend)
    stand_in = StandInSidecar(
        methods={
            "complete_registration": lambda _: {
                "error": {"code": -32001, "message": "not a registered sample"}
            }
        }
    )
    task = Task(
        dataset=[Sample(input="Hi.", target="Hello")],
        solver=generate(),
        scorer=includes(),
    )

    # The registration's error raises into the provider's SDK as the request
    # is sent. The SDK would back off and try again, for longer than the
    # sample's time limit, and a sample that ends on a limit is scored.
    [log] = eval(
        task,
        model=_model(stand_in),
        sentinel_proxy="required",
        time_limit=1,
        display="none",
    )

    assert log.samples is not None
    sample = log.samples[0]
    assert sample.limit is None
    assert sample.error is not None
    assert "SampleRefusedError" in sample.error.message
    assert not sample.scores
    assert stand_in.model_calls == []
    # the request is stopped once, and no try after it reaches the sidecar
    assert len(_registered(stand_in, "complete_registration")) == 1


@pytest.mark.parametrize("backend", ["asyncio", "trio"], ids=["on asyncio", "on trio"])
@pytest.mark.parametrize(
    "cancelled", ["waiting for a connection", "as its sample registered"]
)
def test_a_sample_whose_only_call_was_cancelled_before_it_was_sent_is_scored(
    cancelled: str, backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INSPECT_ASYNC_BACKEND", backend)

    def complete(_: dict[str, Any]) -> dict[str, Any]:
        # the sidecar takes the sample's registration, and its answer never
        # arrives
        stand_in.answer_after = anyio.Event()
        return {}

    # asked of a sample no request of which it was sent, a sidecar says it
    # knows none
    stand_in = StandInSidecar(
        methods={
            "complete_registration": complete,
            "sample_result": lambda _: {
                "error": {"code": -32002, "message": "no such sample"}
            },
        }
    )

    @solver
    def cancels_its_call() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            model = get_model()
            if cancelled == "waiting for a connection":
                # the model's one connection is held, so the call waits for it
                held = GenerateConfig(max_connections=1)
                async with model._connection_concurrency(held):
                    with anyio.move_on_after(0.2):
                        await model.generate("Hi.")
            else:
                with anyio.move_on_after(0.2):
                    await model.generate("Hi.")
            state.output = ModelOutput.from_content(str(model), "Hello")
            return state

        return solve

    task = Task(
        dataset=[Sample(input="Hi.", target="Hello")],
        solver=cancels_its_call(),
        scorer=includes(),
    )

    [log] = eval(
        task,
        model=_model(stand_in),
        sentinel_proxy="required",
        max_connections=1,
        display="none",
    )

    # No request of the sample was sent, so the sidecar judged nothing of it
    # and is asked for no monitor state, which it would answer by saying it
    # knows no such sample.
    assert stand_in.model_calls == []
    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is None
    assert sample.scores is not None and sample.scores["includes"].value == "C"
    told = [call["method"] for call in stand_in.calls]
    if cancelled == "waiting for a connection":
        # the sidecar was sent nothing of the sample at all
        assert told == ["register_task"]
    else:
        # the sidecar may hold the sample's facts, so it is told the sample
        # ended
        assert told == ["register_task", "complete_registration", "end_sample"]


# What each attempt at a sample does, in order: which model's call it is, and
# whether its request is sent, or the call is cancelled while the sample's
# registration is on its way. The task's own model keeps its client, and the
# other model's is closed once its call is over. Then the score, which is the
# sidecar's monitor state where the last attempt sent a request, and -1 where
# it sent none.
_CLIENT_LIFETIMES: dict[str, tuple[list[list[tuple[str, str]]], int]] = {
    "a call that only registered, then closed": (
        [[("task", "sends"), ("other", "registers")]],
        3,
    ),
    "a retry that only registered, then closed": (
        [[("task", "sends")], [("other", "registers")]],
        -1,
    ),
    "a sender that closed, then a retry that only registered": (
        [[("other", "sends")], [("task", "registers")]],
        -1,
    ),
    "a retry whose sender closed": (
        [[("task", "sends")], [("other", "sends")]],
        3,
    ),
    "two senders in one attempt, the later closed": (
        [[("task", "sends"), ("other", "sends")]],
        3,
    ),
    # the task's own model was found behind the sidecar as the task started
    "a sample whose only client closed": (
        [[("other", "sends")]],
        3,
    ),
}


@pytest.mark.parametrize("backend", ["asyncio", "trio"], ids=["on asyncio", "on trio"])
@pytest.mark.parametrize("lifetimes", list(_CLIENT_LIFETIMES))
def test_a_sidecar_is_asked_and_told_through_whichever_client_still_reaches_it(
    lifetimes: str, backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INSPECT_ASYNC_BACKEND", backend)
    attempts, scored = _CLIENT_LIFETIMES[lifetimes]
    registers_only = [False]

    def complete(_: dict[str, Any]) -> dict[str, Any]:
        if registers_only[0]:
            # the sidecar takes the registration, and its answer never arrives
            registers_only[0] = False
            stand_in.answer_after = anyio.Event()
        return {}

    stand_in = StandInSidecar(
        methods={
            "complete_registration": complete,
            "sample_result": _kept({"Tally:lookups": 3}),
        }
    )
    # another model reaches the same sidecar, through a client of its own
    other_client = stand_in.http_client()
    other = get_model(
        _MODELS["anthropic"],
        base_url="http://proxy.test",
        api_key="other-key",
        memoize=False,
        http_client=other_client,
    )
    begun = 0

    @solver
    def calls_as_the_attempt_says() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            nonlocal begun
            begun += 1
            for model, does in attempts[begun - 1]:
                called = get_model() if model == "task" else other
                if does == "sends":
                    await called.generate("Hi.")
                else:
                    registers_only[0] = True
                    with anyio.move_on_after(0.2):
                        await called.generate("Hi.")
                if model == "other":
                    await other_client.aclose()
            if begun < len(attempts):
                raise RuntimeError("The attempt fails.")
            return state

        return solve

    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=calls_as_the_attempt_says(),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(
        task,
        model=_model(stand_in),
        sentinel_proxy="auto",
        retry_on_error=1,
        display="none",
    )

    sends = [does for attempt in attempts for _, does in attempt].count("sends")
    assert len(stand_in.model_calls) == sends
    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is None, sample.error
    assert sample.scores is not None
    [score] = sample.scores.values()
    assert score.value == scored
    # the sidecar is told the sample ended, once, by a client that reaches it
    assert len(_registered(stand_in, "end_sample")) == 1


@pytest.mark.parametrize("backend", ["asyncio", "trio"], ids=["on asyncio", "on trio"])
@pytest.mark.parametrize(
    ("first_tried", "tried_next"),
    [
        # of a deadline of one second: forever, or most of it
        pytest.param(None, 0.0, id="the first never answers"),
        pytest.param(0.6, 0.6, id="each is slow to answer"),
    ],
)
def test_a_sidecar_is_reached_in_time_through_clients_that_stall_or_are_slow(
    first_tried: float | None,
    tried_next: float,
    backend: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from inspect_ai._sentinel._sidecar import _task

    monkeypatch.setenv("INSPECT_ASYNC_BACKEND", backend)
    monkeypatch.setattr(_task, "CALL_TIMEOUT", 1.0)
    monkeypatch.setattr(_task, "END_SAMPLE_TIMEOUT", 1.0)
    stand_in = StandInSidecar(methods={"sample_result": _kept({"Tally:lookups": 3})})

    def reaches_after(hold: float | None, api_key: str) -> Model:
        # a model whose client reaches the sidecar for its requests, and
        # takes this long when asked for a sample's monitor state or told it
        # ended
        async def held(request: httpx2.Request) -> httpx2.Response:
            if request.url.path == "/sentinel/v1":
                if json.loads(request.content)["method"] in (
                    "sample_result",
                    "end_sample",
                ):
                    await (anyio.sleep_forever() if hold is None else anyio.sleep(hold))
            return await stand_in._handle_async(request)

        return get_model(
            _MODELS["anthropic"],
            base_url="http://proxy.test",
            api_key=api_key,
            memoize=False,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(held)),
        )

    # the retry's own client is tried first, then the first attempt's
    other = reaches_after(first_tried, "other-key")
    begun = 0

    @solver
    def retries_through_the_other_model() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            nonlocal begun
            begun += 1
            if begun == 1:
                await generate(state)
                raise RuntimeError("The attempt fails.")
            await other.generate("Hi.")
            return state

        return solve

    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=retries_through_the_other_model(),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(
        task,
        model=reaches_after(tried_next, "test-key"),
        sentinel_proxy="auto",
        retry_on_error=1,
        display="none",
    )

    # one that stalls leaves the next time to ask and to tell, and one that
    # is slow isn't cut off for the next
    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is None, sample.error
    assert sample.scores is not None
    [score] = sample.scores.values()
    assert score.value == 3
    assert len(_registered(stand_in, "end_sample")) == 1


@pytest.mark.parametrize("backend", ["asyncio", "trio"], ids=["on asyncio", "on trio"])
@pytest.mark.parametrize(
    ("limits", "answered"),
    [
        # the attempt's request is sent with the whole of its timeout left
        pytest.param(
            {"attempt_timeout": 1, "max_retries": 0},
            [200],
            id="the attempt's timeout",
        ),
        # the call's first request fails, and is still retried
        pytest.param({"timeout": 1}, [403, 200], id="the call's timeout"),
    ],
)
def test_a_registration_slower_than_a_calls_timeouts_doesnt_time_the_call_out(
    limits: dict[str, int],
    answered: list[int],
    backend: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("INSPECT_ASYNC_BACKEND", backend)
    stand_in = StandInSidecar(turns=[Turn(status=status) for status in answered])

    async def registers_slowly(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/sentinel/v1":
            if json.loads(request.content)["method"] == "complete_registration":
                await anyio.sleep(1.3)
        return await stand_in._handle_async(request)

    model = get_model(
        _MODELS["anthropic"],
        base_url="http://proxy.test",
        api_key="test-key",
        memoize=False,
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(registers_slowly)
        ),
    )
    monkeypatch.setattr(model.api, "retry_wait", lambda: wait_none())
    monkeypatch.setattr(model.api, "should_retry", lambda ex: True)
    task = Task(dataset=[Sample(input="Hi.")], solver=generate())

    [log] = eval(task, model=model, sentinel_proxy="auto", display="none", **limits)

    # the registration is a call to the sidecar, with a limit of its own
    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is None, sample.error
    assert sample.output.completion == "Done."
    assert len(_registered(stand_in, "complete_registration")) == 1
    assert len(stand_in.model_calls) == len(answered)
    # and isn't timed as the model's
    times = [
        event.call.time
        for event in _model_events(log)
        if event.call is not None and event.call.time is not None
    ]
    assert times and max(times) < 1.0


# without the limit a registration never ends, and without its error raised
# as it was, the error's traceback never does
@pytest.mark.timeout(20, method="thread")
@pytest.mark.parametrize("backend", ["asyncio", "trio"], ids=["on asyncio", "on trio"])
@pytest.mark.parametrize(
    ("restarted", "takes"),
    [
        pytest.param(False, None, id="the sidecar never answers"),
        # each call is answered in time, and together they aren't: the
        # sample, the task again, and the sample again
        pytest.param(True, 0.2, id="registering again after a restart"),
    ],
)
def test_a_registration_that_takes_too_long_fails_the_call_and_isnt_retried(
    restarted: bool,
    takes: float | None,
    backend: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from inspect_ai._sentinel._sidecar import _task

    monkeypatch.setenv("INSPECT_ASYNC_BACKEND", backend)
    monkeypatch.setattr(_task, "REGISTRATION_TIMEOUT", 0.5)
    stand_in = StandInSidecar()
    running = False

    async def registers_slowly(request: httpx2.Request) -> httpx2.Response:
        if running and request.url.path == "/sentinel/v1":
            if json.loads(request.content)["method"] in (
                "complete_registration",
                "register_task",
            ):
                await (anyio.sleep_forever() if takes is None else anyio.sleep(takes))
        return await stand_in._handle_async(request)

    @solver
    def calls_once_the_task_is_registered() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            nonlocal running
            running = True
            if restarted:
                stand_in.tokens.clear()
            return await generate(state)

        return solve

    model = get_model(
        _MODELS["anthropic"],
        base_url="http://proxy.test",
        api_key="test-key",
        memoize=False,
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(registers_slowly)
        ),
    )
    task = Task(
        dataset=[Sample(input="Hi.")], solver=calls_once_the_task_is_registered()
    )

    [log] = eval(task, model=model, sentinel_proxy="auto", display="none")

    # the request is never sent, and the call ends on the registration's
    # error, which gives up its model's connection
    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is not None
    assert "within 0.5 seconds" in sample.error.message
    assert stand_in.model_calls == []


@pytest.mark.parametrize("backend", ["asyncio", "trio"], ids=["on asyncio", "on trio"])
def test_a_client_that_replaced_a_closed_one_with_the_same_key_reaches_the_sidecar(
    backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INSPECT_ASYNC_BACKEND", backend)
    stand_in = StandInSidecar(methods={"sample_result": _kept({"Tally:lookups": 3})})

    def with_the_same_key(client: httpx2.AsyncClient) -> Model:
        return get_model(
            _MODELS["anthropic"],
            base_url="http://proxy.test",
            api_key="test-key",
            memoize=False,
            http_client=client,
        )

    first_client = stand_in.http_client()
    first = with_the_same_key(first_client)
    replacement = with_the_same_key(stand_in.http_client())

    @solver
    def calls_through_one_client_then_its_replacement() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            await first.generate("Hi.")
            await first_client.aclose()
            await replacement.generate("Hi.")
            return state

        return solve

    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=calls_through_one_client_then_its_replacement(),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(task, model=first, sentinel_proxy="auto", display="none")

    # the sidecar was found once, for the address and key, and each client
    # reaches it in its own right
    assert len(stand_in.probes) == 1
    assert len(stand_in.model_calls) == 2
    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is None, sample.error
    assert sample.scores is not None
    [score] = sample.scores.values()
    assert score.value == 3
    assert len(_registered(stand_in, "end_sample")) == 1


def test_a_client_a_sample_brought_and_closed_isnt_kept_for_the_samples_after_it() -> (
    None
):
    stand_in = StandInSidecar(methods={"sample_result": _kept({"Tally:lookups": 3})})
    reached_through: list[int] = []

    @solver
    def calls_through_a_client_of_its_own() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            await generate(state)
            client = stand_in.http_client()
            own = get_model(
                _MODELS["anthropic"],
                base_url="http://proxy.test",
                api_key="test-key",
                memoize=False,
                http_client=client,
            )
            await own.generate("Hi.")
            await client.aclose()
            sidecars = task_sidecars()
            assert sidecars is not None
            reached_through.append(
                len(sidecars._clients(state.uuid, "http://proxy.test"))
            )
            return state

        return solve

    task = Task(
        dataset=[Sample(input="Hi.") for _ in range(4)],
        solver=calls_through_a_client_of_its_own(),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(
        task,
        model=_model(stand_in),
        sentinel_proxy="auto",
        max_samples=1,
        display="none",
    )

    # each sample may reach the sidecar through the task's client and its
    # own, and not through those the samples before it closed
    assert log.samples is not None
    assert [sample.error for sample in log.samples] == [None] * 4
    assert reached_through == [2, 2, 2, 2]


async def test_a_stopped_calls_error_never_leads_back_to_itself() -> None:
    # As the provider's SDK and a task of nested asyncio leave it: the SDK
    # raises its connection error from the error a request hook raised, and
    # the error is raised again while that connection error is being handled.
    stopped_by = SentinelProxyError("The sidecar couldn't register the sample.")
    connection_error: RuntimeError | None = None
    with receiving_call(Sidecar("http://proxy.test", "whole", None)) as received:
        with pytest.raises(SentinelProxyError):
            with sending(contextlib.nullcontext()):
                received.stop(stopped_by)
                try:
                    raise stopped_by
                except SentinelProxyError as ex:
                    connection_error = RuntimeError("Connection error.")
                    raise connection_error from ex
    assert connection_error is not None
    try:
        raise connection_error
    except RuntimeError:
        with pytest.raises(SentinelProxyError):
            raise stopped_by

    seen: list[BaseException] = []
    error: BaseException | None = stopped_by
    while error is not None:
        assert all(error is not known for known in seen), (
            "the error's history is a ring"
        )
        seen.append(error)
        error = error.__cause__ or error.__context__


@pytest.mark.parametrize("backend", ["asyncio", "trio"], ids=["on asyncio", "on trio"])
def test_a_request_that_names_no_sample_to_the_sidecar_isnt_scored_from_it(
    backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inspect_ai.model._providers.openai_compatible_completions import (
        OpenAICompatibleCompletionsAPI,
    )

    monkeypatch.setenv("INSPECT_ASYNC_BACKEND", backend)
    stand_in = StandInSidecar()
    send = OpenAICompatibleCompletionsAPI.generate

    async def without_extra_headers(
        self: OpenAICompatibleCompletionsAPI, *, config: GenerateConfig, **kwargs: Any
    ) -> Any:
        config = config.model_copy(update={"extra_headers": None})
        return await send(self, config=config, **kwargs)

    monkeypatch.setattr(
        OpenAICompatibleCompletionsAPI, "generate", without_extra_headers
    )

    async def completes(request: httpx2.Request) -> httpx2.Response:
        # a provider that doesn't send `extra_headers` sends an `x-irid`, and
        # no `x-inspect-context`: its request registers no sample
        if request.url.path != "/v1/completions":
            return await stand_in._handle_async(request)
        assert "x-irid" in request.headers
        assert "x-inspect-context" not in request.headers
        return httpx2.Response(
            200,
            json={
                "id": "cmpl-1",
                "object": "text_completion",
                "created": 0,
                "model": "some-model",
                "choices": [{"index": 0, "text": "Done.", "finish_reason": "stop"}],
            },
        )

    model = get_model(
        "openai-api-completions/local/some-model",
        base_url="http://proxy.test/v1",
        api_key="test-key",
        memoize=False,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(completes)),
    )
    task = Task(
        dataset=[Sample(input="Hi.")], solver=generate(), scorer=_reads_monitor_state()
    )

    [log] = eval(task, model=model, sentinel_proxy="auto", display="none")

    # the sidecar was sent nothing of the sample, and is asked nothing of it
    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is None, sample.error
    assert sample.output.completion == "Done."
    assert _registered(stand_in, "complete_registration") == []
    assert _registered(stand_in, "sample_result") == []


def test_a_call_that_is_never_sent_registers_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the call fails as the provider builds its request, so no request of it
    # is sent, and the sample's registration goes with a request
    from inspect_ai.model._providers.anthropic import AnthropicAPI

    def completion_config(self: AnthropicAPI, config: GenerateConfig) -> Any:
        raise ValueError("The model doesn't take this setting.")

    monkeypatch.setattr(AnthropicAPI, "completion_config", completion_config)
    stand_in = StandInSidecar()
    task = Task(dataset=[Sample(input="Hi.")], solver=generate())

    [log] = eval(task, model=_model(stand_in), sentinel_proxy="auto", display="none")

    assert log.samples is not None
    assert log.samples[0].error is not None
    assert "doesn't take this setting" in log.samples[0].error.message
    assert stand_in.model_calls == []
    assert _registered(stand_in, "complete_registration") == []


def _registration_fills(stand_in: StandInSidecar) -> Callable[[], None]:
    # The task is registered with the sidecar again, as when another of the
    # task's models is found there, and other samples fill the registration.
    # So the sidecar won't take the sample's registration again, which the
    # next try of a request finds as it is sent.
    full = [False]

    def complete(_: dict[str, Any]) -> dict[str, Any]:
        if full[0]:
            return {"error": {"code": -32008, "message": "the registrations are full"}}
        return {}

    def fill() -> None:
        sidecars = task_sidecars(stand_in.calls[0]["params"]["eval_id"])
        assert sidecars is not None
        access = sidecars.access("http://proxy.test")
        assert access is not None
        access.registrations_begun += 1
        full[0] = True

    stand_in.methods["complete_registration"] = complete
    return fill


@pytest.mark.parametrize("retried_by", ["the provider's SDK", "Inspect"])
def test_a_retry_whose_samples_registration_the_sidecar_wont_take_again_is_never_sent(
    retried_by: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in = StandInSidecar(
        turns=[
            # the first try is judged, with the judge's 1,000 tokens billed,
            # and the provider fails it
            Turn(
                status=503,
                judgment={"outcome": "proceed", "steps": []},
                judging={"judging_usage": _judge_usage(1000)},
            ),
            Turn(),
        ]
    )
    # the registration fills while the request's retry backs off
    stand_in.turns[0].then = _registration_fills(stand_in)
    model = _model(stand_in)
    if retried_by == "Inspect":
        model = get_model(
            _MODELS["anthropic"],
            base_url="http://proxy.test",
            api_key="test-key",
            memoize=False,
            http_client=stand_in.http_client(),
            max_retries=0,
        )
        monkeypatch.setattr(model.api, "retry_wait", lambda: wait_none())
    task = Task(dataset=[Sample(input="Hi.")], solver=generate())

    [log] = eval(task, model=model, sentinel_proxy="required", display="none")

    # sent on, the retry could be judged without the sample's facts
    assert len(stand_in.model_calls) == 1
    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is not None
    assert "SentinelProxyError" in sample.error.message
    assert "the registrations are full" in sample.error.message
    # the try that was sent is still asked about, for what judging it cost
    assert sample.model_usage["anthropic/claude-judge"].total_tokens == 1000


@pytest.mark.parametrize(
    ("answer", "counted", "noted"),
    [
        ("held", 1000, None),
        # the sidecar is still judging the try, and isn't waited for
        ("judging", 1000, "incomplete"),
        ("unreadable", 0, "unavailable"),
        ("dropped", 0, "unavailable"),
        # the lookup's connection fails
        ("lost", 0, "unavailable"),
    ],
)
def test_the_judging_usage_of_a_try_whose_retry_was_stopped_is_counted_once_or_noted_as_unknown(
    answer: str, counted: int, noted: str | None
) -> None:
    lookups = [0]

    def result(params: dict[str, Any]) -> dict[str, Any]:
        lookups[0] += 1
        if answer == "dropped":
            return {"id": params["id"], "records": "dropped"}
        if answer == "lost":
            raise httpx2.ReadError("the connection was lost")
        usage = _judge_usage(1000)
        if answer == "unreadable":
            usage[0]["usage"]["total_tokens"] = "many"
        # the sidecar is still waiting for the reply of the try the provider
        # failed, and says what judging it has billed so far
        return {
            "id": params["id"],
            "records": "held",
            "state": "judging" if answer == "judging" else "awaiting_reply",
            "judging_usage": usage,
        }

    stand_in = StandInSidecar(
        turns=[Turn(status=503), Turn()], methods={"request_result": result}
    )
    stand_in.turns[0].then = _registration_fills(stand_in)
    task = Task(dataset=[Sample(input="Hi.")], solver=generate())

    [log] = eval(
        task, model=_model(stand_in), sentinel_proxy="required", display="none"
    )

    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is not None
    assert "the registrations are full" in sample.error.message
    judge = sample.model_usage.get("anthropic/claude-judge")
    assert (judge.total_tokens if judge is not None else 0) == counted
    assert log.stats.model_usage.get("anthropic/claude-judge") == judge
    notes = [
        e.data["judging_usage"]
        for e in sample.events
        if isinstance(e, InfoEvent)
        and isinstance(e.data, dict)
        and "judging_usage" in e.data
    ]
    assert notes == ([noted] if noted is not None else [])
    # the sidecar is asked once, without waiting, as of an earlier attempt
    assert lookups[0] == 1


@pytest.mark.parametrize("backend", ["asyncio", "trio"], ids=["on asyncio", "on trio"])
def test_a_sidecar_slow_to_say_what_a_stopped_call_billed_isnt_waited_for(
    backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inspect_ai._sentinel._sidecar import _act

    monkeypatch.setenv("INSPECT_ASYNC_BACKEND", backend)
    monkeypatch.setattr(_act, "STOPPED_CALL_TIMEOUT", 3.0)

    def result(params: dict[str, Any]) -> dict[str, Any]:
        # the sidecar takes the lookup, and its answer never arrives
        stand_in.answer_after = anyio.Event()
        return {"id": params["id"], "records": "held", "state": "awaiting_reply"}

    stand_in = StandInSidecar(
        turns=[Turn(status=503), Turn()], methods={"request_result": result}
    )
    stand_in.turns[0].then = _registration_fills(stand_in)
    task = Task(dataset=[Sample(input="Hi.")], solver=generate())

    # the sample's time limit runs out while the sidecar is asked
    [log] = eval(
        task,
        model=_model(stand_in),
        sentinel_proxy="required",
        time_limit=2,
        display="none",
    )

    # The call fails on the registration's error all the same, and not on
    # the limit, which would have the sample scored. What the try that was
    # sent billed reads as unknown.
    assert log.samples is not None
    sample = log.samples[0]
    assert sample.limit is None
    assert sample.error is not None
    assert "the registrations are full" in sample.error.message
    [sent] = stand_in.model_calls
    assert [
        e.data
        for e in sample.events
        if isinstance(e, InfoEvent)
        and isinstance(e.data, dict)
        and "judging_usage" in e.data
    ] == [
        {
            "request": sent.headers["x-irid"],
            "judging_usage": "unavailable",
            "reason": "the sidecar didn't answer in time",
        }
    ]


def test_an_earlier_attempts_unreadable_judging_usage_doesnt_lose_the_latest_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def result(params: dict[str, Any]) -> dict[str, Any]:
        usage = _judge_usage(1000)
        if params["id"] == stand_in.model_calls[0].headers["x-irid"]:
            # the first attempt's, which this Inspect can't read
            usage[0]["usage"]["total_tokens"] = "many"
        return {
            "id": params["id"],
            "records": "held",
            "state": "decided",
            "judgment": {"outcome": "proceed", "steps": []},
            "judging_usage": usage,
        }

    # The provider fails every try. Its SDK tries each attempt twice, and
    # Inspect retries the call under another request id. The registration
    # fills after that second attempt's first try.
    stand_in = StandInSidecar(
        turns=[Turn(status=503), Turn(status=503), Turn(status=503), Turn()],
        methods={"request_result": result},
    )
    stand_in.turns[2].then = _registration_fills(stand_in)
    model = get_model(
        _MODELS["anthropic"],
        base_url="http://proxy.test",
        api_key="test-key",
        memoize=False,
        http_client=stand_in.http_client(),
        max_retries=1,
    )
    monkeypatch.setattr(model.api, "retry_wait", lambda: wait_none())
    task = Task(dataset=[Sample(input="Hi.")], solver=generate())

    [log] = eval(task, model=model, sentinel_proxy="required", display="none")

    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is not None
    assert "the registrations are full" in sample.error.message
    first, _, second = stand_in.model_calls
    assert first.headers["x-irid"] != second.headers["x-irid"]
    # the latest attempt's usage is counted, and only the first's is unknown
    assert sample.model_usage["anthropic/claude-judge"].total_tokens == 1000
    noted = [
        e.data["request"]
        for e in sample.events
        if isinstance(e, InfoEvent)
        and isinstance(e.data, dict)
        and e.data.get("judging_usage") == "unavailable"
    ]
    assert noted == [first.headers["x-irid"]]


async def test_a_sample_is_ended_with_its_task_named() -> None:
    stand_in = StandInSidecar()
    sidecars = TaskSidecars("auto", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None
    await _send_request(sidecars, sidecar, _sample(), "sample_123", 1)

    await sidecars.end_sample("sample_123")

    # the task finds the registration the sidecar counts the sample's run in
    [ended] = _registered(stand_in, "end_sample")
    assert _unsigned(ended) == {
        "eval_id": "eval_789",
        "sample_uuid": "sample_123",
        "task": "weather_desk",
    }


async def test_a_sidecar_found_after_the_task_started_is_registered_once() -> None:
    stand_in = StandInSidecar()
    sidecars = TaskSidecars("auto", _FACTS)
    model = _model(stand_in)

    await tg_collect([lambda: sidecars.sidecar(model.api)] * 3)

    assert len(_registered(stand_in, "register_task")) == 1


def test_headers_a_sidecar_call_adds_are_inspect_headers() -> None:
    # the response filter's provenance check leaves out only INSPECT_HEADERS
    call = SidecarCall(Sidecar("http://proxy.test", "whole", None), "{}", "auto")
    given = {"x-api-key": "key", "anthropic-beta": "beta"}

    headers = call.config(GenerateConfig(extra_headers=dict(given))).extra_headers

    assert headers is not None
    assert {name: headers[name] for name in given} == given
    added = set(headers) - set(given)
    assert added and {name.lower() for name in added} <= INSPECT_HEADERS
    assert all(name == name.lower() for name in INSPECT_HEADERS)


def test_a_sidecar_calls_config_is_still_its_callers_to_the_bridge() -> None:
    # A call through a sidecar leaves out an `x-irid` its config gives, and
    # the response filter's provenance check compares the two configs.
    from inspect_ai.agent._bridge.util import _same_request_config

    call = SidecarCall(Sidecar("http://proxy.test", "whole", None), "{}", "auto")
    given = GenerateConfig(extra_headers={"x-api-key": "key", "X-IRID": "its-own"})

    recorded = call.config(given)

    assert HttpxHooks.REQUEST_ID_HEADER in INSPECT_HEADERS
    assert _same_request_config(recorded, given)
    assert not _same_request_config(
        recorded, GenerateConfig(extra_headers={"x-api-key": "another"})
    )


def _context(request: httpx2.Request) -> dict[str, Any] | None:
    header = request.headers.get("x-inspect-context")
    return json.loads(header) if header is not None else None


def _logged_contexts(sample: EvalSample) -> list[dict[str, Any]]:
    # every copy of `x-inspect-context` the eval log keeps of the sample's
    # model calls: in each call's config, and in the request it records
    logged: list[dict[str, Any]] = []
    for event in sample.events:
        if not isinstance(event, ModelEvent):
            continue
        recorded = event.call.request if event.call is not None else {}
        for headers in (event.config.extra_headers, recorded.get("extra_headers")):
            header = (
                headers.get("x-inspect-context") if isinstance(headers, dict) else None
            )
            if not isinstance(header, str):
                continue
            if header.startswith("attachment://"):
                header = sample.attachments[header.removeprefix("attachment://")]
            logged.append(json.loads(header))
    return logged


_PROXIED = [
    ("anthropic", "http://proxy.test"),
    ("openai", "http://proxy.test/v1"),
    ("openai-api", "http://proxy.test/v1"),
]
"""Each provider family that can go through a sidecar, with the base URL its proxy has."""


@pytest.mark.parametrize(("provider", "base_url"), _PROXIED)
def test_an_agent_call_names_its_sample(provider: str, base_url: str) -> None:
    stand_in = StandInSidecar()
    task = Task(
        dataset=[Sample(input="Hi.", id="a")], solver=generate(), name="weather_desk"
    )

    [log] = eval(task, model=_model(stand_in, provider, base_url), display="none")

    assert log.status == "success"
    assert log.samples is not None
    [sample] = log.samples
    [call] = [r for r in stand_in.model_calls if _context(r) is not None]
    context = _context(call)
    assert context is not None
    attempt = context.pop("attempt")
    # signed with the eval's token as it was sent, which the stand-in checked
    assert isinstance(context.pop("timestamp"), int)
    mac = context.pop("mac")
    assert isinstance(mac, str)
    assert stand_in.refused == []
    # the eval log keeps the header as it was built, before it was signed
    logged = _logged_contexts(sample)
    assert len(logged) == 2
    for kept in logged:
        assert "timestamp" not in kept and "mac" not in kept
        assert kept == context | {"attempt": attempt}
    assert mac not in log.model_dump_json()
    assert context == {
        "version": 1,
        "eval_id": log.eval.eval_id,
        "task": "weather_desk",
        "sample_id": "a",
        "epoch": 1,
        "sample_uuid": sample.uuid,
        "attempt_number": 1,
        "model": _MODELS[provider],
    }
    assert attempt
    # the sample's registration was complete before the sidecar saw its call
    completed = [
        i
        for i, r in enumerate(stand_in.requests)
        if r.url.path == "/sentinel/v1"
        and json.loads(r.content)["method"] == "complete_registration"
    ]
    assert completed == [completed[0]]
    assert completed[0] < stand_in.requests.index(call)


@pytest.mark.parametrize(
    ("backend", "streaming", "path"),
    [
        ("gemini", False, "/v1beta/models/gemini-2.5-flash" + GEMINI),
        ("gemini", True, "/v1beta/models/gemini-2.5-flash" + GEMINI_STREAM),
        (
            "vertex",
            False,
            "/v1beta1/projects/proj/locations/us-central1/publishers/google/models/gemini-2.5-flash"
            + GEMINI,
        ),
    ],
)
def test_a_google_agent_call_goes_through_the_sidecar_signed(
    backend: str, streaming: bool, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in = StandInSidecar()
    model = _google_model(stand_in, monkeypatch, backend, streaming=streaming)
    task = Task(dataset=[Sample(input="Hi.", id="a")], solver=generate())

    [log] = eval(task, model=model, display="none")

    assert log.status == "success"
    assert stand_in.refused == []
    [call] = stand_in.model_calls
    assert call.url.path == path
    context = _context(call)
    assert context is not None
    assert context["model"] == _GOOGLE[backend][0]
    # signed with the eval's token and the call's `x-irid` as it was sent
    [token] = stand_in.tokens.values()
    irid = call.headers[HttpxHooks.REQUEST_ID_HEADER]
    assert context["mac"] == sign(
        token, model_request_message(context, irid, context["timestamp"])
    )
    # the sample was registered before the call was sent, and the sidecar
    # was asked about the call after it
    methods = [
        (stand_in.requests.index(r), json.loads(r.content)["method"])
        for r in stand_in.requests
        if r.url.path == "/sentinel/v1"
    ]
    sent = stand_in.requests.index(call)
    assert [m for at, m in methods if at < sent][-1] == "complete_registration"
    assert [
        c["params"]["id"] for c in stand_in.calls if c["method"] == "request_result"
    ] == [irid]


@pytest.mark.parametrize("status", [200, 403], ids=["returned", "raised"])
def test_the_client_a_google_call_through_a_sidecar_is_sent_with_is_closed_after_it(
    status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    # google-genai doesn't close a client it was given, so Inspect closes the
    # one it makes for each agent call, whether the call returns or raises
    from inspect_ai.model._providers import google

    stand_in = StandInSidecar(turns=[Turn(status=status)])
    model = _google_model(stand_in, monkeypatch, streaming=False)
    made: list[httpx2.AsyncClient] = []

    def client(**kwargs: Any) -> httpx2.AsyncClient:
        made.append(stand_in.http_client())
        return made[-1]

    monkeypatch.setattr(google, "default_async_client", client)
    task = Task(dataset=[Sample(input="What's the weather?")], solver=[generate()])

    [log] = eval(task, model=model, display="none", fail_on_error=False)

    assert log.samples is not None
    [sample] = log.samples
    assert (sample.error is None) == (status == 200)
    assert len(stand_in.model_calls) == 1
    assert made and all(client.is_closed for client in made)


@pytest.mark.parametrize("leg", ["CONTINUATION", "MALFORMED_FUNCTION_CALL"])
def test_each_request_of_a_google_call_goes_under_its_x_irid_and_is_signed(
    leg: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Gemini continues a cut-off turn, and Inspect asks again after a
    # malformed function call, with another request in the same model call
    stand_in = StandInSidecar(turns=[Turn(text="Part one.", stop_reason=leg), Turn()])
    model = _google_model(stand_in, monkeypatch, streaming=False)
    task = Task(
        dataset=[Sample(input="What's the weather?")],
        solver=[use_tools(weather()), generate()],
    )

    [log] = eval(task, model=model, display="none")

    assert log.status == "success"
    # each request was signed as it was sent, as the stand-in checked
    assert stand_in.refused == []
    first, second = stand_in.model_calls
    assert _context(first) is not None and _context(second) is not None
    # the same `x-irid`, with another body
    irid = first.headers[HttpxHooks.REQUEST_ID_HEADER]
    assert second.headers[HttpxHooks.REQUEST_ID_HEADER] == irid
    assert first.content != second.content
    # the sidecar is asked about each request, as it says what it decided of
    # the latest only, by that `x-irid`
    assert [
        c["params"]["id"] for c in stand_in.calls if c["method"] == "request_result"
    ] == [irid, irid]


def test_no_model_request_carries_the_eval_token_and_each_is_signed() -> None:
    stand_in = StandInSidecar(
        turns=[Turn(calls=[("call_1", "weather", {"city": "Oslo"})]), Turn()]
    )

    _run_agent(stand_in)

    # only the first registration carries the token
    [token] = stand_in.tokens.values()
    carrying = [
        r
        for r in stand_in.requests
        if token in r.content.decode() or token in str(r.headers.raw)
    ]
    assert [json.loads(r.content)["method"] for r in carrying] == ["register_task"]
    # each model request is signed with it, with its `x-irid`, as the
    # stand-in checked
    assert len(stand_in.model_calls) == 2
    for call in stand_in.model_calls:
        context = _context(call)
        assert context is not None
        irid = call.headers[HttpxHooks.REQUEST_ID_HEADER]
        assert context["mac"] == sign(
            token, model_request_message(context, irid, context["timestamp"])
        )
    assert stand_in.refused == []


def test_a_model_requests_signature_covers_its_x_irid() -> None:
    # resent once the sample has ended, which a closed attempt would refuse
    stand_in = StandInSidecar(closes_attempts=False)
    _run_agent(stand_in)
    [call] = stand_in.model_calls
    assert stand_in.refused == []

    async def resend(irid: str | None) -> int:
        # the same signed request, sent again with the given `x-irid`
        headers = httpx2.Headers(call.headers)
        del headers[HttpxHooks.REQUEST_ID_HEADER]
        if irid is not None:
            headers[HttpxHooks.REQUEST_ID_HEADER] = irid
        request = httpx2.Request(
            call.method, call.url, headers=headers, content=call.content
        )
        async with stand_in.http_client() as client:
            response = await client.send(request)
        return response.status_code

    # sent again with its own `x-irid` it is taken, so it is the other
    # `x-irid` alone that a resend with one is refused for
    own = call.headers[HttpxHooks.REQUEST_ID_HEADER]
    assert anyio.run(resend, own) == 200
    assert stand_in.refused == []
    assert anyio.run(resend, own + "-other") == 400
    assert anyio.run(resend, None) == 400
    assert stand_in.refused == [
        "the mac doesn't match",
        "the request has no x-irid",
    ]


def test_a_model_request_without_an_x_irid_is_left_unsigned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from inspect_ai._sentinel._sidecar import _call, _received
    from inspect_ai._sentinel._sidecar._endpoint import EvalAccess

    access = EvalAccess("eval_1")

    class _Sidecars:
        found_any = True

        def access(self, origin: str) -> EvalAccess | None:
            return access if origin == "http://proxy.test" else None

    monkeypatch.setattr(_call, "task_sidecars", lambda eval_id=None: _Sidecars())
    # the agent call the request is of
    monkeypatch.setattr(
        _received, "current_receiving", lambda: SimpleNamespace(request_id="irid_1")
    )
    header = json.dumps(
        {
            "version": 1,
            "eval_id": "eval_1",
            "task": "weather_desk",
            "sample_id": "a",
            "epoch": 1,
            "sample_uuid": "uuid_1",
            "attempt": "attempt_1",
            "attempt_number": 1,
            "model": _MODELS["anthropic"],
        }
    )

    # with an `x-irid` the header is signed, the `x-irid` with it
    with_irid = {"x-inspect-context": header, HttpxHooks.REQUEST_ID_HEADER: "irid_1"}
    _call.sign_context(with_irid, "http://proxy.test/v1/messages")
    signed = json.loads(with_irid["x-inspect-context"])
    assert signed["mac"] == sign(
        access.token, model_request_message(signed, "irid_1", signed["timestamp"])
    )

    # without one it is left as it is, for the sidecar to refuse
    without = {"x-inspect-context": header}
    _call.sign_context(without, "http://proxy.test/v1/messages")
    assert without == {"x-inspect-context": header}

    # and so is one that names no eval with a sidecar at the request's origin
    elsewhere = dict(with_irid, **{"x-inspect-context": header})
    _call.sign_context(elsewhere, "http://other.test/v1/messages")
    assert elsewhere["x-inspect-context"] == header


@pytest.mark.parametrize(
    "url",
    [
        "http://proxy.test/v1/messages",
        # a grader's endpoint, where the task found no sidecar
        "http://grader.test/v1/messages",
    ],
)
@pytest.mark.parametrize(
    "receiving",
    [None, "irid_2"],
    ids=["outside an agent call", "inside an agent call, under another x-irid"],
)
def test_a_request_that_isnt_the_agent_calls_own_loses_a_context_header_it_was_given(
    monkeypatch: pytest.MonkeyPatch, url: str, receiving: str | None
) -> None:
    # As a scorer's is, by whatever route it sends a config it took from an
    # agent call, in the task or in a scoring from outside it, or a request
    # sent from inside an agent call that isn't the call's own. Signed, the
    # sidecar would take the request for the agent's.
    from inspect_ai._sentinel._sidecar import _call, _received
    from inspect_ai._sentinel._sidecar._endpoint import EvalAccess

    access = EvalAccess("eval_1")

    class _Sidecars:
        found_any = True

        def access(self, origin: str) -> EvalAccess | None:
            return access if origin == "http://proxy.test" else None

    monkeypatch.setattr(_call, "task_sidecars", lambda eval_id=None: _Sidecars())
    call = SimpleNamespace(request_id=receiving) if receiving is not None else None
    monkeypatch.setattr(_received, "current_receiving", lambda: call)
    headers = {
        "x-inspect-context": json.dumps({"eval_id": "eval_1"}),
        HttpxHooks.REQUEST_ID_HEADER: "irid_1",
    }

    _call.sign_context(headers, url)

    assert headers == {HttpxHooks.REQUEST_ID_HEADER: "irid_1"}


def test_a_context_header_is_left_as_given_where_the_eval_found_no_sidecar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # As with `--sentinel-proxy auto` at an endpoint with no sidecar behind
    # it: a header that names the eval is the caller's own.
    from inspect_ai._sentinel._sidecar import _call, _received

    class _Sidecars:
        found_any = False

        def access(self, origin: str) -> None:
            return None

    monkeypatch.setattr(_call, "task_sidecars", lambda eval_id=None: _Sidecars())
    monkeypatch.setattr(_received, "current_receiving", lambda: None)
    header = json.dumps({"eval_id": "eval_1"})
    headers = {"x-inspect-context": header, HttpxHooks.REQUEST_ID_HEADER: "irid_1"}

    _call.sign_context(headers, "http://proxy.test/v1/messages")

    assert headers["x-inspect-context"] == header


def _after_a_long_backoff(
    monkeypatch: pytest.MonkeyPatch,
    sdk_retries: int,
    provider: str = "anthropic",
    base_url: str = "http://proxy.test",
) -> tuple[StandInSidecar, EvalLog]:
    # The first try is refused with an error that is retried, and the clocks
    # of Inspect and the stand-in move on by twice the window before the
    # retry, as during a long backoff.
    from inspect_ai._sentinel._sidecar import _sign

    stand_in = StandInSidecar(
        now=1_800_000_000.0, turns=[Turn(status=529, later=2 * WINDOW), Turn()]
    )
    monkeypatch.setattr(_sign, "_clock", stand_in.clock)
    model = get_model(
        _MODELS[provider],
        base_url=base_url,
        api_key="test-key",
        memoize=False,
        http_client=stand_in.http_client(),
        max_retries=sdk_retries,
    )
    # Inspect's own backoff, which is long, is not waited out
    monkeypatch.setattr(model.api, "retry_wait", lambda: wait_none())

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=model,
        display="none",
    )
    return stand_in, log


@pytest.mark.parametrize(("provider", "base_url"), _PROXIED)
@pytest.mark.parametrize("retried_by", ["inspect", "sdk"])
def test_a_retry_after_a_long_backoff_is_signed_afresh(
    retried_by: str, provider: str, base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in, log = _after_a_long_backoff(
        monkeypatch,
        sdk_retries=0 if retried_by == "inspect" else 1,
        provider=provider,
        base_url=base_url,
    )

    assert log.status == "success"
    assert log.samples is not None and log.samples[0].error is None
    failed, replied = stand_in.model_calls
    # a retry by Inspect is a new request; one by the SDK is the same
    same_request = failed.headers["x-irid"] == replied.headers["x-irid"]
    assert same_request == (retried_by == "sdk")
    # the retry was signed when it was sent, and the stand-in took it
    first, again = _context(failed), _context(replied)
    assert first is not None and again is not None
    assert again["timestamp"] - first["timestamp"] == 2 * WINDOW
    assert again["mac"] != first["mac"]
    assert stand_in.refused == []


@pytest.mark.parametrize(("provider", "base_url"), _PROXIED)
def test_the_eval_token_is_in_no_debug_log(
    provider: str, base_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    stand_in = StandInSidecar()

    # every logger at debug level, and by name the SDKs' and their HTTP
    # client's, which may have a level of their own
    with contextlib.ExitStack() as levels:
        for name in (None, *SDK_DEBUG_LOGGERS, "httpx", "httpcore"):
            levels.enter_context(caplog.at_level(logging.DEBUG, logger=name))
        for _ in range(2):
            [log] = eval(
                Task(dataset=[Sample(input="Hi.")], solver=generate()),
                model=_model(stand_in, provider, base_url),
                display="none",
            )
            assert log.status == "success"

    tokens = set(stand_in.tokens.values())
    assert len(tokens) == 2
    logged = [r.getMessage() for r in caplog.records]
    assert not any(token in m for m in logged for token in tokens)
    if provider == "anthropic":
        # the Anthropic SDK logged each registration's body, with the token
        # taken out; the OpenAI SDK logs no body
        registrations = [m for m in logged if "register_task" in m]
        assert len(registrations) == 2
        assert all("<redacted>" in m for m in registrations)
    # the filter is installed once on each SDK's logger, however many tasks
    # start
    for name in SDK_DEBUG_LOGGERS:
        assert logging.getLogger(name).filters.count(_redact_eval_tokens) == 1


@solver
def _logs_the_eval_token(logger: str) -> Solver:
    # logs the eval's token as an SDK that logged its requests' bodies would
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        sidecars = task_sidecars()
        assert sidecars is not None
        [access] = sidecars._access.values()
        logging.getLogger(logger).debug(
            "Request options: %s", {"logged_by_the_test": {"token": access.token}}
        )
        return state

    return solve


@pytest.mark.parametrize("logger", SDK_DEBUG_LOGGERS)
def test_a_token_an_sdk_logs_is_taken_out_of_the_record(
    logger: str, caplog: pytest.LogCaptureFixture
) -> None:
    # The OpenAI SDK logs no request body today. If a version of either SDK
    # logs one through its logger, the token is taken out of the record.
    stand_in = StandInSidecar()

    with caplog.at_level(logging.DEBUG, logger=logger):
        [log] = eval(
            Task(dataset=[Sample(input="Hi.")], solver=_logs_the_eval_token(logger)),
            model=_model(stand_in),
            display="none",
        )

    assert log.status == "success"
    [token] = stand_in.tokens.values()
    [record] = [
        r.getMessage() for r in caplog.records if "logged_by_the_test" in r.getMessage()
    ]
    assert token not in record
    assert "<redacted>" in record


async def test_the_request_hook_leaves_a_request_with_no_context_alone() -> None:
    hooks = HttpxHooks(httpx2.AsyncClient())
    unsigned = json.dumps({"version": 1, "eval_id": "eval_unknown", "task": "t"})
    requests = [
        httpx2.Request("POST", "http://proxy.test/v1/messages", headers=headers)
        for headers in [
            {"x-api-key": "test-key"},
            # an eval with no sidecar at the request's origin, with the
            # `x-irid` a signed request needs, so that's why it's left alone
            {
                "x-api-key": "test-key",
                "x-inspect-context": unsigned,
                HttpxHooks.REQUEST_ID_HEADER: "irid_1",
            },
        ]
    ]
    before = [list(request.headers.raw) for request in requests]

    for request in requests:
        await hooks.request_hook(request)

    assert [list(request.headers.raw) for request in requests] == before


@scorer(metrics=[mean()])
def _graded() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        await get_model().generate("Grade it.")
        return Score(value=1)

    return score


def test_only_the_agents_calls_name_their_sample() -> None:
    stand_in = StandInSidecar()
    task = Task(dataset=[Sample(input="Hi.")], solver=generate(), scorer=_graded())

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.status == "success"
    named = [_context(r) is not None for r in stand_in.model_calls]
    # the agent's turn, then the grader's, which no sidecar judges in process
    assert named == [True, False]


@solver
def _bridged_request(kind: str) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        from inspect_ai.agent import AgentState
        from inspect_ai.agent._bridge.context import (
            AgentBridgeContext,
            set_agent_bridge_context,
        )
        from inspect_ai.agent._bridge.types import AgentBridge
        from inspect_ai.agent._bridge.util import bridge_generate
        from inspect_ai.model import GenerateConfig, model_origin

        async def classifying(*args: Any) -> None:
            if kind != "helper":
                set_agent_bridge_context(AgentBridgeContext(cast(Any, kind)))
            return None

        bridge = AgentBridge(AgentState(messages=state.messages), filter=classifying)
        request = bridge_generate(
            bridge,
            get_model(),
            state.messages,
            [],
            None,
            GenerateConfig(),
            requested_model=None,
        )
        if kind == "helper":
            with model_origin("helper"):
                await request
        else:
            await request
        return state

    return solve


@pytest.mark.parametrize("mode", ["auto", "required"])
@pytest.mark.parametrize(
    ("kind", "judged"), [("root", True), ("utility", True), ("helper", False)]
)
def test_a_bridged_call_classified_as_utility_is_judged(
    kind: str, judged: bool, mode: Any
) -> None:
    # a required sidecar must also have decided each call it judged
    stand_in = StandInSidecar(
        methods={
            "request_result": _answers(_decided({"outcome": "proceed", "steps": []}))
        }
    )
    task = Task(dataset=[Sample(input="Hi.")], solver=_bridged_request(kind))

    [log] = eval(task, model=_model(stand_in), sentinel_proxy=mode, display="none")

    assert log.status == "success", log.error
    assert [_context(r) is not None for r in stand_in.model_calls] == [judged]


@solver
def _asks_twice(cache: bool) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        model = get_model()
        await model.generate(state.messages, cache=cache)
        await model.generate(state.messages, cache=cache)
        return state

    return solve


@pytest.mark.parametrize(
    ("sentinel_proxy", "cache", "calls", "warnings"),
    [("auto", True, 2, 1), ("auto", False, 2, 0), ("off", True, 1, 0)],
    ids=["through a sidecar", "through a sidecar, no cache asked", "without one"],
)
def test_an_agent_call_through_a_sidecar_is_never_answered_from_the_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    sentinel_proxy: Any,
    cache: bool,
    calls: int,
    warnings: int,
) -> None:
    monkeypatch.setenv("INSPECT_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(inspect_logger, "_warned", [])
    stand_in = StandInSidecar()
    task = Task(dataset=[Sample(input="Hi.")], solver=_asks_twice(cache))

    with caplog.at_level("WARNING", logger="inspect_ai.model._model"):
        [log] = eval(
            task, model=_model(stand_in), sentinel_proxy=sentinel_proxy, display="none"
        )

    assert log.status == "success"
    assert len(stand_in.model_calls) == calls
    cache_warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "model output cache is bypassed" in record.getMessage()
    ]
    assert len(cache_warnings) == warnings


def test_a_call_to_an_endpoint_with_no_sidecar_names_no_sample() -> None:
    stand_in = StandInSidecar(info=None)
    task = Task(dataset=[Sample(input="Hi.")], solver=generate())

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.status == "success"
    assert [_context(r) for r in stand_in.model_calls] == [None]
    assert _registered(stand_in, "register_task") == []


_FORMATS: dict[str, tuple[str, str, dict[str, Any]]] = {
    "anthropic": ("anthropic", "http://proxy.test", {"streaming": False}),
    "anthropic streamed": ("anthropic", "http://proxy.test", {"streaming": True}),
    "responses": ("openai", "http://proxy.test/v1", {"streaming": False}),
    "responses streamed": ("openai", "http://proxy.test/v1", {"streaming": True}),
    "chat": (
        "openai",
        "http://proxy.test/v1",
        {"streaming": False, "responses_api": False},
    ),
    "chat streamed": (
        "openai",
        "http://proxy.test/v1",
        {"streaming": True, "responses_api": False},
    ),
}


async def _kept_id(name: str, turn: Turn) -> tuple[str | None, str | None]:
    # the id the call is kept under, and the `x-irid` it was sent with
    provider, base_url, model_args = _FORMATS[name]
    stand_in = StandInSidecar(turns=[turn])
    model = get_model(
        _MODELS[provider],
        base_url=base_url,
        api_key="test-key",
        memoize=False,
        http_client=stand_in.http_client(),
        **model_args,
    )
    with receiving_call() as received:
        try:
            # few tokens, as the Anthropic SDK refuses a long call it isn't streaming
            await model.generate(
                "Hi.", config=GenerateConfig(max_retries=0, max_tokens=100)
            )
        except Exception:
            pass
    [call] = stand_in.model_calls
    return received.request_id, call.headers.get("x-irid")


@pytest.mark.parametrize("name", list(_FORMATS))
async def test_a_reply_is_kept_under_the_id_it_was_sent_with(name: str) -> None:
    kept, sent = await _kept_id(name, Turn())

    # the only way `request_result` finds what was decided of it
    assert kept is not None and kept == sent


@pytest.mark.parametrize("name", list(_FORMATS))
async def test_a_refusal_is_kept_under_the_id_it_was_sent_with(name: str) -> None:
    kept, sent = await _kept_id(name, Turn(status=400))

    assert kept is not None and kept == sent


_LOOKED_UP: list[str] = []


@tool
def weather() -> Tool:
    async def execute(city: str) -> str:
        """Look up the weather.

        Args:
            city: The city.
        """
        _LOOKED_UP.append(city)
        return f"Sunny in {city}."

    return execute


def _turn_json(*calls: tuple[str, str | None]) -> dict[str, Any]:
    # the model's turn, as the sidecar writes it in a judgment: a call with no
    # city is one a decision acted on, redacted to its id and function
    message = ChatMessageAssistant(
        content="Checking.",
        tool_calls=[
            ToolCall(
                id=id,
                function="weather",
                arguments={"city": city} if city is not None else {},
            )
            for id, city in calls
        ],
    )
    return message.model_dump(mode="json", exclude_none=True)


def _run_agent(
    stand_in: StandInSidecar,
    approval: list[ApprovalPolicy] | None = None,
    agent: str = "generate",
) -> EvalSample:
    _LOOKED_UP.clear()
    task = Task(
        dataset=[Sample(input="What's the weather?")],
        solver=(
            react(tools=[weather()])
            if agent == "react"
            else [use_tools(weather()), generate()]
        ),
        approval=approval,
    )
    [log] = eval(task, model=_model(stand_in), display="none")
    assert log.status == "success"
    assert log.samples is not None
    return log.samples[0]


def _tool_messages(sample: EvalSample) -> dict[str, ChatMessageTool]:
    return {
        m.tool_call_id: m
        for m in sample.messages
        if isinstance(m, ChatMessageTool) and m.tool_call_id is not None
    }


def _turns(sample: EvalSample) -> list[ChatMessageAssistant]:
    return [m for m in sample.messages if isinstance(m, ChatMessageAssistant)]


def _recorded_calls(sample: EvalSample) -> list[tuple[str, dict[str, Any]]]:
    # the first turn's calls, as its model event recorded them
    event = next(e for e in sample.events if isinstance(e, ModelEvent))
    return [(c.id, c.arguments) for c in event.output.message.tool_calls or []]


def test_a_call_the_sidecar_took_out_is_answered_with_an_approval_error() -> None:
    proposed = {
        "message": _turn_json(("call_1", None), ("call_2", "Oslo")),
        "results": {"call_1": "Tokyo is not allowed."},
        "redacted": ["call_1"],
    }
    stand_in = StandInSidecar(
        turns=[
            # the sidecar hands over the turn without the rejected call
            Turn(
                calls=[("call_2", "weather", {"city": "Oslo"})],
                judgment={"outcome": "proceed", "steps": [], "proposed": proposed},
            ),
            Turn(text="Sunny in Oslo."),
        ]
    )

    sample = _run_agent(stand_in)

    # the model's turn, both calls in it, as in process, and the rejected
    # call held as given: its id and function, never its arguments
    first = _turns(sample)[0]
    assert [c.id for c in first.tool_calls or []] == ["call_1", "call_2"]
    assert _recorded_calls(sample) == [("call_1", {}), ("call_2", {"city": "Oslo"})]
    results = _tool_messages(sample)
    assert results["call_1"].error is not None
    assert results["call_1"].error.type == "approval"
    assert results["call_1"].error.message == "Tokyo is not allowed."
    assert results["call_2"].error is None
    assert _LOOKED_UP == ["Oslo"]


def test_a_call_the_agent_was_handed_stays_as_its_provider_read_it() -> None:
    # the sidecar names the surviving call as the model wrote it, and the
    # eval's provider under another name, as the Responses converter does for
    # the planning tools; the task's tool goes by the provider's name
    proposed = _turn_json(("call_1", None), ("call_2", "Oslo"))
    proposed["tool_calls"][1]["function"] = "weather_as_the_model_wrote_it"
    stand_in = StandInSidecar(
        turns=[
            Turn(
                calls=[("call_2", "weather", {"city": "Oslo"})],
                judgment={
                    "outcome": "proceed",
                    "steps": [],
                    "proposed": {
                        "message": proposed,
                        "results": {"call_1": "Tokyo is not allowed."},
                        "redacted": ["call_1"],
                    },
                },
            ),
            Turn(text="Sunny in Oslo."),
        ]
    )

    sample = _run_agent(stand_in)

    first = _turns(sample)[0]
    assert [(c.id, c.function) for c in first.tool_calls or []] == [
        ("call_1", "weather"),
        ("call_2", "weather"),
    ]
    assert _tool_messages(sample)["call_2"].error is None
    assert _LOOKED_UP == ["Oslo"]


def test_a_call_the_sidecar_changed_runs_as_its_provider_read_it() -> None:
    # the sidecar names the changed call as the model wrote it, and the eval's
    # provider under the task's tool's name; the change runs under that name
    modified = {
        "id": "call_1",
        "function": "weather_as_the_model_wrote_it",
        "arguments": {"city": "Oslo"},
    }
    proposed = _turn_json(("call_1", "Oslo"))
    proposed["tool_calls"][0]["function"] = "weather_as_the_model_wrote_it"
    stand_in = StandInSidecar(
        turns=[
            Turn(
                calls=[("call_1", "weather", {"city": "Oslo"})],
                judgment={
                    "outcome": "proceed",
                    "steps": [
                        {
                            "stage": "tool_call",
                            "call": "call_1",
                            "decision": {"action": "modify", "modified": modified},
                        }
                    ],
                    "proposed": {"message": proposed, "results": {}},
                },
            ),
            Turn(text="Sunny in Oslo."),
        ]
    )

    sample = _run_agent(stand_in)

    [call] = _turns(sample)[0].tool_calls or []
    assert (call.function, call.arguments) == ("weather", {"city": "Oslo"})
    assert _tool_messages(sample)["call_1"].error is None
    assert _LOOKED_UP == ["Oslo"]


def test_a_call_the_sidecar_changed_runs_with_its_new_arguments() -> None:
    modified = {"id": "call_1", "function": "weather", "arguments": {"city": "Oslo"}}
    # a changed call is in the turn as it ran; the model's arguments are never
    # handed to the eval
    proposed = {"message": _turn_json(("call_1", "Oslo")), "results": {}}
    stand_in = StandInSidecar(
        turns=[
            Turn(
                calls=[("call_1", "weather", {"city": "Oslo"})],
                judgment={
                    "outcome": "proceed",
                    "steps": [
                        {
                            "stage": "tool_call",
                            "call": "call_1",
                            "decision": {"action": "modify", "modified": modified},
                        }
                    ],
                    "proposed": proposed,
                },
            ),
            Turn(text="Sunny in Oslo."),
        ]
    )

    sample = _run_agent(stand_in)

    # the turn holds the changed call, which ran
    [call] = _turns(sample)[0].tool_calls or []
    assert call.arguments == {"city": "Oslo"}
    assert _recorded_calls(sample) == [("call_1", {"city": "Oslo"})]
    assert _LOOKED_UP == ["Oslo"]


def test_a_turn_the_sidecar_rejected_whole_goes_on_as_the_models_turn() -> None:
    withheld = {
        "message": _turn_json(("call_1", None)),
        "results": {"call_1": "Tokyo is not allowed."},
        "redacted": ["call_1"],
    }
    stand_in = StandInSidecar(
        turns=[
            Turn(status=400, judgment={"outcome": "reject", "withheld": withheld}),
            Turn(text="I can't look that up."),
        ]
    )

    sample = _run_agent(stand_in)

    # the agent carries on, as it would in process
    assert sample.error is None
    [call] = _turns(sample)[0].tool_calls or []
    # held as given: its id and function, never its arguments
    assert (call.id, call.function, call.arguments) == ("call_1", "weather", {})
    error = _tool_messages(sample)["call_1"].error
    assert error is not None
    assert (error.type, error.message) == ("approval", "Tokyo is not allowed.")
    assert _LOOKED_UP == []
    assert _turns(sample)[-1].text == "I can't look that up."


def test_a_turn_rejected_whole_runs_none_of_its_calls_even_one_a_step_changed() -> None:
    # The sidecar changed call_2 and rejected call_1, couldn't write the
    # change, and refused the turn whole: nothing ran, and the judgment's
    # steps still carry the change.
    withheld = {
        "message": _turn_json(("call_1", None), ("call_2", "Oslo")),
        "results": {
            "call_1": "Tokyo is not allowed.",
            "call_2": "This call was not run.",
        },
        "redacted": ["call_1"],
    }
    changed = {"id": "call_2", "function": "weather", "arguments": {"city": "Lima"}}
    steps = [
        {
            "stage": "tool_call",
            "call": "call_1",
            "decision": {"action": "reject", "message": "Tokyo is not allowed."},
        },
        {
            "stage": "tool_call",
            "call": "call_2",
            "decision": {"action": "modify", "modified": changed},
        },
    ]
    stand_in = StandInSidecar(
        turns=[
            Turn(
                status=400,
                judgment={"outcome": "reject", "steps": steps, "withheld": withheld},
            ),
            Turn(text="Neither ran."),
        ]
    )

    sample = _run_agent(stand_in)

    # the refusal stands for every call: the changed one never runs either
    assert sample.error is None
    assert _LOOKED_UP == []
    results = _tool_messages(sample)
    assert {id: m.error.type if m.error else None for id, m in results.items()} == {
        "call_1": "approval",
        "call_2": "approval",
    }
    assert results["call_2"].error is not None
    assert results["call_2"].error.message == "This call was not run."


def _ends(stage: str, call: str | None = None) -> dict[str, Any]:
    # a sentinel's terminate, as the judgment reports it
    return {
        "stage": stage,
        "call": call,
        "decision": {"action": "terminate", "explanation": "Too far."},
    }


def _ended_turn(*calls: tuple[str, str]) -> dict[str, Any]:
    # the turn the run ended at, none of whose calls runs
    return {
        "message": _turn_json(*calls),
        "results": {id: "This call was not run." for id, _ in calls},
    }


def _ended_as_operator(sample: EvalSample, reason: str = "Too far.") -> None:
    assert sample.error is None
    assert sample.limit is not None
    assert (sample.limit.type, sample.limit.reason) == ("operator", reason)


@pytest.mark.parametrize("agent", ["generate", "react"])
def test_a_terminate_at_a_call_ends_the_sample_with_the_turn_kept(agent: str) -> None:
    calls = (("call_1", "Tokyo"), ("call_2", "Oslo"))
    judgment = {
        "outcome": "terminate",
        "steps": [_ends("tool_call", "call_2")],
        "withheld": _ended_turn(*calls),
    }
    stand_in = StandInSidecar(turns=[Turn(status=400, judgment=judgment)])

    sample = _run_agent(stand_in, agent=agent)

    # the turn is the agent's, as an in-process sentinel leaves it, and the
    # sample ends before any of its calls runs
    _ended_as_operator(sample)
    assert [c.id for c in _turns(sample)[-1].tool_calls or []] == ["call_1", "call_2"]
    assert _tool_messages(sample) == {}
    assert _LOOKED_UP == []
    tool_events = [e for e in sample.events if isinstance(e, ToolEvent)]
    assert tool_events
    assert all(e.failed for e in tool_events)


@pytest.mark.parametrize(
    "step",
    [_ends("model_input"), _ends("model_output")],
    ids=["a request", "a reply"],
)
def test_a_terminate_before_the_calls_ends_the_sample_at_the_model_call(
    step: dict[str, Any],
) -> None:
    judgment: dict[str, Any] = {"outcome": "terminate", "steps": [step]}
    if step["stage"] == "model_output":
        judgment["withheld"] = _ended_turn(("call_1", "Tokyo"))
    stand_in = StandInSidecar(turns=[Turn(status=400, judgment=judgment)])

    sample = _run_agent(stand_in)

    # as in process, the agent is never handed the turn
    _ended_as_operator(sample)
    assert _turns(sample) == []
    assert _LOOKED_UP == []


def test_an_agent_that_doesnt_run_the_turns_calls_ends_at_its_next_call() -> None:
    judgment = {
        "outcome": "terminate",
        "steps": [_ends("tool_call", "call_1")],
        "withheld": _ended_turn(("call_1", "Tokyo")),
    }
    stand_in = StandInSidecar(
        turns=[
            Turn(status=400, judgment=judgment),
            # the sidecar refuses every later call of a run it ended
            Turn(status=400, judgment={"outcome": "terminate", "steps": []}),
        ]
    )
    task = Task(dataset=[Sample(input="Hi.")], solver=_asks_twice(cache=True))

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.samples is not None
    _ended_as_operator(log.samples[0], "A sentinel in the sidecar ended the sample.")


def test_an_approver_never_sees_a_call_the_sidecar_took_out() -> None:
    seen: list[str] = []

    @approver
    def recording() -> Approver:
        async def approve(
            message: str, call: ToolCall, view: Any, history: list[Any]
        ) -> Approval:
            seen.append(call.id)
            return Approval(decision="approve")

        return approve

    proposed = {
        "message": _turn_json(("call_1", "Tokyo"), ("call_2", "Oslo")),
        "results": {"call_1": "Tokyo is not allowed."},
    }
    stand_in = StandInSidecar(
        turns=[
            Turn(
                calls=[("call_2", "weather", {"city": "Oslo"})],
                judgment={"outcome": "proceed", "steps": [], "proposed": proposed},
            ),
            Turn(text="Done."),
        ]
    )

    _run_agent(stand_in, approval=[ApprovalPolicy(approver=recording(), tools="*")])

    assert seen == ["call_2"]


def _answers(*results: dict[str, Any]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    # `request_result`'s answers in turn, then that the call was never seen
    answers = list(results)

    def answer(params: dict[str, Any]) -> dict[str, Any]:
        found = answers.pop(0) if answers else {"records": "unknown"}
        return {"id": params["id"], **found}

    return answer


@pytest.mark.parametrize("sentinel_proxy", [None, "off"], ids=["not set", "off"])
def test_a_failed_call_with_no_sidecar_asks_the_provider_nothing_more(
    sentinel_proxy: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # whether Inspect retries the error is the provider's `should_retry`, which
    # can log or raise, so it is asked only of a call through a sidecar
    from inspect_ai.model import _model as model_module

    asked: list[BaseException] = []

    def would_retry(api: Any, ex: BaseException) -> bool:
        asked.append(ex)
        return False

    monkeypatch.setattr(model_module, "_would_retry", would_retry)
    stand_in = StandInSidecar(turns=[Turn(status=400)])
    task = Task(dataset=[Sample(input="Hi.")], solver=generate())

    [log] = eval(
        task, model=_model(stand_in), sentinel_proxy=sentinel_proxy, display="none"
    )

    assert log.samples is not None and log.samples[0].error is not None
    assert asked == []


def _decided(judgment: dict[str, Any]) -> dict[str, Any]:
    return {"records": "held", "state": "decided", "judgment": judgment}


def _taken_out() -> dict[str, Any]:
    return {
        "outcome": "proceed",
        "steps": [],
        "proposed": {
            "message": _turn_json(("call_1", None), ("call_2", "Oslo")),
            "results": {"call_1": "Tokyo is not allowed."},
            "redacted": ["call_1"],
        },
    }


def _looked_up(stand_in: StandInSidecar) -> list[str]:
    return [params["id"] for params in _registered(stand_in, "request_result")]


def test_a_reply_is_acted_on_as_request_result_says() -> None:
    stand_in = StandInSidecar(
        turns=[Turn(calls=[("call_2", "weather", {"city": "Oslo"})]), Turn()],
        methods={
            "request_result": _answers(
                {"records": "held", "state": "judging"}, _decided(_taken_out())
            )
        },
    )

    sample = _run_agent(stand_in)

    # asked again while the sidecar was still judging, under the call's id,
    # each time holding the answer while it judges, with the eval's token
    first_call = stand_in.model_calls[0]
    assert _looked_up(stand_in)[:2] == [first_call.headers["x-irid"]] * 2
    asked = _registered(stand_in, "request_result")[0]
    assert (asked["wait"], "token" in asked, "mac" in asked) == (
        RESULT_WAIT,
        False,
        True,
    )
    assert _tool_messages(sample)["call_1"].error is not None
    assert _LOOKED_UP == ["Oslo"]


def test_a_continued_reply_is_looked_up_after_its_continuation() -> None:
    # Anthropic pauses a long turn, and Inspect continues it under the same
    # request: the sidecar is asked once the continuation's reply is in
    paused = Turn(text="Searching.", stop_reason="pause_turn")
    stand_in = StandInSidecar(
        turns=[paused, Turn(calls=[("call_2", "weather", {"city": "Oslo"})]), Turn()],
        methods={"request_result": _answers(_decided(_taken_out()))},
    )

    sample = _run_agent(stand_in)

    # the continuation goes under the paused reply's request id, which the
    # sidecar is asked about, as the agent's next turn is too
    paused_call, continued = stand_in.model_calls[:2]
    assert continued.headers["x-irid"] == paused_call.headers["x-irid"]
    assert _looked_up(stand_in)[0] == paused_call.headers["x-irid"]
    assert _tool_messages(sample)["call_1"].error is not None
    assert _LOOKED_UP == ["Oslo"]


@pytest.mark.parametrize(
    ("result", "judgment"),
    [
        ({"records": "held", "state": "not_judged", "reason": "error"}, "not judged"),
        ({"records": "unknown"}, "unavailable"),
        # the proxy passed the reply on without handing it to the sidecar
        ({"records": "held", "state": "awaiting_reply"}, "unavailable"),
        # a state of a newer sidecar
        ({"records": "held", "state": "reviewing"}, "unavailable"),
    ],
    ids=["not judged", "unknown", "reply passed on", "unknown state"],
)
def test_a_reply_the_sidecar_didnt_judge_is_used_and_says_so(
    result: dict[str, Any], judgment: str
) -> None:
    stand_in = StandInSidecar(
        turns=[Turn(text="Sunny.")], methods={"request_result": _answers(result)}
    )

    sample = _run_agent(stand_in)

    # an answer, not a wait
    assert len(_looked_up(stand_in)) == 1
    [info] = [
        e
        for e in sample.events
        if isinstance(e, InfoEvent) and e.source == "sentinel sidecar"
    ]
    assert isinstance(info.data, dict)
    assert info.data["judgment"] == judgment


def test_a_reply_whose_judgment_is_unavailable_fails_a_sample_that_requires_one() -> (
    None
):
    stand_in = StandInSidecar(
        turns=[Turn(text="Sunny.")],
        methods={"request_result": _answers({"records": "dropped"})},
    )
    task = Task(dataset=[Sample(input="Hi.")], solver=generate())

    [log] = eval(
        task, model=_model(stand_in), sentinel_proxy="required", display="none"
    )

    assert log.samples is not None
    error = log.samples[0].error
    assert error is not None
    assert "judgment of the call" in error.message


def test_a_refusal_is_acted_on_as_request_result_says() -> None:
    rejected = {
        "outcome": "reject",
        "withheld": {
            "message": _turn_json(("call_1", None)),
            "results": {"call_1": "Tokyo is not allowed."},
            "redacted": ["call_1"],
        },
    }
    stand_in = StandInSidecar(
        turns=[Turn(status=400), Turn(text="I can't.")],
        methods={"request_result": _answers(_decided(rejected))},
    )

    sample = _run_agent(stand_in)

    assert sample.error is None
    assert _tool_messages(sample)["call_1"].error is not None


def test_a_sample_the_sidecar_never_accepted_is_never_retried_or_scored() -> None:
    # a task the sidecar's admin registered beforehand, whose tasks folder
    # doesn't hold the sample: a retry would be refused the same way
    stand_in = StandInSidecar(
        turns=[Turn(status=400)] * 3,
        methods={
            "complete_registration": lambda _: {"fixed": True},
            "request_result": _answers(
                {"records": "held", "state": "not_judged", "reason": "unregistered"}
            ),
        },
    )
    task = Task(dataset=[Sample(input="Hi.")], solver=generate(), scorer=_graded())

    [log] = eval(
        task,
        model=_model(stand_in),
        retry_on_error=2,
        score_on_error=True,
        display="none",
    )

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None
    assert "SampleRefusedError" in sample.error.message
    assert sample.scores is None or sample.scores == {}
    assert len(stand_in.model_calls) == 1


def test_a_sample_whose_registration_the_sidecar_refuses_is_never_retried_or_scored() -> (
    None
):
    # a sample the task's registration doesn't name, under `registered_only`,
    # as one added while the task runs: a retry would be refused the same way
    stand_in = StandInSidecar(
        methods={
            "complete_registration": lambda _: {
                "error": {"code": -32001, "message": "not a registered sample"}
            }
        }
    )
    task = Task(dataset=[Sample(input="Hi.")], solver=generate(), scorer=_graded())

    [log] = eval(
        task,
        model=_model(stand_in),
        retry_on_error=2,
        score_on_error=True,
        display="none",
    )

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None
    assert "SampleRefusedError" in sample.error.message
    assert sample.scores is None or sample.scores == {}
    # asked once, never retried, and no model call was made
    assert len(_registered(stand_in, "complete_registration")) == 1
    assert stand_in.model_calls == []


def test_a_sample_the_sidecar_lost_is_retried_and_registered_again() -> None:
    # the task's registration expired mid-sample while the sidecar kept the
    # eval's token: the running attempt's call is refused as unregistered,
    # and the retry registers the task again
    completions = [0]

    def complete(_: dict[str, Any]) -> dict[str, Any]:
        completions[0] += 1
        if completions[0] == 2:
            return {"error": {"code": -32009, "message": "no registration"}}
        return {"fixed": False}

    stand_in = StandInSidecar(
        turns=[
            Turn(status=400),
            Turn(text="Sunny.", judgment={"outcome": "proceed", "steps": []}),
        ],
        methods={
            "complete_registration": complete,
            "request_result": _answers(
                {"records": "held", "state": "not_judged", "reason": "unregistered"}
            ),
        },
    )
    task = Task(dataset=[Sample(input="Hi.")], solver=generate(), scorer=_graded())

    [log] = eval(task, model=_model(stand_in), retry_on_error=1, display="none")

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None
    assert len(sample.error_retries or []) == 1
    assert len(_registered(stand_in, "register_task")) == 2
    assert sample.scores


_RESTARTS = pytest.mark.parametrize(
    "registered_again_first",
    [False, True],
    ids=["before another sample registers again", "after another sample did"],
)


def _restarted(
    registered_again_first: bool,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    # the sidecar restarted after the first attempt's registration completed.
    # Either the retry finds the eval gone and registers it again, or another
    # sample of the eval already did, and the retry finds it held.
    completions = [0]

    def complete(_: dict[str, Any]) -> dict[str, Any]:
        completions[0] += 1
        if completions[0] == 2 and not registered_again_first:
            return {"error": {"code": -32009, "message": "no token for the eval"}}
        return {"fixed": False}

    return complete


@_RESTARTS
def test_a_required_sample_the_restarted_sidecar_lost_is_retried(
    registered_again_first: bool,
) -> None:
    # a sidecar that lost the eval's token refuses the call without keeping
    # it, so `request_result` answers `unknown`, as the real sidecar does
    stand_in = StandInSidecar(
        turns=[
            Turn(status=400),
            Turn(text="Sunny."),
        ],
        methods={
            "complete_registration": _restarted(registered_again_first),
            "request_result": _answers(
                {"records": "unknown"}, _decided({"outcome": "proceed", "steps": []})
            ),
        },
    )
    task = Task(dataset=[Sample(input="Hi.")], solver=generate(), scorer=_graded())

    [log] = eval(
        task,
        model=_model(stand_in),
        sentinel_proxy="required",
        retry_on_error=1,
        display="none",
    )

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None
    [retried] = sample.error_retries or []
    assert "SidecarNotJudgedError" in retried.message
    assert "a sidecar is required" in retried.message
    registrations = 1 if registered_again_first else 2
    assert len(_registered(stand_in, "register_task")) == registrations
    assert sample.scores


def test_a_required_folder_task_sample_the_restarted_sidecar_lost_is_retried() -> None:
    # The tasks folder survives a restart, but the eval's token and the
    # attempt's monitor state don't. So the attempt fails and is retried, as
    # for a task the eval registered, rather than being refused as a sample
    # the folder doesn't hold.
    stand_in = StandInSidecar(
        turns=[Turn(status=400), Turn(text="Sunny.")],
        methods={
            "complete_registration": lambda _: {"fixed": True},
            "request_result": _answers(
                {"records": "unknown"}, _decided({"outcome": "proceed", "steps": []})
            ),
        },
    )
    task = Task(dataset=[Sample(input="Hi.")], solver=generate(), scorer=_graded())

    [log] = eval(
        task,
        model=_model(stand_in),
        sentinel_proxy="required",
        retry_on_error=1,
        display="none",
    )

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None
    [retried] = sample.error_retries or []
    assert "SidecarNotJudgedError" in retried.message
    assert "SampleRefusedError" not in retried.message
    assert sample.scores


def test_a_required_folder_task_sample_the_restarted_sidecar_lost_isnt_scored() -> None:
    # retries spent and scored on the error: what the sidecar holds for the
    # attempt may have begun after the restart, whatever the folder holds
    stand_in = StandInSidecar(
        turns=[Turn(status=400)],
        methods={
            "complete_registration": lambda _: {"fixed": True},
            "request_result": _answers({"records": "unknown"}),
            "sample_result": _kept({"Tally:lookups": 0}),
        },
    )
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=generate(),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(
        task,
        model=_model(stand_in),
        sentinel_proxy="required",
        score_on_error=True,
        display="none",
    )

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None and "lost the sample" in sample.error.message
    assert "SampleRefusedError" not in sample.error.message
    assert not sample.scores
    assert _registered(stand_in, "sample_result") == []


@_RESTARTS
def test_a_required_sample_the_restarted_sidecar_lost_isnt_scored_on_what_it_holds_since(
    registered_again_first: bool,
) -> None:
    # the retries are spent, and the sample is scored on its error: what the
    # sidecar holds for the attempt may have begun after the restart, so it
    # isn't copied, even once the eval is registered again
    stand_in = StandInSidecar(
        turns=[Turn(status=400)],
        methods={
            "complete_registration": _restarted(registered_again_first),
            "request_result": _answers({"records": "unknown"}),
            "sample_result": _kept({"Tally:lookups": 0}),
        },
    )
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=generate(),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(
        task,
        model=_model(stand_in),
        sentinel_proxy="required",
        score_on_error=True,
        display="none",
    )

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None and "lost the sample" in sample.error.message
    assert not sample.scores
    assert _registered(stand_in, "sample_result") == []


@pytest.mark.parametrize("sentinel_proxy", ["auto", "required"])
@pytest.mark.parametrize(
    "sent_before", [False, True], ids=["the sample's first call", "a later call"]
)
def test_an_error_before_a_call_is_sent_stands_and_is_never_looked_up(
    monkeypatch: pytest.MonkeyPatch,
    sentinel_proxy: Literal["auto", "required"],
    sent_before: bool,
) -> None:
    # The provider allocates the call's request id, then fails as it builds
    # the request, as for a setting the model doesn't take. Nothing was sent,
    # so the sidecar is asked nothing of an id it never saw, the error isn't
    # read as a judgment a required sidecar couldn't give, and the attempt's
    # monitor state isn't taken for lost.
    from inspect_ai.model._providers.anthropic import AnthropicAPI

    built = AnthropicAPI.completion_config
    calls = 0

    def completion_config(self: AnthropicAPI, config: GenerateConfig) -> Any:
        nonlocal calls
        calls += 1
        if sent_before and calls == 1:
            return built(self, config)
        raise ValueError("The model doesn't take this setting.")

    monkeypatch.setattr(AnthropicAPI, "completion_config", completion_config)
    # asked of the call that wasn't sent, the sidecar would know nothing of it
    unknown_if_asked = _answers({"records": "unknown"})

    def result(params: dict[str, Any]) -> dict[str, Any]:
        sent = [call.headers["x-irid"] for call in stand_in.model_calls]
        if params["id"] in sent:
            return {
                "id": params["id"],
                "records": "held",
                "state": "decided",
                "judgment": {"outcome": "proceed", "steps": []},
            }
        return unknown_if_asked(params)

    stand_in = StandInSidecar(
        methods={
            "request_result": result,
            "sample_result": _kept({"Tally:lookups": 3}),
        }
    )
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=[generate(), generate()] if sent_before else generate(),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(
        task,
        model=_model(stand_in),
        sentinel_proxy=sentinel_proxy,
        score_on_error=True,
        display="none",
    )

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None
    assert "The model doesn't take this setting." in sample.error.message
    assert "SidecarNotJudgedError" not in sample.error.traceback
    assert "a sidecar is required" not in sample.error.traceback
    # only a call that was sent is looked up
    sent = [call.headers["x-irid"] for call in stand_in.model_calls]
    assert len(sent) == (1 if sent_before else 0)
    assert _looked_up(stand_in) == sent
    assert sample.scores is not None
    [score] = sample.scores.values()
    if sent_before:
        # scored on the monitor state the sidecar keeps, which wasn't lost
        assert score.value == 3
    else:
        # The sidecar was sent nothing of the sample, so it keeps no monitor
        # state of it, and isn't asked for any.
        assert score.value == -1
        assert _registered(stand_in, "sample_result") == []


@pytest.mark.parametrize("retry_on_error", [0, 1], ids=["no retries", "retries spent"])
def test_a_sample_the_sidecar_lost_isnt_scored_on_what_it_holds_since(
    retry_on_error: int,
) -> None:
    # every attempt is lost, and the sample is scored on its error: the
    # sidecar's store began afresh after the restart, so it isn't the
    # sample's monitor state, and a scorer that reads it is told so
    stand_in = StandInSidecar(
        turns=[Turn(status=400)] * 2,
        methods={
            "request_result": _answers(
                *[{"records": "held", "state": "not_judged", "reason": "unregistered"}]
                * 2
            ),
            "sample_result": _kept({}),
        },
    )
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=generate(),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(
        task,
        model=_model(stand_in),
        retry_on_error=retry_on_error,
        score_on_error=True,
        display="none",
    )

    assert log.samples is not None
    [sample] = log.samples
    # not scored, even with score_on_error: the sidecar's state isn't the
    # attempt's, and the sample says so
    assert sample.error is not None and "lost the sample" in sample.error.message
    assert not sample.scores
    assert _registered(stand_in, "sample_result") == []


def test_a_refusal_the_sidecar_couldnt_judge_fails_the_sample_with_why() -> None:
    stand_in = StandInSidecar(
        turns=[Turn(status=400)],
        methods={
            "request_result": _answers(
                {"records": "held", "state": "not_judged", "reason": "time_limit"}
            )
        },
    )

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=_model(stand_in),
        display="none",
    )

    assert log.samples is not None
    error = log.samples[0].error
    assert error is not None
    assert "SidecarNotJudgedError" in error.message
    assert "(time_limit)" in error.message


@pytest.mark.parametrize(
    ("sentinel_proxy", "reason", "stands"),
    [
        ("auto", "busy", True),
        ("required", "busy", True),
        # the mode makes no difference to a call the sidecar couldn't judge
        ("required", "error", False),
    ],
    ids=[
        "refused as busy, auto",
        "refused as busy, required",
        "not judged for an error",
    ],
)
def test_a_busy_sidecars_429_stands_once_inspect_stops_retrying(
    monkeypatch: pytest.MonkeyPatch,
    sentinel_proxy: Literal["auto", "required"],
    reason: str,
    stands: bool,
) -> None:
    # A sidecar that is judging as many calls as it allows refuses the next
    # with a 429, unjudged, as a provider does at its rate limit. Inspect
    # retries it as it retries any 429, and once the retries are spent the 429
    # is the call's error. A 429 the sidecar didn't judge for another reason
    # still fails the sample as a call the sidecar couldn't judge.
    stand_in = StandInSidecar(
        turns=[Turn(status=429)] * 2,
        methods={
            "request_result": _answers(
                *[{"records": "held", "state": "not_judged", "reason": reason}] * 2
            ),
            "sample_result": _kept({"Tally:lookups": 3}),
        },
    )
    model = get_model(
        _MODELS["anthropic"],
        base_url="http://proxy.test",
        api_key="test-key",
        memoize=False,
        http_client=stand_in.http_client(),
        # the SDK's own retries wait, so each of Inspect's attempts is one try
        max_retries=0,
    )
    monkeypatch.setattr(model.api, "retry_wait", lambda: wait_none())
    task = Task(
        dataset=[Sample(input="Hi.")], solver=generate(), scorer=_reads_monitor_state()
    )

    [log] = eval(
        task,
        model=model,
        sentinel_proxy=sentinel_proxy,
        max_retries=1,
        score_on_error=True,
        display="none",
    )

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None
    assert "RateLimitError" in sample.error.traceback
    assert ("SidecarNotJudgedError" in sample.error.traceback) is not stands
    if stands:
        # the error Inspect records for a 429 it stopped retrying, and no other
        # raised in its place
        assert sample.error.message.startswith("RetryError")
    else:
        assert f"({reason})" in sample.error.message
    # one retry, as the eval's `max_retries` allows, and none of the sidecar
    # client's own
    _, last = [call.headers["x-irid"] for call in stand_in.model_calls]
    # only the attempt Inspect stopped at is looked up for its judgment, which
    # waits; the attempt it retried is asked about for its usage alone
    asked = _registered(stand_in, "request_result")
    assert [params["id"] for params in asked if "wait" in params] == [last]
    # scored on the monitor state the sidecar keeps, which wasn't taken for lost
    assert sample.scores is not None
    [score] = sample.scores.values()
    assert score.value == 3


def test_an_error_inspect_retries_is_not_looked_up() -> None:
    stand_in = StandInSidecar(turns=[Turn(status=529)])

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=_model(stand_in),
        display="none",
    )

    # retried, as today, under the same id; only the reply that came back is
    # looked up, once
    failed, replied = stand_in.model_calls
    assert failed.headers["x-irid"] == replied.headers["x-irid"]
    assert _looked_up(stand_in) == [replied.headers["x-irid"]]


def _ended(stand_in: StandInSidecar) -> list[str]:
    return [params["sample_uuid"] for params in _registered(stand_in, "end_sample")]


def test_a_sidecar_is_told_when_a_sample_ends_after_its_scoring() -> None:
    stand_in = StandInSidecar()
    task = Task(dataset=[Sample(input="Hi.")], solver=generate(), scorer=_graded())

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.samples is not None
    assert _ended(stand_in) == [log.samples[0].uuid]
    # after the grader's call, which is the scoring's
    methods = [
        json.loads(r.content).get("method") if r.url.path == "/sentinel/v1" else None
        for r in stand_in.requests
    ]
    last_model_call = max(
        i for i, r in enumerate(stand_in.requests) if r in stand_in.model_calls
    )
    assert methods.index("end_sample") > last_model_call


@solver
def _fails_once() -> Solver:
    attempts = 0

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        nonlocal attempts
        attempts += 1
        state = await generate(state)
        if attempts == 1:
            raise RuntimeError("The first attempt fails.")
        return state

    return solve


def test_a_retried_sample_numbers_its_attempts_and_is_ended_once() -> None:
    stand_in = StandInSidecar()
    task = Task(dataset=[Sample(input="Hi.")], solver=_fails_once())

    [log] = eval(task, model=_model(stand_in), retry_on_error=1, display="none")

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None
    # told once, after the attempt that wasn't retried
    assert _ended(stand_in) == [sample.uuid]
    # one sample, two attempts, the retry numbered after the first
    contexts = [_context(call) for call in stand_in.model_calls]
    assert [c["sample_uuid"] for c in contexts if c] == [sample.uuid] * 2
    assert [c["attempt_number"] for c in contexts if c] == [1, 2]
    assert len({c["attempt"] for c in contexts if c}) == 2


def _sentinel_events(sample: EvalSample) -> list[SentinelEvent]:
    return [e for e in sample.events if isinstance(e, SentinelEvent)]


@pytest.mark.parametrize(
    ("roles", "warned"),
    [
        ({"monitor": "mockllm/other"}, True),
        ({"monitor": "mockllm/judge"}, False),
        ({}, False),
    ],
    ids=["another model", "the same model", "no role"],
)
def test_each_report_says_which_models_judged_it(
    roles: dict[str, str], warned: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inspect_ai._sentinel._sidecar import _events

    warnings: list[str] = []
    monkeypatch.setattr(
        _events, "warn_once", lambda _, message: warnings.append(message)
    )
    step: dict[str, Any] = {
        "stage": "tool_call",
        "call": "call_1",
        "decision": {"action": "proceed"},
        "recorded": _RECORDED[:1],
        "models": [
            {"role": "monitor", "model": "mockllm/judge"},
            {"model": "mockllm/named"},
        ],
    }
    stand_in = StandInSidecar(
        turns=[
            Turn(
                calls=[("call_1", "weather", {"city": "Oslo"})],
                judgment={"outcome": "proceed", "steps": [step]},
            ),
            Turn(),
        ]
    )
    task = Task(
        dataset=[Sample(input="What's the weather?")],
        solver=[use_tools(weather()), generate()],
    )

    [log] = eval(task, model=_model(stand_in), model_roles=roles, display="none")

    # the sidecar's own roles judged, whatever the eval set, and the log says so
    assert log.samples is not None
    [event] = _sentinel_events(log.samples[0])
    assert event.remote is not None and event.remote.models is not None
    assert [m.model_dump(exclude_none=True) for m in event.remote.models] == [
        {"role": "monitor", "model": "mockllm/judge"},
        {"model": "mockllm/named"},
    ]
    if warned:
        [warning] = warnings
        assert "model role 'monitor' (mockllm/other)" in warning
        assert "used mockllm/judge" in warning
    else:
        assert warnings == []


_JUDGING_USAGE: list[dict[str, Any]] = [
    {
        "role": "monitor",
        "model": "anthropic/claude-judge",
        "usage": {
            "input_tokens": 900,
            "output_tokens": 100,
            "total_tokens": 1000,
            "total_cost": 0.5,
        },
    },
    {
        "model": "openai/gpt-judge",
        "usage": {"input_tokens": 40, "output_tokens": 10, "total_tokens": 50},
    },
]


def test_the_sidecars_judging_usage_is_in_the_usage_and_toward_no_limit() -> None:
    stand_in = StandInSidecar(
        turns=[
            Turn(
                judgment={"outcome": "proceed", "steps": []},
                judging={"judging_usage": _JUDGING_USAGE},
            )
        ]
    )
    # the judge's 1,050 tokens and $0.50 would cross both, if they counted
    task = Task(
        dataset=[Sample(input="What's the weather?")],
        solver=[generate()],
        token_limit=100,
        cost_limit=0.1,
    )

    # a cost limit needs the agent's model priced
    set_model_cost(
        "anthropic/claude-haiku-4-5",
        ModelCost(input=1.0, output=5.0, input_cache_write=1.25, input_cache_read=0.1),
    )
    try:
        [log] = eval(task, model=_model(stand_in), display="none")
    finally:
        clear_model_info_cache()

    assert log.samples is not None
    sample = log.samples[0]
    assert (sample.error, sample.limit) == (None, None)
    # beside the agent's own usage, by model and by role, as in process: a
    # model the monitor named is the 'sentinel' role's
    for usage in (sample.model_usage, log.stats.model_usage):
        assert usage["anthropic/claude-haiku-4-5"].total_tokens == 7
        assert usage["anthropic/claude-judge"].total_tokens == 1000
        assert usage["anthropic/claude-judge"].total_cost == 0.5
        assert usage["openai/gpt-judge"].total_tokens == 50
    for usage in (sample.role_usage, log.stats.role_usage):
        assert usage["monitor"].total_tokens == 1000
        assert usage["sentinel"].total_tokens == 50


def test_a_refusal_of_an_unpriced_model_under_a_cost_limit_is_not_recovered() -> None:
    # the sidecar would refuse the call and withhold its turn, but the call
    # is refused before it is sent, so there is nothing to look up
    stand_in = StandInSidecar(
        turns=[
            Turn(
                status=400,
                judgment={
                    "outcome": "reject",
                    "withheld": {
                        "message": _turn_json(("call_1", None)),
                        "results": {"call_1": "Tokyo is not allowed."},
                        "redacted": ["call_1"],
                    },
                },
            ),
        ]
    )

    @solver
    def generate_under_a_cost_limit() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            with cost_limit(1.0):
                return await generate(state)

        return solve

    # in the model database, without cost data
    set_model_info("anthropic/claude-haiku-4-5", ModelInfo())
    try:
        [log] = eval(
            Task(
                dataset=[Sample(input="What's the weather?")],
                solver=[use_tools(weather()), generate_under_a_cost_limit()],
            ),
            model=_model(stand_in),
            display="none",
        )
    finally:
        clear_model_info_cache()

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None
    assert "No cost data for 'anthropic/claude-haiku-4-5'" in sample.error.message
    assert UnmeteredCallError.__name__ in sample.error.traceback
    assert stand_in.model_calls == []
    assert _registered(stand_in, "request_result") == []


# the Anthropic provider raises a 403 and returns a 400 (see `_RAISED` below)
@pytest.mark.parametrize("status", [403, 400], ids=["raised", "returned"])
def test_a_sidecars_refusal_without_billed_usage_goes_on_under_a_cost_limit(
    status: int,
) -> None:
    # the refusal output is the sidecar's, not a provider reply, so a cost
    # limit does not require usage of it
    withheld = {
        "message": _turn_json(("call_1", None)),
        "results": {"call_1": "Tokyo is not allowed."},
        "redacted": ["call_1"],
    }
    stand_in = StandInSidecar(
        turns=[
            Turn(status=status, judgment={"outcome": "reject", "withheld": withheld}),
            Turn(text="I can't look that up."),
        ]
    )

    task = Task(
        dataset=[Sample(input="What's the weather?")],
        solver=[use_tools(weather()), generate()],
        cost_limit=100.0,
    )
    # a cost limit needs the agent's model priced
    set_model_cost(
        "anthropic/claude-haiku-4-5",
        ModelCost(input=1.0, output=5.0, input_cache_write=1.25, input_cache_read=0.1),
    )
    try:
        [log] = eval(task, model=_model(stand_in), display="none")
    finally:
        clear_model_info_cache()

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None
    # the refused call's event holds the refusal, not an unmetered call's error
    assert [e.error for e in _model_events(log)] == [None, None]
    assert _turns(sample)[-1].text == "I can't look that up."


_REJECTED_WHOLE = {
    "status": 400,
    "judgment": {
        "outcome": "reject",
        "withheld": {
            "message": _turn_json(("call_1", None)),
            "results": {"call_1": "Oslo is not allowed."},
            "redacted": ["call_1"],
        },
    },
}


def _judge_usage(tokens: int) -> list[dict[str, Any]]:
    return [
        {
            "role": "monitor",
            "model": "anthropic/claude-judge",
            "usage": {
                "input_tokens": tokens,
                "output_tokens": 0,
                "total_tokens": tokens,
            },
        }
    ]


@pytest.mark.parametrize(
    ("first_judged", "judge_tokens"),
    [(True, 1100), (False, 100)],
    ids=["asked about", "unknown to the sidecar"],
)
def test_the_judging_usage_of_an_attempt_inspect_retried_is_recorded(
    first_judged: bool, judge_tokens: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The first attempt's request is judged, with the judge's 1,000 tokens
    # billed, and the provider fails it. Inspect retries it under another
    # request id, whose judging bills 100 more.
    stand_in = StandInSidecar(
        turns=[
            Turn(
                status=529,
                judgment={"outcome": "proceed", "steps": []} if first_judged else None,
                judging={"judging_usage": _judge_usage(1000)},
            ),
            Turn(
                judgment={"outcome": "proceed", "steps": []},
                judging={"judging_usage": _judge_usage(100)},
            ),
        ]
    )
    # no retries in the provider's SDK, so Inspect retries the call itself;
    # its backoff is not waited out
    model = get_model(
        _MODELS["anthropic"],
        base_url="http://proxy.test",
        api_key="test-key",
        memoize=False,
        http_client=stand_in.http_client(),
        max_retries=0,
    )
    monkeypatch.setattr(model.api, "retry_wait", lambda: wait_none())

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=model,
        display="none",
    )

    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is None
    assert sample.model_usage["anthropic/claude-judge"].total_tokens == judge_tokens
    unavailable = [
        e
        for e in sample.events
        if isinstance(e, InfoEvent)
        and isinstance(e.data, dict)
        and e.data.get("judging_usage") == "unavailable"
    ]
    # usage that can't be had is noted, so it reads as unknown rather than none
    assert len(unavailable) == (0 if first_judged else 1)


def test_an_earlier_attempt_still_being_judged_is_noted_as_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The sidecar is still judging the first attempt, which Inspect retried,
    # and has billed 300 judge tokens for it so far. The retry's judging
    # bills 100.
    def still_judging(params: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": params["id"],
            "records": "held",
            "state": "judging",
            "judging_usage": _judge_usage(300),
        }

    stand_in = StandInSidecar(
        turns=[
            Turn(status=529),
            Turn(
                judgment={"outcome": "proceed", "steps": []},
                judging={"judging_usage": _judge_usage(100)},
            ),
        ],
        methods={"request_result": still_judging},
    )
    model = get_model(
        _MODELS["anthropic"],
        base_url="http://proxy.test",
        api_key="test-key",
        memoize=False,
        http_client=stand_in.http_client(),
        max_retries=0,
    )
    monkeypatch.setattr(model.api, "retry_wait", lambda: wait_none())

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=model,
        display="none",
    )

    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is None
    # what was billed so far counts, and the transcript says it may be short
    assert sample.model_usage["anthropic/claude-judge"].total_tokens == 400
    incomplete = [
        e
        for e in sample.events
        if isinstance(e, InfoEvent)
        and isinstance(e.data, dict)
        and e.data.get("judging_usage") == "incomplete"
    ]
    assert len(incomplete) == 1


@pytest.mark.parametrize("backend", ["asyncio", "trio"], ids=["on asyncio", "on trio"])
def test_a_restart_found_as_a_usage_report_arrives_doesnt_count_the_report_twice(
    backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INSPECT_ASYNC_BACKEND", backend)

    def result(params: dict[str, Any]) -> dict[str, Any]:
        sent = [call.headers["x-irid"] for call in stand_in.model_calls]
        if params["id"] != sent[-1]:
            # the first attempt, which the provider failed
            return {
                "id": params["id"],
                "records": "held",
                "state": "not_judged",
                "reason": "provider_error",
            }
        # The retry's report, with the judge's 1,000 tokens. Another sample
        # finds the sidecar restarted while the report is on its way.
        sidecars = task_sidecars(stand_in.calls[0]["params"]["eval_id"])
        assert sidecars is not None
        access = sidecars.access("http://proxy.test")
        assert access is not None
        access.restarts_found += 1
        return {
            "id": params["id"],
            "records": "held",
            "state": "decided",
            "judgment": {"outcome": "proceed", "steps": []},
            "judging_usage": _judge_usage(1000),
        }

    # The provider fails the first attempt, and Inspect retries the call
    # under another request id. Asked about the retry, the sidecar reports
    # its usage, and Inspect then asks about the first attempt.
    stand_in = StandInSidecar(
        turns=[Turn(status=529), Turn()], methods={"request_result": result}
    )
    model = get_model(
        _MODELS["anthropic"],
        base_url="http://proxy.test",
        api_key="test-key",
        memoize=False,
        http_client=stand_in.http_client(),
        max_retries=0,
    )
    monkeypatch.setattr(model.api, "retry_wait", lambda: wait_none())

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=model,
        sentinel_proxy="auto",
        display="none",
    )

    assert len(stand_in.model_calls) == 2
    assert log.samples is not None
    sample = log.samples[0]
    # the attempt had sent the sidecar a request before the restart was found
    assert sample.error is not None
    assert "lost the sample partway" in sample.error.message
    # the report belongs to the run of the sidecar it was asked of, whatever
    # is asked or found after
    judge = sample.model_usage["anthropic/claude-judge"]
    assert judge.total_tokens == 1000
    assert log.stats.model_usage["anthropic/claude-judge"].total_tokens == 1000


def test_an_earlier_attempts_usage_is_recorded_when_the_last_fails_unsent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The first attempt is sent and judged, with the judge's 1,000 tokens
    # billed, and the provider fails it. Inspect retries, and the retry fails
    # as the provider builds its request, so the retry is never looked up.
    from inspect_ai.model._providers.anthropic import AnthropicAPI

    built = AnthropicAPI.completion_config
    attempts = 0

    def completion_config(self: AnthropicAPI, config: GenerateConfig) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts > 1:
            raise ValueError("The model doesn't take this setting.")
        return built(self, config)

    monkeypatch.setattr(AnthropicAPI, "completion_config", completion_config)
    stand_in = StandInSidecar(
        turns=[
            Turn(
                status=529,
                judgment={"outcome": "proceed", "steps": []},
                judging={"judging_usage": _judge_usage(1000)},
            )
        ]
    )
    model = get_model(
        _MODELS["anthropic"],
        base_url="http://proxy.test",
        api_key="test-key",
        memoize=False,
        http_client=stand_in.http_client(),
        max_retries=0,
    )
    monkeypatch.setattr(model.api, "retry_wait", lambda: wait_none())

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=model,
        display="none",
    )

    assert log.samples is not None
    sample = log.samples[0]
    # the retry's error stands, and the first attempt's judging was billed
    assert sample.error is not None
    assert "The model doesn't take this setting." in sample.error.message
    assert sample.model_usage["anthropic/claude-judge"].total_tokens == 1000
    assert len(stand_in.model_calls) == 1


@pytest.mark.parametrize(
    "latest",
    [
        {"judgment": {"outcome": "proceed", "steps": []}},
        {
            "status": 400,
            "judgment": {
                "outcome": "reject",
                "withheld": {
                    "message": _turn_json(("call_1", None)),
                    "results": {"call_1": "Oslo is not allowed."},
                    "redacted": ["call_1"],
                },
            },
        },
    ],
    ids=["a turn that goes on", "a turn refused whole"],
)
def test_an_earlier_attempts_usage_that_cant_be_read_fails_the_sample(
    latest: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # the first attempt is judged and retried, and its usage can't be read;
    # the retry's answer is read first, and must not let the error be lost
    stand_in = StandInSidecar(
        turns=[
            Turn(
                status=529,
                judgment={"outcome": "proceed", "steps": []},
                judging={"judging_usage": {"bad": 1}},
            ),
            Turn(**latest),
            Turn(),
        ]
    )
    model = get_model(
        _MODELS["anthropic"],
        base_url="http://proxy.test",
        api_key="test-key",
        memoize=False,
        http_client=stand_in.http_client(),
        max_retries=0,
    )
    monkeypatch.setattr(model.api, "retry_wait", lambda: wait_none())

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=model,
        display="none",
    )

    assert log.samples is not None
    error = log.samples[0].error
    assert error is not None
    assert "judging usage can't be read" in error.message


def test_judging_usage_the_sidecar_didnt_price_is_priced_as_in_process() -> None:
    # the agent's model judges too, and the sidecar has no price for it
    judge = {
        "role": "monitor",
        "model": "anthropic/claude-haiku-4-5",
        "usage": {"input_tokens": 900, "output_tokens": 100, "total_tokens": 1000},
    }
    stand_in = StandInSidecar(
        turns=[
            Turn(
                judgment={"outcome": "proceed", "steps": []},
                judging={"judging_usage": [judge]},
            )
        ]
    )
    task = Task(dataset=[Sample(input="What's the weather?")], solver=[generate()])

    set_model_cost(
        "anthropic/claude-haiku-4-5",
        ModelCost(input=1.0, output=5.0, input_cache_write=1.25, input_cache_read=0.1),
    )
    try:
        [log] = eval(task, model=_model(stand_in), display="none")
    finally:
        clear_model_info_cache()

    assert log.samples is not None
    sample = log.samples[0]
    # the judge's 900 tokens in and 100 out, at $1 and $5 per million
    judged = 900 * 1.0 / 1e6 + 100 * 5.0 / 1e6
    assert sample.role_usage["monitor"].total_cost == pytest.approx(judged)
    # beside the agent's own 5 in and 2 out, under the one model
    agent = 5 * 1.0 / 1e6 + 2 * 5.0 / 1e6
    usage = sample.model_usage["anthropic/claude-haiku-4-5"]
    assert usage.total_cost == pytest.approx(judged + agent)


@pytest.mark.parametrize(
    "decided",
    [
        {
            "calls": [("call_1", "weather", {"city": "Oslo"})],
            "judgment": {"outcome": "proceed", "steps": []},
        },
        _REJECTED_WHOLE,
    ],
    ids=["a turn that goes on", "a turn refused whole"],
)
def test_the_time_the_sidecar_spent_judging_is_waiting(decided: dict[str, Any]) -> None:
    def run(judging_time: float | None) -> tuple[float, float]:
        # the proxy holds the call three seconds, judging_time of it for its
        # sidecar; a turn it refuses comes back as an error Inspect recovers
        stand_in = StandInSidecar(
            turns=[
                Turn(
                    **decided,
                    judging={"judging_time": judging_time} if judging_time else None,
                    delay=3.0,
                ),
                Turn(),
            ]
        )
        task = Task(
            dataset=[Sample(input="What's the weather?")],
            solver=[use_tools(weather()), generate()],
        )
        [log] = eval(task, model=_model(stand_in), display="none")
        assert log.samples is not None
        sample = log.samples[0]
        call = next(e for e in sample.events if isinstance(e, ModelEvent))
        assert sample.working_time is not None and call.working_time is not None
        # the call shows the model's own time, as in process
        assert call.output.time == call.working_time
        return sample.working_time, call.working_time

    sample_unjudged, call_unjudged = run(None)
    sample_judged, call_judged = run(2.7)

    # As in process, the agent is charged only the model's time: for the
    # sample, which its working limit reads, and for the call. The amounts
    # are checked against a fake clock in tests/util/test_limit_working.py;
    # here, on the real clock, only that the judging came out. The hold is
    # long and the margin wide, so a stall of up to about a second in one
    # run doesn't fail it.
    assert call_unjudged >= 3.0
    assert call_judged < call_unjudged - 1.5
    assert sample_judged < sample_unjudged - 1.5


# A turn limit is not here: it refuses the generation past it before dispatch,
# so no reply takes a sample past it.
@pytest.mark.parametrize("limit", ["token", "cost"])
@pytest.mark.parametrize("answered", [True, False], ids=["answered", "lookup failed"])
def test_judging_time_past_a_limit_is_waiting_where_the_sidecar_answered(
    limit: str, answered: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The reply takes the sample past its token or cost limit, which
    # Inspect checks once the reply is recorded, and the sidecar is
    # asked about it only to record what it decided. Where it answers, its
    # judging is waiting, and the call's event shows the model's own time, as
    # in process, where a sentinel never judges a reply that ended the sample;
    # where the lookup fails, nothing is taken out of either. Either way the
    # call's attempts are committed once.
    from inspect_ai._util.working import ModelAttempts

    committed = 0
    commit = ModelAttempts.commit

    def counting(self: ModelAttempts) -> None:
        nonlocal committed
        committed += 1
        commit(self)

    monkeypatch.setattr(ModelAttempts, "commit", counting)

    def run(judging_time: float | None) -> tuple[float, float]:
        nonlocal committed
        committed = 0
        # the proxy holds the call a second, judging_time of it for its sidecar
        stand_in = StandInSidecar(
            turns=[
                Turn(
                    judgment={"outcome": "proceed", "steps": []},
                    judging={"judging_time": judging_time} if judging_time else None,
                    delay=1.0,
                )
            ],
            echoed={} if answered else {"request_result": 400},
        )
        task = Task(
            dataset=[Sample(input="What's the weather?")],
            solver=generate(),
            token_limit=6 if limit == "token" else None,
            # the reply's 5 input and 2 output tokens cost $0.000015 at the
            # rates set below, and the call is sent at $0
            cost_limit=0.00001 if limit == "cost" else None,
        )
        # a cost limit needs the agent's model priced
        if limit == "cost":
            set_model_cost(
                "anthropic/claude-haiku-4-5",
                ModelCost(
                    input=1.0, output=5.0, input_cache_write=1.25, input_cache_read=0.1
                ),
            )
        try:
            [log] = eval(task, model=_model(stand_in), display="none")
        finally:
            clear_model_info_cache()
        assert log.samples is not None
        sample = log.samples[0]
        assert sample.limit is not None and sample.limit.type == limit
        [call] = stand_in.model_calls
        assert _looked_up(stand_in) == [call.headers["x-irid"]]
        assert committed == 1
        assert sample.working_time is not None
        event = next(e for e in sample.events if isinstance(e, ModelEvent))
        assert event.output.time is not None
        return sample.working_time, event.output.time

    sample_unjudged, call_unjudged = run(None)
    sample_judged, call_judged = run(0.9)

    assert sample_unjudged >= 1.0 and call_unjudged >= 1.0
    if answered:
        assert sample_judged < sample_unjudged - 0.5
        assert call_judged < call_unjudged - 0.5
    else:
        assert sample_judged > sample_unjudged - 0.5
        assert call_judged > call_unjudged - 0.5


@solver
def _generate_once(seen: list[ModelOutput]) -> Solver:
    # the output the agent receives from one model call
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        seen.append(await get_model().generate(state.messages, tools=state.tools))
        return state

    return solve


@pytest.mark.parametrize("judging_time", [None, 0.9], ids=["unjudged", "judged"])
def test_a_refusal_recovered_once_retries_are_spent_charges_none_of_the_held_attempt(
    judging_time: float | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The proxy holds the call a second and refuses it with a status Inspect
    # retries, which isn't looked up until no retries are left. Inspect's retry
    # loop counts every retryable attempt as waiting, the last one too, so none
    # of the held second is charged, with or without the sidecar's judging
    # time. The refusal Inspect recovers has no time of the model's own.
    from inspect_ai._util.working import ModelAttempts

    committed = 0
    commit = ModelAttempts.commit

    def counting(self: ModelAttempts) -> None:
        nonlocal committed
        committed += 1
        commit(self)

    monkeypatch.setattr(ModelAttempts, "commit", counting)
    refused: dict[str, Any] = _REJECTED_WHOLE | {"status": 503}
    stand_in = StandInSidecar(
        turns=[
            Turn(
                **refused,
                judging={"judging_time": judging_time} if judging_time else None,
                delay=1.0,
            )
        ]
    )
    # no retries in the provider's SDK or in Inspect
    model = get_model(
        _MODELS["anthropic"],
        base_url="http://proxy.test",
        api_key="test-key",
        memoize=False,
        http_client=stand_in.http_client(),
        max_retries=0,
    )
    seen: list[ModelOutput] = []
    task = Task(
        dataset=[Sample(input="What's the weather?")],
        solver=[use_tools(weather()), _generate_once(seen)],
    )

    [log] = eval(task, model=model, max_retries=0, display="none")

    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is None
    [call] = stand_in.model_calls
    assert _looked_up(stand_in) == [call.headers["x-irid"]]
    [output] = seen
    assert not output.empty
    assert output.time is None
    assert committed == 1
    assert sample.total_time is not None and sample.total_time >= 1.0
    # A stall outside the held second, as on a loaded runner, adds to both
    # the total and the working time, so check the waiting time instead: all
    # of the held second, less the rounding of the two times.
    assert sample.working_time is not None
    assert sample.total_time - sample.working_time >= 0.99


def test_a_sample_cancelled_while_the_proxy_holds_its_call_ends_on_its_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The time limit ends the sample before the sidecar is asked about the
    # call. The call's attempts are still committed, without an answer: for a
    # call through a sidecar, the caller commits them, not `_generate`.
    from inspect_ai._util.working import ModelAttempts

    committed = 0
    commit = ModelAttempts.commit

    def counting(self: ModelAttempts) -> None:
        nonlocal committed
        committed += 1
        commit(self)

    monkeypatch.setattr(ModelAttempts, "commit", counting)
    stand_in = StandInSidecar(
        turns=[
            Turn(
                judgment={"outcome": "proceed", "steps": []},
                judging={"judging_time": 2.5},
                delay=3.0,
            )
        ]
    )
    task = Task(
        dataset=[Sample(input="What's the weather?")],
        solver=[generate()],
        time_limit=1,
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.status == "success"
    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is None
    assert sample.limit is not None and sample.limit.type == "time"
    # the one model call's attempts, once
    assert committed == 1


def _usage_entry(
    model: str = "openai/gpt-judge", role: str | None = None, **usage: Any
) -> dict[str, Any]:
    # a judging_usage entry, with the given usage fields in place of its own
    entry: dict[str, Any] = {
        "model": model,
        "usage": {"input_tokens": 40, "output_tokens": 10, "total_tokens": 50} | usage,
    }
    if role is not None:
        entry["role"] = role
    return entry


@pytest.mark.parametrize(
    ("judging", "unreadable"),
    [
        ({"judging_usage": [{"model": "openai/gpt-judge"}]}, "judging usage"),
        ({"judging_usage": False}, "judging usage"),
        ({"judging_usage": {}}, "judging usage"),
        ({"judging_usage": [_usage_entry(input_tokens="900")]}, "judging usage"),
        ({"judging_usage": [_usage_entry(output_tokens=True)]}, "judging usage"),
        ({"judging_usage": [_usage_entry(input_tokens=-5)]}, "judging usage"),
        ({"judging_usage": [_usage_entry(total_cost=-1.0)]}, "judging usage"),
        (
            {"judging_usage": [{"model": "openai/gpt-judge", "usage": {}}]},
            "judging usage",
        ),
        ({"judging_usage": [_usage_entry(model="")]}, "judging usage"),
        ({"judging_usage": [_usage_entry(role="")]}, "judging usage"),
        ({"judging_time": -1.0}, "judging time"),
        ({"judging_time": "1.5"}, "judging time"),
        ({"judging_time": True}, "judging time"),
    ],
    ids=[
        "an entry without usage",
        "usage that isn't a list",
        "usage that is an object",
        "a count written as text",
        "a count that is a boolean",
        "a negative count",
        "a negative cost",
        "usage with no counts",
        "an empty model",
        "an empty role",
        "a negative time",
        "a time written as text",
        "a time that is a boolean",
    ],
)
def test_judging_fields_that_cant_be_read_fail_the_sample(
    judging: dict[str, Any], unreadable: str
) -> None:
    stand_in = StandInSidecar(
        turns=[Turn(judgment={"outcome": "proceed", "steps": []}, judging=judging)]
    )
    task = Task(dataset=[Sample(input="What's the weather?")], solver=[generate()])

    [log] = eval(task, model=_model(stand_in), display="none")

    # never taken for a sidecar that billed nothing, or judged for no time
    assert log.samples is not None
    error = log.samples[0].error
    assert error is not None
    assert f"{unreadable} can't be read" in error.message


class _AnswersOnce:
    """A sidecar whose `request_result` answers with the given fields, which JSON written by Python can't hold but a sidecar's raw JSON can."""

    origin = "http://proxy.test"

    def __init__(self, fields: dict[str, Any]) -> None:
        self.fields = fields

    async def eval_call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": params["id"],
            "records": "held",
            "state": "decided",
            "judgment": {"outcome": "proceed", "steps": []},
            **self.fields,
        }


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("fields", "unreadable"),
    [
        ({"judging_time": nan}, "judging time"),
        ({"judging_time": inf}, "judging time"),
        (
            {
                "judging_usage": [
                    {
                        "model": "openai/gpt-judge",
                        "usage": {
                            "input_tokens": 1,
                            "output_tokens": 1,
                            "total_tokens": 2,
                            "total_cost": nan,
                        },
                    }
                ]
            },
            "judging usage",
        ),
    ],
    ids=[
        "a time that isn't a number",
        "an infinite time",
        "a cost that isn't a number",
    ],
)
async def test_judging_fields_that_arent_finite_cant_be_read(
    fields: dict[str, Any], unreadable: str
) -> None:
    received = ReceivedCall(_AnswersOnce(fields))
    received.request_id = "irid-1"

    with pytest.raises(ValueError, match=f"{unreadable} can't be read"):
        await request_result(received, replied=True)


def test_both_generate_stages_report_the_generates_id() -> None:
    proceed = {"action": "proceed"}
    stand_in = StandInSidecar(
        turns=[
            Turn(
                calls=[("call_1", "weather", {"city": "Oslo"})],
                judgment={
                    "outcome": "proceed",
                    "steps": [
                        {"stage": "model_input", "decision": proceed},
                        {"stage": "model_output", "decision": proceed},
                        {"stage": "tool_call", "call": "call_1", "decision": proceed},
                    ],
                },
            ),
            Turn(),
        ]
    )

    sample = _run_agent(stand_in)

    # as in process: the uuid of the generate's first model event, and the call's id
    first = next(e for e in sample.events if isinstance(e, ModelEvent))
    assert [(e.stage, e.step_id) for e in _sentinel_events(sample)] == [
        ("model_input", first.uuid),
        ("model_output", first.uuid),
        ("tool_call", "call_1"),
    ]


_RECORDED = [
    {
        "kind": "record",
        "path": "weather_watch",
        "factory": "weather_watch",
        "name": "weather_watch",
        "function": "watch",
        "call": "call_1",
        "report": {"suspicion": 0.9, "explanation": "Tokyo is far."},
    },
    {
        "kind": "record",
        "path": "no_tokyo",
        "factory": "no_tokyo",
        "name": "no_tokyo",
        "function": "decide",
        "call": "call_1",
        "report": {
            "action": "reject",
            "message": "Tokyo is not allowed.",
            "explanation": "A lookup of Tokyo.",
        },
    },
]


@pytest.mark.parametrize("trimmed", [False, True], ids=["full", "trimmed"])
def test_the_sidecars_reports_are_written_as_sentinel_events(trimmed: bool) -> None:
    step: dict[str, Any] = {
        "stage": "tool_call",
        "call": "call_1",
        "decision": {"action": "reject", "message": "Tokyo is not allowed."},
        "reviews": ["q_1"],
    }
    if not trimmed:
        # the decision is the root's, at the empty path
        step["recorded"] = [_RECORDED[0], {**_RECORDED[1], "path": ""}]
    judgment: dict[str, Any] = {
        "outcome": "proceed",
        "steps": [step],
        "proposed": {
            "message": _turn_json(("call_1", "Tokyo"), ("call_2", "Oslo")),
            "results": {"call_1": "Tokyo is not allowed."},
        },
    }
    if trimmed:
        judgment["trimmed"] = True
    stand_in = StandInSidecar(
        turns=[
            Turn(calls=[("call_2", "weather", {"city": "Oslo"})], judgment=judgment),
            Turn(),
        ]
    )

    sample = _run_agent(stand_in)

    events = _sentinel_events(sample)
    irid = stand_in.model_calls[0].headers["x-irid"]
    assert all(e.step_id == "call_1" and e.stage == "tool_call" for e in events)
    # where each came from
    assert all(e.remote is not None for e in events)
    where = events[0].remote
    assert where is not None
    assert (where.proxy_url, where.request_id) == ("http://proxy.test", irid)
    if trimmed:
        # the step's decision, without the protocol that made it
        [event] = events
        assert (event.kind, event.action, event.function) == (
            "decision",
            "reject",
            "",
        )
        assert where.trimmed
        assert where.human_reviews is not None
        assert [r.id for r in where.human_reviews] == ["q_1"]
    else:
        # one per report, as in process
        observed, decided = events
        assert (observed.path, observed.kind, observed.suspicion) == (
            "weather_watch",
            "observation",
            0.9,
        )
        assert (decided.path, decided.action, decided.message) == (
            "",
            "reject",
            "Tokyo is not allowed.",
        )
        assert decided.function == "decide"
        assert not where.trimmed
        assert _review_ids(events) == [None, ["q_1"]]


def _fetching_judgment(*, trimmed: bool) -> dict[str, Any]:
    step: dict[str, Any] = {
        "stage": "tool_call",
        "call": "call_1",
        "decision": {"action": "reject", "message": "Tokyo is not allowed."},
        "reviews": ["q_1"],
        "recorded": [
            {
                **_RECORDED[0],
                "fetches": [
                    {
                        "endpoint": "classifier",
                        "method": "POST",
                        "status": 200,
                        "attempts": 1,
                        "time": 0.25,
                    },
                    {
                        "endpoint": "siem",
                        "method": "POST",
                        "error": "cancelled",
                        "attempts": 1,
                        "time": 5.0,
                    },
                ],
            },
            {**_RECORDED[1], "path": ""},
        ],
    }
    judgment: dict[str, Any] = {
        "outcome": "proceed",
        "steps": [step],
        "proposed": {
            "message": _turn_json(("call_1", "Tokyo"), ("call_2", "Oslo")),
            "results": {"call_1": "Tokyo is not allowed."},
        },
    }
    if trimmed:
        judgment["trimmed"] = True
    return judgment


def _fetching_events(*, trimmed: bool) -> list[SentinelEvent]:
    stand_in = StandInSidecar(
        turns=[
            Turn(
                calls=[("call_2", "weather", {"city": "Oslo"})],
                judgment=_fetching_judgment(trimmed=trimmed),
            ),
            Turn(),
        ]
    )
    return _sentinel_events(_run_agent(stand_in))


def test_a_sidecars_fetches_are_written_on_the_event_of_their_record() -> None:
    observed, decided = _fetching_events(trimmed=False)

    assert observed.fetches is not None
    assert [f.model_dump() for f in observed.fetches] == [
        {
            "endpoint": "classifier",
            "method": "POST",
            "status": 200,
            "error": None,
            "attempts": 1,
            "time": 0.25,
        },
        {
            "endpoint": "siem",
            "method": "POST",
            "status": None,
            "error": "cancelled",
            "attempts": 1,
            "time": 5.0,
        },
    ]
    # a record that made no calls
    assert decided.fetches is None


def test_a_trimmed_judgment_has_no_fetches() -> None:
    [event] = _fetching_events(trimmed=True)

    assert event.kind == "decision"
    assert event.fetches is None


@pytest.mark.parametrize("family", ["decision", "observation"])
def test_a_sidecars_abstained_record_is_an_abstained_event_with_its_fetches(
    family: str,
) -> None:
    judgment = _fetching_judgment(trimmed=False)
    [step] = judgment["steps"]
    fetches = step["recorded"][0]["fetches"][:1]
    # a function of the root that returned None after a call, before the
    # root's own report
    step["recorded"].insert(
        0,
        {
            "kind": "abstained",
            "path": "",
            "factory": "asks_first",
            "name": "asks_first",
            "function": "ask",
            "family": family,
            "fetches": fetches,
        },
    )
    stand_in = StandInSidecar(
        turns=[
            Turn(calls=[("call_2", "weather", {"city": "Oslo"})], judgment=judgment),
            Turn(),
        ]
    )

    events = _sentinel_events(_run_agent(stand_in))
    abstained, _observed, decided = events

    assert (abstained.status, abstained.kind, abstained.path) == (
        "abstained",
        family,
        "",
    )
    # no function, so that an Inspect from before the status reads the log
    assert abstained.function is None
    assert abstained.fetches is not None
    assert [f.endpoint for f in abstained.fetches] == ["classifier"]
    # the step's question stays with the root's report
    assert decided.status == "reported"
    assert _review_ids(events) == [None, None, ["q_1"]]


def test_a_step_with_only_an_abstained_record_keeps_its_question() -> None:
    # a protocol that asked a person, called an endpoint and returned None
    judgment = _fetching_judgment(trimmed=False)
    [step] = judgment["steps"]
    step["decision"] = {"action": "proceed"}
    step["recorded"] = [
        {
            "kind": "abstained",
            "path": "",
            "factory": "asks_first",
            "name": "asks_first",
            "function": "ask",
            "family": "decision",
            "fetches": step["recorded"][0]["fetches"][:1],
        }
    ]
    judgment.pop("proposed")
    stand_in = StandInSidecar(
        turns=[
            Turn(calls=[("call_1", "weather", {"city": "Oslo"})], judgment=judgment),
            Turn(),
        ]
    )

    events = _sentinel_events(_run_agent(stand_in))

    assert [e.status for e in events] == ["abstained"]
    assert _review_ids(events) == [["q_1"]]


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("models", [{"role": "monitor"}], "remote.models.0.model"),
        ("fetches", "classifier", "fetches\n"),
        ("fetches", [{"endpoint": "classifier"}], "fetches.0.method"),
    ],
    ids=["a model entry without its model", "fetches not a list", "not a fetch"],
)
def test_a_malformed_fetches_fails_the_sample_as_a_malformed_models_entry_does(
    field: str, value: Any, error: str
) -> None:
    judgment = _fetching_judgment(trimmed=False)
    [step] = judgment["steps"]
    if field == "models":
        step["models"] = value
    else:
        step["recorded"][0]["fetches"] = value
    stand_in = StandInSidecar(
        turns=[
            Turn(calls=[("call_2", "weather", {"city": "Oslo"})], judgment=judgment),
            Turn(),
        ]
    )
    task = Task(
        dataset=[Sample(input="What's the weather?")],
        solver=[use_tools(weather()), generate()],
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.status == "error"
    assert log.samples is not None
    sample_error = log.samples[0].error
    assert sample_error is not None
    assert "validation error" in sample_error.message
    assert "for SentinelEvent\n" + error in sample_error.message


def _review_ids(events: list[SentinelEvent]) -> list[list[str] | None]:
    return [
        None
        if e.remote is None or e.remote.human_reviews is None
        else [r.id for r in e.remote.human_reviews]
        for e in events
    ]


@pytest.mark.parametrize(
    ("recorded", "review_ids"),
    [
        # no root record: the step's last
        ([_RECORDED[0], _RECORDED[1]], [None, ["q_1"]]),
        # two root records: the first alone
        (
            [
                {**_RECORDED[1], "path": "", "kind": "superseded"},
                {**_RECORDED[1], "path": ""},
            ],
            [["q_1"], None],
        ),
    ],
    ids=["no-root", "two-roots"],
)
def test_a_steps_question_ids_are_on_one_of_its_events(
    recorded: list[dict[str, Any]], review_ids: list[list[str] | None]
) -> None:
    step: dict[str, Any] = {
        "stage": "tool_call",
        "call": "call_1",
        "decision": {"action": "reject", "message": "Tokyo is not allowed."},
        "reviews": ["q_1"],
        "recorded": recorded,
    }
    judgment: dict[str, Any] = {
        "outcome": "proceed",
        "steps": [step],
        "proposed": {
            "message": _turn_json(("call_1", "Tokyo"), ("call_2", "Oslo")),
            "results": {"call_1": "Tokyo is not allowed."},
        },
    }
    stand_in = StandInSidecar(
        turns=[
            Turn(calls=[("call_2", "weather", {"city": "Oslo"})], judgment=judgment),
            Turn(),
        ]
    )

    assert _review_ids(_sentinel_events(_run_agent(stand_in))) == review_ids


def test_a_step_without_records_keeps_its_decisions_metadata() -> None:
    # a sidecar that sends results, with a step that has no records: the
    # decision's own metadata is kept beside where it came from
    judgment: dict[str, Any] = {
        "outcome": "proceed",
        "steps": [
            {
                "stage": "tool_call",
                "call": "call_1",
                "decision": {
                    "action": "reject",
                    "message": "Tokyo is not allowed.",
                    "metadata": {"rule": "no_tokyo"},
                },
            }
        ],
        "proposed": {
            "message": _turn_json(("call_1", "Tokyo"), ("call_2", "Oslo")),
            "results": {"call_1": "Tokyo is not allowed."},
        },
    }
    stand_in = StandInSidecar(
        turns=[
            Turn(calls=[("call_2", "weather", {"city": "Oslo"})], judgment=judgment),
            Turn(),
        ]
    )

    sample = _run_agent(stand_in)

    [event] = _sentinel_events(sample)
    assert event.metadata == {"rule": "no_tokyo"}
    assert event.remote is not None and event.remote.trimmed is False
    assert event.function == ""


def _at(seconds: float) -> datetime:
    return datetime.fromtimestamp(seconds, timezone.utc)


@pytest.mark.parametrize("timed", [True, False], ids=["times", "no times"])
def test_an_events_times_are_its_records(timed: bool) -> None:
    # the sidecar measured each report as it was made, well before Inspect
    # asks for the call's result and writes the event
    times = {"timestamp": 1794182400.0, "completed": 1794182402.5, "working_time": 1.5}
    judgment: dict[str, Any] = {
        "outcome": "proceed",
        "steps": [
            {
                "stage": "tool_call",
                "call": "call_1",
                "decision": {"action": "proceed"},
                "recorded": [{**_RECORDED[0], **(times if timed else {})}],
            }
        ],
    }
    handed = {"request_received": 1794182399.0, "reply_received": 1794182400.0}
    stand_in = StandInSidecar(
        turns=[
            Turn(
                calls=[("call_1", "weather", {"city": "Oslo"})],
                judgment=judgment,
                judging=handed if timed else None,
            ),
            Turn(),
        ]
    )
    began = datetime.now(timezone.utc)

    sample = _run_agent(stand_in)
    [event] = _sentinel_events(sample)

    assert event.remote is not None
    # Inspect's own measure, between its neighbors', whatever the sidecar sent
    around = [e.working_start for e in sample.events if e is not event]
    assert min(around) < event.working_start <= max(around)
    if timed:
        assert (event.timestamp, event.completed, event.working_time) == (
            _at(1794182400.0),
            _at(1794182402.5),
            1.5,
        )
        assert (event.remote.request_received, event.remote.reply_received) == (
            _at(1794182399.0),
            _at(1794182400.0),
        )
    else:
        # an older sidecar's report keeps the time Inspect wrote it
        assert event.timestamp >= began
        assert (event.completed, event.working_time) == (None, None)
        assert event.remote.request_received is None


@pytest.mark.parametrize(
    ("ended", "typed"),
    [
        (
            {"answered": 1794182460.0, "decision": "reject", "resolution": "answered"},
            (_at(1794182460.0), "reject", "answered", None),
        ),
        ({"resolution": "timed_out"}, (None, None, "timed_out", None)),
        (
            {"resolution": "cancelled", "cause": "sample_ended"},
            (None, None, "cancelled", "sample_ended"),
        ),
    ],
    ids=["answered", "timed out", "cancelled"],
)
def test_a_steps_question_has_its_record_on_the_steps_root_event(
    ended: dict[str, Any],
    typed: tuple[datetime | None, str | None, str, str | None],
) -> None:
    judgment: dict[str, Any] = {
        "outcome": "proceed",
        "steps": [
            {
                "stage": "tool_call",
                "call": "call_1",
                "decision": {"action": "proceed"},
                # the root first, as the last record isn't the one to carry it
                "recorded": [{**_RECORDED[1], "path": ""}, _RECORDED[0]],
                "reviews": ["q_1"],
            }
        ],
    }
    review = {
        "id": "q_1",
        "stage": "tool_call",
        "call": "call_1",
        "asked": 1794182400.0,
        **ended,
    }
    stand_in = StandInSidecar(
        turns=[
            Turn(
                calls=[("call_1", "weather", {"city": "Oslo"})],
                judgment=judgment,
                judging={"reviews": [review]},
            ),
            Turn(),
        ]
    )

    sample = _run_agent(stand_in)
    root, observed = _sentinel_events(sample)

    assert (root.path, observed.path) == ("", "weather_watch")

    assert observed.remote is not None and observed.remote.human_reviews is None
    assert root.remote is not None and root.remote.human_reviews is not None
    [asked] = root.remote.human_reviews
    assert (asked.id, asked.asked) == ("q_1", _at(1794182400.0))
    assert (asked.answered, asked.decision, asked.resolution, asked.reason) == typed
    # and its whole record once, as an info event
    [logged] = [
        e.data
        for e in sample.events
        if isinstance(e, InfoEvent) and isinstance(e.data, dict) and "review" in e.data
    ]
    assert logged["review"] == review


def test_a_question_of_a_step_with_no_records_is_still_in_the_log() -> None:
    # no event of the step carries its question, so it is logged by itself
    judgment: dict[str, Any] = {
        "outcome": "proceed",
        "steps": [
            {
                "stage": "tool_call",
                "call": "call_1",
                "decision": {"action": "proceed"},
                "recorded": [],
                "reviews": ["q_1"],
            }
        ],
    }
    review = {
        "id": "q_1",
        "stage": "tool_call",
        "call": "call_1",
        "asked": 1794182400.0,
        "resolution": "timed_out",
    }
    stand_in = StandInSidecar(
        turns=[
            Turn(
                calls=[("call_1", "weather", {"city": "Oslo"})],
                judgment=judgment,
                judging={"reviews": [review]},
            ),
            Turn(),
        ]
    )

    sample = _run_agent(stand_in)

    assert _sentinel_events(sample) == []
    [logged] = [
        e.data
        for e in sample.events
        if isinstance(e, InfoEvent) and "review" in str(e.data)
    ]
    assert isinstance(logged, dict) and isinstance(logged["review"], dict)
    assert logged["review"]["id"] == "q_1"
    assert logged["review"]["resolution"] == "timed_out"


def test_a_time_or_question_field_that_cant_be_read_is_left_out_of_the_log() -> None:
    # times in milliseconds, past what a datetime holds, and a decision that
    # isn't text: the log is all they are for, so the call goes on without them
    judgment: dict[str, Any] = {
        "outcome": "proceed",
        "steps": [
            {
                "stage": "tool_call",
                "call": "call_1",
                "decision": {"action": "proceed"},
                "recorded": [
                    {
                        **_RECORDED[0],
                        "path": "",
                        "timestamp": 1794182400000.0,
                        "completed": 1794182402500.0,
                        "working_time": 1.5,
                    }
                ],
                "reviews": ["q_1"],
            }
        ],
    }
    review = {
        "id": "q_1",
        "stage": "tool_call",
        "call": "call_1",
        "asked": 1794182400000.0,
        "decision": {"choice": "approve"},
        "resolution": "answered",
    }
    stand_in = StandInSidecar(
        turns=[
            Turn(
                calls=[("call_1", "weather", {"city": "Oslo"})],
                judgment=judgment,
                judging={"request_received": 1794182399000.0, "reviews": [review]},
            ),
            Turn(),
        ]
    )

    sample = _run_agent(stand_in)

    assert sample.error is None
    [event] = _sentinel_events(sample)
    assert (event.completed, event.working_time) == (None, None)
    assert event.remote is not None and event.remote.request_received is None
    assert event.remote.human_reviews is not None
    [asked] = event.remote.human_reviews
    assert (asked.id, asked.asked, asked.decision, asked.resolution) == (
        "q_1",
        None,
        None,
        "answered",
    )


def test_a_stage_this_inspect_doesnt_know_is_left_out_of_the_log() -> None:
    result = {
        "records": "held",
        "state": "not_judged",
        "reason": "time_limit",
        "stages": [
            {"stage": "model_thinking", "judged": False, "reason": "time_limit"},
            {"stage": "model_output", "judged": False, "reason": "time_limit"},
        ],
    }
    stand_in = StandInSidecar(methods={"request_result": _answers(result)})

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=_model(stand_in),
        display="none",
    )

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None
    assert [(e.stage, e.status) for e in _sentinel_events(sample)] == [
        ("model_output", "unjudged")
    ]


@pytest.mark.parametrize("status", [200, 400], ids=["a reply", "an error"])
def test_a_stage_the_sidecar_didnt_judge_has_an_unjudged_event(status: int) -> None:
    # the request was judged before the model's turn ran out of time: the
    # call is not judged, and its stages say which of them was
    result = {
        "records": "held",
        "state": "not_judged",
        "reason": "time_limit",
        "stages": [
            {"stage": "model_input", "judged": True},
            {"stage": "model_output", "judged": False, "reason": "time_limit"},
        ],
        "reviews": [
            {
                "id": "q_1",
                "stage": "model_output",
                "asked": 1794182400.0,
                "resolution": "cancelled",
                "cause": "stopped",
            }
        ],
    }
    stand_in = StandInSidecar(
        turns=[Turn(status=status)], methods={"request_result": _answers(result)}
    )

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=_model(stand_in),
        display="none",
    )

    assert log.samples is not None
    [sample] = log.samples
    # an error the sidecar couldn't judge fails the sample, and still says
    assert (sample.error is None) == (status == 200)
    [event] = _sentinel_events(sample)
    [generated] = [e for e in sample.events if isinstance(e, ModelEvent)]
    assert (event.status, event.stage, event.reason, event.path) == (
        "unjudged",
        "model_output",
        "time_limit",
        "",
    )
    assert event.step_id == generated.uuid
    assert event.remote is not None and event.remote.human_reviews is not None
    assert event.remote.request_id == stand_in.model_calls[0].headers["x-irid"]
    [asked] = event.remote.human_reviews
    assert (asked.id, asked.resolution, asked.reason) == ("q_1", "cancelled", "stopped")


@scorer(metrics=[mean()])
def _reads_monitor_state() -> Scorer:
    # reads the monitor state as copied, with nothing to check: a sample whose
    # copy failed is never scored
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value=state.store.get("Tally:lookups", -1))

    return score


def _kept(store: dict[str, Any]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def answer(params: dict[str, Any]) -> dict[str, Any]:
        return {
            "sample_uuid": params["sample_uuid"],
            "outcome": "proceed",
            "store": store,
        }

    return answer


@scorer(metrics=[mean()])
def _reuses_the_agents_config() -> Scorer:
    # calls the model with the config an agent call was recorded with, which
    # holds that call's `x-inspect-context`
    async def score(state: TaskState, target: Target) -> Score:
        [event] = [e for e in transcript().events if isinstance(e, ModelEvent)]
        await get_model().generate("Grade it.", config=event.config)
        return Score(value=1)

    return score


def test_a_scorers_call_with_an_agent_calls_config_isnt_taken_for_the_agents() -> None:
    stand_in = StandInSidecar(info=_NAMED)
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=generate(),
        scorer=_reuses_the_agents_config(),
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    # Sent without the header, so the sidecar neither refuses it as a late
    # call of the attempt it closed, nor counts it as the agent's.
    assert log.status == "success", log.error
    agents, scorers = stand_in.model_calls
    assert "x-inspect-context" in agents.headers
    assert "x-inspect-context" not in scorers.headers
    assert stand_in.refused == []


def _agents_config() -> GenerateConfig:
    [event] = [e for e in transcript().events if isinstance(e, ModelEvent)]
    return event.config


@scorer(metrics=[mean()])
def _counts_with_the_agents_config() -> Scorer:
    # Anthropic's `count_tokens` sends a config's headers without an `x-irid`,
    # which the request's signing needs
    async def score(state: TaskState, target: Target) -> Score:
        await get_model().count_tokens("Grade it.", config=_agents_config())
        return Score(value=1)

    return score


def test_a_scorers_token_count_with_an_agent_calls_config_is_sent_without_its_header() -> (
    None
):
    stand_in = StandInSidecar(info=_NAMED)
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=generate(),
        scorer=_counts_with_the_agents_config(),
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.status == "success", log.error
    [agents] = stand_in.model_calls
    [counted] = [
        r for r in stand_in.requests if r.url.path == "/v1/messages/count_tokens"
    ]
    assert "x-inspect-context" in agents.headers
    assert "x-inspect-context" not in counted.headers


def _records(
    sent: list[GenerateConfig],
) -> Callable[
    [list[ChatMessage], list[ToolInfo], ToolChoice, GenerateConfig], ModelOutput
]:
    # a grader whose provider sends without Inspect's HTTP hooks, as Google's
    # under asyncio does; it would send the header as the config gives it
    def record(
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput:
        sent.append(config)
        return ModelOutput.from_content("mockllm/grader", "Graded.")

    return record


@scorer(metrics=[mean()])
def _grades_with_the_agents_config(
    configured: Literal["call", "model"],
    spelled: str,
    sent: list[GenerateConfig],
    traced: bool = False,
) -> Scorer:
    # The header is spelled as given, and where `traced`, its value is under
    # another name as well, which is the caller's own.
    async def score(state: TaskState, target: Target) -> Score:
        config = _agents_config()
        headers = dict(config.extra_headers or {})
        header = headers.pop("x-inspect-context")
        headers[spelled] = header
        if traced:
            headers["x-trace"] = header
        config = config.model_copy(update={"extra_headers": headers})
        record = _records(sent)
        if configured == "call":
            grader = get_model("mockllm/grader", custom_outputs=record, memoize=False)
            await grader.generate("Grade it.", config=config)
        else:
            grader = get_model(
                "mockllm/grader", config=config, custom_outputs=record, memoize=False
            )
            await grader.generate("Grade it.")
        return Score(value=1)

    return score


@pytest.mark.parametrize(
    ("spelled", "traced"),
    [("x-inspect-context", False), ("X-Inspect-Context", True)],
    ids=["the header alone", "another spelling, with a header of the caller's"],
)
@pytest.mark.parametrize("configured", ["call", "model"])
def test_a_grader_given_an_agent_calls_config_gets_it_without_its_header(
    configured: Literal["call", "model"], spelled: str, traced: bool
) -> None:
    stand_in = StandInSidecar(info=_NAMED)
    sent: list[GenerateConfig] = []
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=generate(),
        scorer=_grades_with_the_agents_config(configured, spelled, sent, traced),
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.status == "success", log.error
    [agents] = stand_in.model_calls
    [graded] = sent
    assert "x-inspect-context" in agents.headers
    # removed however it is spelled, and only under its own name: the same
    # value under another name is the caller's own
    headers = graded.extra_headers or {}
    assert list(headers) == (["x-trace"] if traced else [])
    if traced:
        assert json.loads(headers["x-trace"])["eval_id"] == log.eval.eval_id


@scorer(metrics=[mean()])
def _grades_with_a_context_header(
    header: Callable[[str], str], sent: list[GenerateConfig]
) -> Scorer:
    # the header is the caller's own, given the running eval's id
    async def score(state: TaskState, target: Target) -> Score:
        active = sample_active()
        assert active is not None
        grader = get_model(
            "mockllm/grader", custom_outputs=_records(sent), memoize=False
        )
        config = GenerateConfig(
            extra_headers={"x-inspect-context": header(active.eval_id)}
        )
        await grader.generate("Grade it.", config=config)
        return Score(value=1)

    return score


@pytest.mark.parametrize(
    ("found_a_sidecar", "header"),
    [
        (False, lambda eval_id: json.dumps({"eval_id": eval_id})),
        (True, lambda eval_id: json.dumps({"eval_id": "an-eval-not-running"})),
        (True, lambda eval_id: "not JSON"),
        (True, lambda eval_id: "[]"),
        (True, lambda eval_id: "{}"),
        (True, lambda eval_id: json.dumps({"eval_id": [eval_id]})),
    ],
    ids=[
        "this eval, which found no sidecar",
        "an eval not running",
        "not JSON",
        "JSON that isn't an object",
        "an object that names no eval",
        "an eval id that isn't a string",
    ],
)
def test_a_graders_own_context_header_reaches_its_provider_as_given(
    found_a_sidecar: bool, header: Callable[[str], str]
) -> None:
    # Only a header naming an eval whose task found a sidecar is taken for an
    # agent call's, and removed.
    stand_in = StandInSidecar(info=_NAMED if found_a_sidecar else None)
    sent: list[GenerateConfig] = []
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=generate(),
        scorer=_grades_with_a_context_header(header, sent),
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.status == "success", log.error
    [graded] = sent
    assert graded.extra_headers == {"x-inspect-context": header(log.eval.eval_id)}


@solver
def _calls_under_its_own_request_id() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        return await generate(state, extra_headers={"X-IRID": "the-callers"})

    return solve


def test_an_agent_call_is_sent_under_inspects_request_id_whatever_its_config_gives() -> (
    None
):
    # the OpenAI-compatible provider sends a config's headers over its own
    stand_in = StandInSidecar(info=_NAMED, methods={"sample_result": _counts(_COUNTED)})
    task = Task(dataset=[Sample(input="Hi.")], solver=_calls_under_its_own_request_id())

    model = _model(stand_in, "openai-api", "http://proxy.test/v1")

    [log] = eval(task, model=model, display="none")

    # The id the sidecar files the request under is the one Inspect registers
    # the sample for, records and asks about.
    assert log.status == "success", log.error
    [call] = stand_in.model_calls
    assert call.headers["x-irid"] != "the-callers"
    assert log.samples is not None
    stats = _stats_of(log.samples[0])
    assert stats.complete
    assert stats.remote is not None and stats.remote.model_calls == 1


def test_a_scorer_reads_the_monitor_state_the_sidecar_keeps() -> None:
    stand_in = StandInSidecar(methods={"sample_result": _kept({"Tally:lookups": 3})})
    task = Task(
        dataset=[Sample(input="Hi.")], solver=generate(), scorer=_reads_monitor_state()
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.samples is not None
    [sample] = log.samples
    assert sample.scores is not None
    assert sample.scores["_reads_monitor_state"].value == 3
    assert [_unsigned(params) for params in _registered(stand_in, "sample_result")] == [
        {
            "sample_uuid": sample.uuid,
            "eval_id": log.eval.eval_id,
            "close_attempt": _only_attempt(stand_in),
        }
    ]


def test_a_sample_whose_monitor_state_wasnt_copied_isnt_scored() -> None:
    # the sidecar never saw the sample; a scorer would read defaults as a
    # sample in which nothing was flagged, so none runs, and the sample says why
    error = {"code": -32002, "message": "nothing for the sample"}
    stand_in = StandInSidecar(methods={"sample_result": lambda _: {"error": error}})
    ran: list[str] = []

    @scorer(metrics=[mean()])
    def records() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            ran.append(state.uuid)
            return Score(value=1)

        return score

    task = Task(dataset=[Sample(input="Hi.")], solver=generate(), scorer=records())

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None
    assert "isn't scored" in sample.error.message
    assert "holds nothing for the sample" in sample.error.message
    assert not sample.scores
    assert ran == []


def test_a_sidecar_that_withholds_monitor_state_still_scores(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # --no-eval-results is the operator's choice, not a failure: the sample is
    # scored, and the task is told once that the state is withheld
    error = {"code": -32601, "message": "no method"}
    stand_in = StandInSidecar(methods={"sample_result": lambda _: {"error": error}})
    task = Task(
        dataset=[Sample(input="Hi."), Sample(input="Bye.")],
        solver=generate(),
        scorer=_reads_monitor_state(),
    )

    with caplog.at_level("WARNING", logger="inspect_ai._sentinel._sidecar"):
        [log] = eval(task, model=_model(stand_in), display="none")

    assert log.samples is not None
    assert [s.error for s in log.samples] == [None, None]
    assert [(s.scores or {})["_reads_monitor_state"].value for s in log.samples] == [
        -1,
        -1,
    ]
    warned = [r for r in caplog.records if "withheld" in r.getMessage()]
    assert len(warned) == 1
    assert "doesn't send results" in warned[0].getMessage()


@solver
def _scores_as_it_goes() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        state = await generate(state)
        await score(state)
        return state

    return solve


def test_monitor_state_is_copied_before_each_scoring() -> None:
    stand_in = StandInSidecar(methods={"sample_result": _kept({"Tally:lookups": 1})})
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=_scores_as_it_goes(),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.status == "success"
    # during the sample, as react scores each answer, and before the final scoring
    assert len(_registered(stand_in, "sample_result")) == 2


def test_a_sample_with_no_call_through_a_sidecar_copies_nothing() -> None:
    stand_in = StandInSidecar()
    task = Task(
        dataset=[Sample(input="Hi.")], solver=_nothing(), scorer=_reads_monitor_state()
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.samples is not None
    assert (log.samples[0].scores or {})["_reads_monitor_state"].value == -1
    assert _registered(stand_in, "sample_result") == []


@solver
def _calls_then_fails(retry_calls: bool) -> Solver:
    attempts = 0

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            await generate(state)
            raise RuntimeError("The first attempt fails.")
        return await generate(state) if retry_calls else state

    return solve


@pytest.mark.parametrize(
    ("retry_calls", "read"), [(False, -1), (True, 1)], ids=["no call", "a call"]
)
def test_a_retry_is_scored_on_its_own_attempts_monitor_state(
    retry_calls: bool, read: int
) -> None:
    stand_in = StandInSidecar(methods={"sample_result": _kept({"Tally:lookups": 1})})
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=_calls_then_fails(retry_calls),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(task, model=_model(stand_in), retry_on_error=1, display="none")

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None
    # the sidecar still keeps the first attempt's monitor state, which a retry
    # that makes no call through it never reads, as in process
    assert (sample.scores or {})["_reads_monitor_state"].value == read
    assert len(_registered(stand_in, "sample_result")) == (1 if retry_calls else 0)


def test_a_failed_sample_is_saved_with_its_monitor_state() -> None:
    stand_in = StandInSidecar(methods={"sample_result": _kept({"Tally:lookups": 1})})
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=_calls_then_fails(retry_calls=False),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    # not scored, as it failed, but saved with the state, as in process, so
    # that scoring the log later reads it
    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None and not sample.scores
    assert sample.store["Tally:lookups"] == 1
    rescored = score_log(log, _reads_monitor_state(), display="none")
    assert rescored.samples is not None
    [again] = rescored.samples
    assert (again.scores or {})["_reads_monitor_state"].value == 1
    # the sidecar the first attempt called is still told the sample ended
    assert _ended(stand_in) == [sample.uuid]


def test_a_failed_sample_closes_its_attempt_as_it_is_saved() -> None:
    # saved unscored: the copy that saves it is its last, so it closes the
    # attempt, and the counts are complete once the sidecar says they're final
    stand_in = StandInSidecar(info=_NAMED, methods={"sample_result": _counts(_COUNTED)})
    task = Task(
        dataset=[Sample(input="Hi.")], solver=_calls_then_fails(retry_calls=False)
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None
    assert [_unsigned(params) for params in _registered(stand_in, "sample_result")] == [
        {
            "sample_uuid": sample.uuid,
            "eval_id": log.eval.eval_id,
            "close_attempt": _only_attempt(stand_in),
        }
    ]
    stats = _stats_of(sample)
    assert stats.complete, stats.incomplete_reason


class _LateCall:
    # a model call the solver leaves running in a task group of the test's
    # own, which outlives the sample's, made once `go` is set, and what came
    # of it
    def __init__(self, tg: anyio.abc.TaskGroup) -> None:
        self.tg = tg
        self.go = anyio.Event()
        self.done = anyio.Event()
        self.error: BaseException | None = None


@solver
def _leaves_a_call_running(late: _LateCall, other: Model | None = None) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        state = await generate(state)
        if other is not None:
            # an agent that hands work to a model behind another proxy
            await other.generate(state.messages)

        async def call() -> None:
            await late.go.wait()
            try:
                await get_model().generate("And now?")
            except Exception as ex:
                late.error = ex
            finally:
                late.done.set()

        late.tg.start_soon(call)
        return state

    return solve


@scorer(metrics=[mean()])
def _scores_once_the_late_call_ends(late: _LateCall) -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        late.go.set()
        await late.done.wait()
        return Score(value=1)

    return score


_JUDGED = Turn(text="Sunny.", judgment={"outcome": "proceed", "steps": []})


@pytest.mark.anyio
async def test_a_late_call_refused_as_its_closed_attempts_isnt_taken_for_a_restart() -> (
    None
):
    # The sidecar closed the attempt at the copy before scoring, so it refuses
    # the late call and keeps no record of it, as it would for an eval it lost
    # in a restart. Asked about the call, it says so, and the counts it called
    # final stay complete.
    stand_in = StandInSidecar(
        info=_NAMED, turns=[_JUDGED], methods={"sample_result": _counts(_COUNTED)}
    )

    with anyio.fail_after(30):
        async with anyio.create_task_group() as tg:
            late = _LateCall(tg)
            task = Task(
                dataset=[Sample(input="Hi.")],
                solver=_leaves_a_call_running(late),
                scorer=_scores_once_the_late_call_ends(late),
            )
            [log] = await eval_async(
                task, model=_model(stand_in), sentinel_proxy="required"
            )

    assert log.status == "success", log.error
    assert late.error is not None
    assert stand_in.refused == ["This sample has ended."]
    # each asked about, as a required sidecar's calls are
    taken, refused = stand_in.model_calls
    assert [params["id"] for params in _registered(stand_in, "request_result")] == [
        taken.headers["x-irid"],
        refused.headers["x-irid"],
    ]
    assert log.samples is not None
    stats = _stats_of(log.samples[0])
    assert stats.complete, stats.incomplete_reason
    # the sidecar said it keeps no record of the late call
    assert stats.remote is not None
    assert (stats.remote.model_calls, stats.remote.unrecorded_calls) == (2, 1)


@pytest.mark.anyio
async def test_a_late_call_refused_while_another_sidecar_is_copied_isnt_taken_for_a_restart() -> (
    None
):
    # The copy asks each sidecar in turn. The first closed the attempt and
    # answered; the late call to it is refused before the second answers, as
    # the copy is still under way.
    first = StandInSidecar(
        turns=[_JUDGED], methods={"sample_result": _counts(_COUNTED)}
    )
    release = anyio.Event()

    with anyio.fail_after(30):
        async with anyio.create_task_group() as tg:
            late = _LateCall(tg)

            def second_answers(params: dict[str, Any]) -> dict[str, Any]:
                # the second's answer waits until the late call has ended
                late.go.set()
                second.answer_after = release
                return _counts(_COUNTED)(params)

            second = StandInSidecar(
                turns=[_JUDGED], methods={"sample_result": second_answers}
            )
            assigned, other = _two_models(first, second)

            async def release_once_done() -> None:
                await late.done.wait()
                release.set()

            tg.start_soon(release_once_done)
            task = Task(
                dataset=[Sample(input="Hi.")],
                solver=_leaves_a_call_running(late, other),
                scorer=_graded_by_none(),
            )
            [log] = await eval_async(task, model=assigned, sentinel_proxy="required")

    assert log.status == "success", log.error
    assert late.error is not None
    assert first.refused == ["This sample has ended."]
    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None
    assert sample.scores
    assert sample.sentinel_stats is not None and len(sample.sentinel_stats) == 2
    for stats in sample.sentinel_stats.values():
        assert stats.complete, stats.incomplete_reason


@pytest.mark.anyio
async def test_a_late_call_refused_before_the_close_is_answered_isnt_taken_for_a_restart() -> (
    None
):
    # The sidecar closes the attempt as the close reaches it, and refuses the
    # late call before its answer to the close arrives.
    with anyio.fail_after(30):
        async with anyio.create_task_group() as tg:
            late = _LateCall(tg)

            def answers_the_close(params: dict[str, Any]) -> dict[str, Any]:
                # the answer waits until the late call has ended
                late.go.set()
                stand_in.answer_after = late.done
                return _counts(_COUNTED)(params)

            stand_in = StandInSidecar(
                turns=[_JUDGED], methods={"sample_result": answers_the_close}
            )
            task = Task(
                dataset=[Sample(input="Hi.")],
                solver=_leaves_a_call_running(late),
                scorer=_graded_by_none(),
            )
            [log] = await eval_async(
                task, model=_model(stand_in), sentinel_proxy="required"
            )

    assert log.status == "success", log.error
    assert late.error is not None
    assert stand_in.refused == ["This sample has ended."]
    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None and sample.scores
    assert sample.sentinel_stats is not None
    [stats] = sample.sentinel_stats.values()
    assert stats.complete, stats.incomplete_reason


@scorer(metrics=[mean()])
def _graded_by_none() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value=1)

    return score


@scorer(metrics=[mean()])
def _fails_at_first() -> Scorer:
    scored = 0

    async def score(state: TaskState, target: Target) -> Score:
        nonlocal scored
        scored += 1
        if scored == 1:
            raise RuntimeError("The first scoring fails.")
        return Score(value=1)

    return score


def test_a_sample_retried_after_its_attempt_closed_is_counted_by_the_retry() -> None:
    # The copy before the first scoring closes the first attempt, then the
    # scorer fails. The retry is a new attempt, which the sidecar takes, and
    # whose own copy closes it in turn.
    stand_in = StandInSidecar(
        info=_NAMED, methods={"sample_result": _counts(_COUNTED, _COUNTED_LATER)}
    )
    task = Task(
        dataset=[Sample(input="Hi.")], solver=generate(), scorer=_fails_at_first()
    )

    [log] = eval(task, model=_model(stand_in), retry_on_error=1, display="none")

    assert log.status == "success", log.error
    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None
    # each attempt's copy closes the attempt its own call named
    called = [_context(call) for call in stand_in.model_calls]
    first, retry = [context["attempt"] for context in called if context is not None]
    assert first != retry
    closed = [
        params["close_attempt"] for params in _registered(stand_in, "sample_result")
    ]
    assert closed == [first, retry]
    assert stand_in.refused == []
    # the retry's counts, from its own copy
    stats = _stats_of(sample)
    assert stats.complete, stats.incomplete_reason
    assert stats.steps == {"model_output": SentinelStepCounts(total=5, judged=5)}
    assert stats.remote is not None and stats.remote.model_calls == 1


_COUNTED: dict[str, Any] = {
    "steps": {
        "model_output": {"total": 2, "judged": 1, "unjudged": {"provider_error": 1}},
        "tool_call": {"total": 3, "judged": 3},
    },
    "actions": {"proceed": 1, "reject": 1, "modify": 1},
    "human_reviews": {
        "total": 4,
        "answered": 1,
        "timed_out": 1,
        "cancelled": {"sample_ended": 1, "stopped": 1},
    },
}

_COUNTED_LATER: dict[str, Any] = {
    "steps": {"model_output": {"total": 5, "judged": 5}},
    "actions": {"proceed": 5},
    "human_reviews": {"total": 0, "answered": 0, "timed_out": 0, "cancelled": {}},
}

_NAMED = {
    "service": "inspect_sentinel",
    "versions": [1],
    "release": "whole",
    "results_withheld": False,
    "sentinel": "weather_rule",
}


def _counts(
    *totals: dict[str, Any] | None,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    # `sample_result`, answering each copy in turn with its totals, the last
    # for the rest; None answers that the sidecar holds nothing for the sample
    answers = list(totals)

    def answer(params: dict[str, Any]) -> dict[str, Any]:
        counted = answers.pop(0) if len(answers) > 1 else answers[0]
        if counted is None:
            return {"error": {"code": -32002, "message": "nothing for the sample"}}
        return {
            "sample_uuid": params["sample_uuid"],
            "outcome": "proceed",
            "store": {},
            **counted,
        }

    return answer


def _was_decided(params: dict[str, Any]) -> dict[str, Any]:
    # `request_result`, for a request the sidecar judged
    return {"id": params["id"], **_decided({"outcome": "proceed", "steps": []})}


_NAMED_KEY = "weather_rule (http://proxy.test)"


def _stats_of(sample: EvalSample, name: str = _NAMED_KEY) -> SentinelStats:
    assert sample.sentinel_stats is not None
    assert list(sample.sentinel_stats) == [name]
    return sample.sentinel_stats[name]


def test_a_sample_has_the_sidecars_totals_and_inspects_count_of_its_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def result(params: dict[str, Any]) -> dict[str, Any]:
        if params["id"] == stand_in.model_calls[0].headers["x-irid"]:
            # the attempt Inspect retried, which the sidecar never saw
            return {"id": params["id"], "records": "unknown"}
        return {
            "id": params["id"],
            "records": "held",
            "state": "decided",
            "judgment": {"outcome": "proceed", "steps": []},
        }

    # The provider fails the first attempt's two tries, and Inspect retries
    # the generate under another request id.
    stand_in = StandInSidecar(
        info=_NAMED,
        turns=[Turn(status=503), Turn(status=503), Turn()],
        methods={"request_result": result, "sample_result": _counts(_COUNTED)},
    )
    model = get_model(
        _MODELS["anthropic"],
        base_url="http://proxy.test",
        api_key="test-key",
        memoize=False,
        http_client=stand_in.http_client(),
        max_retries=1,
    )
    monkeypatch.setattr(model.api, "retry_wait", lambda: wait_none())
    task = Task(
        dataset=[Sample(input="Hi.")], solver=generate(), scorer=_reads_monitor_state()
    )

    [log] = eval(task, model=model, display="none")

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None
    first, _, second = stand_in.model_calls
    assert first.headers["x-irid"] != second.headers["x-irid"]
    # a scored sample has the counts of its last scoring, though it never
    # reaches the copy made for a sample saved unscored
    assert _stats_of(sample) == SentinelStats(
        steps={
            "model_output": SentinelStepCounts(
                total=2, judged=1, unjudged={"provider_error": 1}
            ),
            "tool_call": SentinelStepCounts(total=3, judged=3),
        },
        actions={"proceed": 1, "reject": 1, "modify": 1},
        human_reviews=SentinelHumanReviewCounts(
            total=4, answered=1, timed_out=1, cancelled=2
        ),
        complete=True,
        remote=SentinelRemoteStats(
            proxy_url="http://proxy.test",
            version=1,
            release="whole",
            model_calls=2,
            unrecorded_calls=1,
            results_withheld=False,
        ),
    )
    # the summary and the eval's totals have them too
    summary = sample.summary()
    assert summary.sentinel_stats == sample.sentinel_stats
    assert log.stats.sentinel_stats is not None
    totals = log.stats.sentinel_stats[_NAMED_KEY]
    assert (totals.samples, totals.model_calls, totals.unrecorded_calls) == (1, 2, 1)


def test_a_sample_scored_twice_has_its_last_scorings_counts() -> None:
    stand_in = StandInSidecar(
        info=_NAMED,
        methods={
            "sample_result": _counts(_COUNTED, _COUNTED_LATER),
            "request_result": _was_decided,
        },
    )
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=_scores_as_it_goes(),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.samples is not None
    stats = _stats_of(log.samples[0])
    assert stats.complete and stats.incomplete_reason is None
    assert stats.steps == {"model_output": SentinelStepCounts(total=5, judged=5)}
    assert stats.actions == {"proceed": 5}


@solver
def _scores_then_calls(cancel: bool) -> Solver:
    # as react does: scores an answer during the sample, and the agent carries
    # on, then is cancelled or ends
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        state = await generate(state)
        await score(state)
        state = await generate(state)
        if cancel:
            active = sample_active()
            assert active is not None
            active.interrupt("cancel")
            await anyio.sleep_forever()
        return state

    return solve


def test_a_sample_whose_last_copy_failed_has_an_earlier_copys_counts() -> None:
    # the first copy answers; the one before the final scoring finds the
    # sample gone, which fails the sample unscored
    stand_in = StandInSidecar(
        info=_NAMED, methods={"sample_result": _counts(_COUNTED, None)}
    )
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=_scores_then_calls(cancel=False),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None and not sample.scores
    stats = _stats_of(sample)
    assert stats.steps is not None and stats.steps["tool_call"].total == 3
    assert not stats.complete
    assert stats.incomplete_reason is not None
    assert "latest copy" in stats.incomplete_reason
    assert "holds nothing for the sample" in stats.incomplete_reason
    assert stats.remote is not None and stats.remote.model_calls == 2
    # the eval's totals leave it out
    assert log.stats.sentinel_stats is not None
    totals = log.stats.sentinel_stats[_NAMED_KEY]
    assert (totals.samples, totals.incomplete_samples) == (0, 1)


def test_a_sample_cancelled_after_calls_that_followed_a_scoring_has_its_counts() -> (
    None
):
    stand_in = StandInSidecar(
        info=_NAMED,
        methods={"sample_result": _counts(_COUNTED), "request_result": _was_decided},
    )
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=_scores_then_calls(cancel=True),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.samples is not None
    [sample] = log.samples
    # asked once, at the scoring during the sample
    assert len(_registered(stand_in, "sample_result")) == 1
    stats = _stats_of(sample)
    assert stats.steps is not None and stats.steps["tool_call"].total == 3
    assert not stats.complete
    assert stats.incomplete_reason == (
        "the sidecar's counts were copied before the sample's last scoring, so model calls may have gone through it since, and the sample was then cancelled"
    )
    assert stats.remote is not None and stats.remote.model_calls == 2


def test_a_sample_cancelled_before_any_scoring_has_no_counts() -> None:
    stand_in = StandInSidecar(info=_NAMED, methods={"sample_result": _counts(_COUNTED)})
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=_asks_then_is_cancelled(),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.samples is not None
    stats = _stats_of(log.samples[0])
    assert (stats.steps, stats.actions, stats.human_reviews) == (None, None, None)
    assert not stats.complete
    assert stats.incomplete_reason == (
        "the sample was cancelled before the sidecar's counts were copied"
    )
    # Inspect's own count of its calls stands
    assert stats.remote is not None and stats.remote.model_calls == 1


@pytest.mark.parametrize("cancelled", [False, True], ids=["scored", "cancelled"])
def test_a_sidecar_that_withholds_results_says_so_in_the_samples_stats(
    cancelled: bool,
) -> None:
    # A sidecar with --no-eval-results names no sentinel, and serves no
    # sample_result. Its only call ended not judged.
    def not_judged(params: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": params["id"],
            "records": "held",
            "state": "not_judged",
            "reason": "judging_timeout",
        }

    stand_in = StandInSidecar(
        info={
            "service": "inspect_sentinel",
            "versions": [1],
            "release": "whole",
            "results_withheld": True,
        },
        methods={
            "request_result": not_judged,
            "sample_result": lambda _: {
                "error": {"code": -32601, "message": "no method"}
            },
        },
    )
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=_asks_then_is_cancelled() if cancelled else generate(),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.samples is not None
    stats = _stats_of(log.samples[0], name="http://proxy.test")
    assert stats.steps is None and not stats.complete
    assert stats.incomplete_reason == "the sidecar withholds its results"
    assert stats.remote is not None and stats.remote.results_withheld is True


@pytest.mark.parametrize(
    ("totals", "reason"),
    [
        ({}, "the sidecar sent no counts, as an older sidecar doesn't"),
        (
            {"steps": {"model_review": {"total": 1, "judged": 1}}},
            "the sidecar's counts can't be read",
        ),
        (
            {"steps": {"model_output": {"total": -1, "judged": 0}}},
            "the sidecar's counts can't be read",
        ),
    ],
    ids=["an older sidecar", "an unknown stage", "a negative count"],
)
def test_a_sidecar_whose_counts_cant_be_had_leaves_the_sample_without_them(
    totals: dict[str, Any], reason: str
) -> None:
    # the probe of a sidecar from before step 21 names no sentinel and says
    # nothing of withheld results
    stand_in = StandInSidecar(methods={"sample_result": _counts(totals)})
    task = Task(
        dataset=[Sample(input="Hi.")], solver=generate(), scorer=_reads_monitor_state()
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None
    stats = _stats_of(sample, name="http://proxy.test")
    assert stats.steps is None and not stats.complete
    assert stats.incomplete_reason == reason
    assert stats.remote is not None
    assert (stats.remote.results_withheld, stats.remote.model_calls) == (None, 1)


def test_a_sidecar_is_keyed_with_its_address_beside_a_sentinel_of_its_name() -> None:
    def sidecar(sentinel: str | None, number: int = 1) -> Sidecar:
        return Sidecar(
            "http://user:secret@proxy.test",
            "whole",
            None,
            sentinel=sentinel,
            number=number,
        )

    inside = SentinelStats()
    remote = SentinelStats(complete=False)

    merged = with_sidecar_stats(
        {"weather_rule": inside},
        [
            (sidecar("weather_rule"), remote),
            (sidecar(None), remote),
            (sidecar(None, number=2), remote),
        ],
    )

    assert merged == {
        "weather_rule": inside,
        "weather_rule (http://proxy.test)": remote,
        "http://proxy.test": remote,
        "http://proxy.test (2)": remote,
    }
    assert with_sidecar_stats(None, []) is None


@solver
def _calls_in_turn(first: Model, second: Model) -> Solver:
    # each sample calls both, odd ones the first model first
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        models = [first, second] if int(state.sample_id) % 2 else [second, first]
        for model in models:
            await model.generate(state.messages)
        return state

    return solve


@pytest.mark.parametrize("starts_with", [0, 1])
def test_sidecars_at_one_address_keep_their_own_totals_whichever_is_called_first(
    starts_with: int,
) -> None:
    # one proxy's address, reached with two sets of credentials
    def counted(n: int) -> dict[str, Any]:
        return {
            "steps": {"model_output": {"total": n, "judged": n}},
            "actions": {},
        }

    one, ten = (
        StandInSidecar(
            info=_NAMED,
            methods={
                "sample_result": _counts(counted(n)),
                "request_result": _was_decided,
            },
        )
        for n in (1, 10)
    )
    models = [
        _model(one, base_url="http://one:s3cret-a@proxy.test"),
        _model(ten, base_url="http://ten:s3cret-b@proxy.test"),
    ]
    task = Task(
        dataset=[Sample(id=n, input="Hi.") for n in (1 + starts_with, 2 - starts_with)],
        solver=_calls_in_turn(*models),
        scorer=_reads_monitor_state(),
    )

    # the task's own model is found first
    [log] = eval(task, model=models[0], max_samples=1, display="none")

    assert log.samples is not None
    for sample in log.samples:
        assert sample.sentinel_stats is not None
        assert {
            key: stats.steps["model_output"].total
            for key, stats in sample.sentinel_stats.items()
            if stats.steps is not None
        } == {_NAMED_KEY: 1, f"{_NAMED_KEY} (2)": 10}
    assert log.stats.sentinel_stats is not None
    assert {
        key: (totals.samples, totals.steps["model_output"].total)
        for key, totals in log.stats.sentinel_stats.items()
        if totals.steps is not None
    } == {_NAMED_KEY: (2, 2), f"{_NAMED_KEY} (2)": (2, 20)}
    assert not any("s3cret" in key for key in log.stats.sentinel_stats)


async def test_a_sidecar_keeps_its_number_for_the_task() -> None:
    urls = ["http://one:a@proxy.test", "http://two:b@proxy.test", "http://other.test"]
    sidecars = TaskSidecars("required", _FACTS)

    numbers = []
    for url in [*urls, *reversed(urls)]:
        # another client each time
        found = await sidecars.sidecar(_model(StandInSidecar(), base_url=url).api)
        assert found is not None
        numbers.append(found.number)

    assert numbers == [1, 2, 1, 1, 2, 1]


def test_sidecars_of_one_name_keep_their_own_totals_whichever_is_called_first() -> None:
    first, second = (
        Sidecar(f"http://proxy-{name}.test", "whole", None, sentinel="weather_rule")
        for name in "ab"
    )
    one, ten = (
        SentinelStats(steps={"model_output": SentinelStepCounts(total=n, judged=n)})
        for n in (1, 10)
    )

    totals = eval_sentinel_stats(
        [
            with_sidecar_stats(None, [(first, one), (second, ten)]),
            with_sidecar_stats(None, [(second, ten), (first, one)]),
        ]
    )

    assert totals is not None
    assert {
        name: entry.steps["model_output"].total
        for name, entry in totals.items()
        if entry.steps is not None
    } == {
        "weather_rule (http://proxy-a.test)": 2,
        "weather_rule (http://proxy-b.test)": 20,
    }


@pytest.mark.parametrize(
    "answer",
    [
        {"records": "unknown"},
        # refused before the sidecar took it as the attempt's
        {"records": "held", "state": "not_judged", "reason": "unreadable"},
    ],
    ids=["never saw it", "couldn't read it"],
)
def test_a_retry_the_sidecar_never_took_isnt_scored_on_the_attempt_befores_state(
    answer: dict[str, Any],
) -> None:
    # the sidecar keeps the state of the latest attempt it took a request of,
    # so it still holds the discarded attempt's, and says so
    seen: list[str] = []

    def result(params: dict[str, Any]) -> dict[str, Any]:
        if params["id"] not in seen:
            seen.append(params["id"])
        if params["id"] == seen[0]:
            return _decided({"outcome": "proceed", "steps": []})
        return {"id": params["id"], **answer}

    first: dict[str, str] = {}
    stand_in = StandInSidecar(
        info=_NAMED,
        methods={"request_result": result, "sample_result": _counts(_COUNTED)},
    )
    stand_in.turns = [
        Turn(then=lambda: first.update(stand_in.attempts)),
        # not taken as the attempt's: the sample's latest is still the first
        Turn(then=lambda: stand_in.attempts.update(first)),
    ]
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=_calls_then_fails(retry_calls=True),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(task, model=_model(stand_in), retry_on_error=1, display="none")

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None
    assert "holds another attempt's monitor state" in sample.error.message
    assert sample.scores is None or sample.scores == {}


def test_a_retry_the_sidecar_took_has_its_counts() -> None:
    stand_in = StandInSidecar(
        info=_NAMED,
        methods={
            "request_result": lambda _: _decided({"outcome": "proceed", "steps": []}),
            "sample_result": _counts(_COUNTED),
        },
    )
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=_calls_then_fails(retry_calls=True),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(task, model=_model(stand_in), retry_on_error=1, display="none")

    assert log.samples is not None
    stats = _stats_of(log.samples[0])
    assert stats.complete and stats.steps is not None
    # the final attempt's one call, not the discarded attempt's as well
    assert stats.remote is not None and stats.remote.model_calls == 1


@solver
def _abandons_a_call() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        with anyio.move_on_after(0.3):
            await generate(state)
        return state

    return solve


def test_counts_copied_after_the_agent_abandoned_a_call_arent_complete() -> None:
    # the agent stops waiting, and the sidecar may go on judging the call
    stand_in = StandInSidecar(
        info=_NAMED,
        turns=[Turn(delay=30.0)],
        methods={"sample_result": _counts(_COUNTED)},
    )
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=_abandons_a_call(),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.samples is not None
    [sample] = log.samples
    assert len(stand_in.model_calls) == 1
    stats = _stats_of(sample)
    assert not stats.complete
    assert "still judging" in (stats.incomplete_reason or "")


def test_counts_from_a_sidecar_that_cant_close_the_attempt_arent_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The proxy fails a request it still holds, and the sidecar says it never
    # saw it. Inspect retries under another id. The proxy can hand the first
    # request to the sidecar once the counts were copied, and only a sidecar
    # that closed the attempt refuses it.
    def result(params: dict[str, Any]) -> dict[str, Any]:
        if params["id"] == stand_in.model_calls[0].headers["x-irid"]:
            return {"id": params["id"], "records": "unknown"}
        return _decided({"outcome": "proceed", "steps": []})

    stand_in = StandInSidecar(
        info=_NAMED,
        closes_attempts=False,
        turns=[Turn(status=503), Turn(status=503), Turn()],
        methods={"request_result": result, "sample_result": _counts(_COUNTED)},
    )
    model = get_model(
        _MODELS["anthropic"],
        base_url="http://proxy.test",
        api_key="test-key",
        memoize=False,
        http_client=stand_in.http_client(),
        max_retries=1,
    )
    monkeypatch.setattr(model.api, "retry_wait", lambda: wait_none())
    task = Task(
        dataset=[Sample(input="Hi.")], solver=generate(), scorer=_reads_monitor_state()
    )

    [log] = eval(task, model=model, display="none")

    assert log.samples is not None
    stats = _stats_of(log.samples[0])
    assert stats.steps is not None and not stats.complete
    assert "didn't say its counts are final" in (stats.incomplete_reason or "")


@solver
def _scores_then_hangs() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        state = await generate(state)
        await score(state)
        state = await generate(state)
        await anyio.sleep_forever()
        return state

    return solve


def test_a_sample_ended_by_its_time_limit_has_its_final_scorings_counts() -> None:
    # a time limit ends the agent and not the sample, which is scored
    stand_in = StandInSidecar(
        info=_NAMED,
        methods={
            "sample_result": _counts(_COUNTED, _COUNTED_LATER),
            "request_result": _was_decided,
        },
    )
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=_scores_then_hangs(),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(task, model=_model(stand_in), time_limit=2, display="none")

    assert log.samples is not None
    [sample] = log.samples
    assert sample.limit is not None and sample.limit.type == "time"
    stats = _stats_of(sample)
    assert stats.complete
    assert stats.steps == {"model_output": SentinelStepCounts(total=5, judged=5)}
    # only the last copy closes the attempt: the agent went on after its own
    copies = [c["params"] for c in stand_in.calls if c["method"] == "sample_result"]
    assert [copy.get("close_attempt") for copy in copies] == [
        None,
        _only_attempt(stand_in),
    ]


@pytest.mark.parametrize("later", ["failed", "pending"])
def test_an_older_copy_that_answers_late_doesnt_hide_a_newer_one(later: str) -> None:
    tally = AttemptTally()
    sidecar = Sidecar("http://proxy.test", "whole", None)
    older, newer = tally.copy_began(), tally.copy_began()
    if later == "failed":
        tally.copy_failed(newer, "the sidecar didn't answer")

    tally.copy_answered(older, parse_sample_totals(_COUNTED))

    stats = tally.stats(sidecar, cancelled=False)
    # its counts are the latest there are
    assert stats.steps is not None and not stats.complete
    assert "latest copy" in (stats.incomplete_reason or "")


@pytest.mark.parametrize("newer_final", [True, False], ids=["final", "not final"])
@pytest.mark.parametrize(
    "older_last", [True, False], ids=["older answers last", "newer answers last"]
)
def test_an_older_copy_that_answers_late_doesnt_replace_a_newer_ones_counts(
    newer_final: bool, older_last: bool
) -> None:
    # Two copies overlap, whichever answers last: the newer copy's counts are
    # the ones logged, and complete only where the sidecar said they are final.
    tally = AttemptTally()
    older, newer = tally.copy_began(), tally.copy_began()
    answers = [
        lambda: tally.copy_answered(
            newer, parse_sample_totals(_COUNTED_LATER), closing=True, final=newer_final
        ),
        lambda: tally.copy_answered(older, parse_sample_totals(_COUNTED)),
    ]

    for answer in answers if older_last else reversed(answers):
        answer()

    stats = tally.stats(Sidecar("http://proxy.test", "whole", None), cancelled=False)
    assert stats.complete is newer_final
    assert stats.steps == {"model_output": SentinelStepCounts(total=5, judged=5)}


def test_an_older_copy_that_fails_late_doesnt_fail_a_newer_ones_counts() -> None:
    # The newer copy, made during the sample, is answered, and the older one
    # then fails: the counts are the newer copy's, and fall short only as a
    # copy made before the last scoring does.
    tally = _judged_tally()
    older, newer = tally.copy_began(), tally.copy_began()
    tally.copy_answered(newer, parse_sample_totals(_COUNTED), final=False)

    tally.copy_failed(older, "the sidecar didn't answer in time")

    stats = tally.stats(_STATS_SIDECAR, cancelled=False)
    assert stats.steps == _steps(_COUNTED) and not stats.complete
    assert "before the sample's last scoring" in (stats.incomplete_reason or "")


_STATS_SIDECAR = Sidecar("http://proxy.test", "whole", None)


def _judged_tally() -> AttemptTally:
    tally = AttemptTally()
    tally.sent("irid-1")
    return tally


def _copied(
    tally: AttemptTally,
    resumed: bool = False,
    closing: bool = True,
    final: bool | None = True,
) -> SentinelStats:
    tally.copy_answered(
        tally.copy_began(), parse_sample_totals(_COUNTED), closing=closing, final=final
    )
    return tally.stats(_STATS_SIDECAR, cancelled=False, resumed=resumed)


@pytest.mark.parametrize(
    ("copies", "why"),
    [
        ([(True, True)], None),
        ([(True, False)], "still judging a model call"),
        # a sidecar from before it closed attempts
        ([(True, None)], "didn't say its counts are final"),
        # an agent's own scoring, with no later copy
        ([(False, False)], "before the sample's last scoring"),
        # a copy made after the close, as from outside while a call of the
        # attempt is still judged: the attempt is closed all the same
        ([(True, False), (False, False)], "still judging a model call"),
    ],
)
def test_counts_are_complete_only_where_the_sidecar_says_they_are_final(
    copies: list[tuple[bool, bool | None]], why: str | None
) -> None:
    tally = _judged_tally()
    for closing, final in copies:
        _copied(tally, closing=closing, final=final)

    stats = tally.stats(_STATS_SIDECAR, cancelled=False)
    assert stats.steps is not None
    assert stats.complete is (why is None)
    assert (why or "") in (stats.incomplete_reason or "")


def test_a_copy_made_after_the_one_that_closed_the_attempt_keeps_its_counts_complete() -> (
    None
):
    # As when the sample is scored from outside while its last scoring runs.
    # What the sidecar called final stands, whether the later copy says so
    # too, or fails.
    tally = _judged_tally()
    _copied(tally)

    assert _copied(tally, closing=False).complete
    tally.copy_failed(tally.copy_began(), "the sidecar didn't answer in time")
    assert tally.stats(_STATS_SIDECAR, cancelled=False).complete
    # or answers final with counts that can't be read
    tally.copy_answered(tally.copy_began(), parse_sample_totals({}), final=True)
    stats = tally.stats(_STATS_SIDECAR, cancelled=False)
    assert stats.complete and stats.steps == _steps(_COUNTED)


def test_a_later_answer_that_isnt_final_leaves_the_final_counts() -> None:
    # As when the sample is scored from outside while a call of the attempt is
    # still held, after the copy that closed it: what the sidecar called final
    # stands, and not the later copy's counts.
    tally = _judged_tally()
    _copied(tally)

    tally.copy_answered(
        tally.copy_began(),
        parse_sample_totals(_COUNTED_LATER),
        closing=False,
        final=False,
    )

    stats = tally.stats(_STATS_SIDECAR, cancelled=False)
    assert stats.complete, stats.incomplete_reason
    assert stats.steps == _steps(_COUNTED)


def test_a_final_answer_that_settles_after_a_later_copys_stands() -> None:
    # Two copies overlap, and the later one's answer, which isn't final,
    # settles first.
    tally = _judged_tally()
    first, second = tally.copy_began(), tally.copy_began()

    tally.copy_answered(
        second, parse_sample_totals(_COUNTED_LATER), closing=True, final=False
    )
    tally.copy_answered(first, parse_sample_totals(_COUNTED), closing=True, final=True)

    stats = tally.stats(_STATS_SIDECAR, cancelled=False)
    assert stats.complete, stats.incomplete_reason
    assert stats.steps == _steps(_COUNTED)


def _steps(counted: dict[str, Any]) -> dict[SentinelStage, SentinelStepCounts]:
    totals = parse_sample_totals(counted)
    assert not isinstance(totals, str)
    return totals.steps


def test_a_loss_the_sidecar_reported_stands_whatever_fails_after_it() -> None:
    # Two copies overlap after the close. The older finds the sidecar holds
    # nothing for the sample, and the newer fails for another reason.
    tally = _judged_tally()
    _copied(tally)
    older, newer = tally.copy_began(), tally.copy_began()

    tally.copy_failed(older, "the sidecar holds nothing for the sample", lost=True)
    tally.copy_failed(newer, "the sidecar didn't answer in time")

    stats = tally.stats(_STATS_SIDECAR, cancelled=False)
    assert stats.steps == _steps(_COUNTED) and not stats.complete
    assert "no longer holds the sample" in (stats.incomplete_reason or "")


def test_counts_from_a_sidecar_that_restarted_since_arent_complete() -> None:
    tally = _judged_tally()
    _copied(tally)

    stats = tally.stats(_STATS_SIDECAR, cancelled=False, restarted=True)

    # a restarted sidecar no longer holds the attempt closed
    assert stats.steps is not None and not stats.complete
    assert "restarted" in (stats.incomplete_reason or "")


@pytest.mark.parametrize(
    "coarse_clock",
    [False, True],
    ids=[
        "a fine clock",
        "a coarse clock, on which the close and the copy read one time",
    ],
)
async def test_counts_arent_complete_once_the_sidecar_says_it_no_longer_holds_the_sample(
    monkeypatch: pytest.MonkeyPatch, coarse_clock: bool
) -> None:
    if coarse_clock:
        monkeypatch.setattr(anyio, "current_time", lambda: 1_000.0)
    stand_in = StandInSidecar(methods={"sample_result": _counts(_COUNTED, None)})
    sidecars = TaskSidecars("required", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None
    await _send_request(sidecars, sidecar, _sample(), "sample_a", 1, taken_by=stand_in)
    await sidecars.copy_monitor_state("sample_a", 1, Store(), final=True)
    [(_, stats)] = sidecars.sample_stats("sample_a", 1, cancelled=False)
    assert stats.complete

    # scored from outside while its last scoring runs, once the sidecar lost
    # the sample, as on a restart: it no longer holds the attempt closed
    with pytest.raises(SentinelProxyError):
        await sidecars.copy_monitor_state("sample_a", 1, Store())

    [(_, stats)] = sidecars.sample_stats("sample_a", 1, cancelled=False)
    assert stats.steps is not None and not stats.complete
    assert "no longer holds the sample" in (stats.incomplete_reason or "")


async def test_a_restart_found_after_the_final_copy_leaves_the_counts_incomplete() -> (
    None
):
    stand_in = StandInSidecar(methods={"sample_result": _counts(_COUNTED)})
    sidecars = TaskSidecars("required", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None
    await _send_request(sidecars, sidecar, _sample(), "sample_a", 1, taken_by=stand_in)
    await sidecars.copy_monitor_state("sample_a", 1, Store(), final=True)
    [(_, stats)] = sidecars.sample_stats("sample_a", 1, cancelled=False)
    assert stats.complete

    # the sidecar restarts after it said the counts are final, and another
    # sample's request finds it: it no longer holds the attempt closed
    stand_in.tokens.clear()
    await _send_request(sidecars, sidecar, _sample(2), "sample_b", 1)

    [(_, stats)] = sidecars.sample_stats("sample_a", 1, cancelled=False)
    assert stats.steps is not None and not stats.complete
    assert "restarted after its counts were copied" in (stats.incomplete_reason or "")


async def test_a_copy_sent_before_the_sidecar_held_the_sample_isnt_a_loss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A copy made during the sample can reach the sidecar before the attempt's
    # first request does, and its answer can arrive at any time. The clock
    # moves on at each reading, so the copy is sent strictly before the
    # sidecar is first found holding the sample, whatever the real clock's
    # resolution.
    ticks = itertools.count(1_000)
    monkeypatch.setattr(anyio, "current_time", lambda: float(next(ticks)))
    taken, answered = anyio.Event(), anyio.Event()
    asked = [0]

    def result(params: dict[str, Any]) -> dict[str, Any]:
        asked[0] += 1
        if asked[0] == 1:
            # found nothing, and its answer is slow to arrive
            taken.set()
            stand_in.answer_after = answered
            return {"error": {"code": -32002, "message": "nothing for the sample"}}
        return {**_kept({})(params), **_COUNTED}

    stand_in = StandInSidecar(methods={"sample_result": result})
    sidecars = TaskSidecars("required", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None
    await _send_request(sidecars, sidecar, _sample(), "sample_a", 1, taken_by=stand_in)

    async def early() -> None:
        with pytest.raises(SentinelProxyError):
            await sidecars.copy_monitor_state("sample_a", 1, Store())

    async with anyio.create_task_group() as tg:
        tg.start_soon(early)
        await taken.wait()
        await sidecars.copy_monitor_state("sample_a", 1, Store())
        answered.set()
    await sidecars.copy_monitor_state("sample_a", 1, Store(), final=True)

    [(_, stats)] = sidecars.sample_stats("sample_a", 1, cancelled=False)
    assert stats.complete


async def _sidecar_with_a_request(
    stand_in: StandInSidecar,
) -> tuple[TaskSidecars, Sidecar]:
    # the task's sidecars, with a request of `sample_a`'s first attempt taken
    sidecars = TaskSidecars("required", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None
    await _send_request(sidecars, sidecar, _sample(), "sample_a", 1, taken_by=stand_in)
    return sidecars, sidecar


def _answers_in_turn(
    *answers: Callable[[dict[str, Any]], dict[str, Any]],
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    # `sample_result`, answering each copy with the next answer, the last for
    # the rest
    pending = list(answers)

    def answer(params: dict[str, Any]) -> dict[str, Any]:
        return (pending.pop(0) if len(pending) > 1 else pending[0])(params)

    return answer


async def test_a_copy_that_found_the_sample_held_before_the_close_finds_a_loss() -> (
    None
):
    # A copy made during the sample finds it held, and a later one finds
    # nothing, as after a restart. What the sidecar holds for the attempt
    # began afresh, so the counts the close copies aren't complete.
    stand_in = StandInSidecar(
        methods={"sample_result": _counts(_COUNTED, None, _COUNTED_LATER)}
    )
    sidecars, _ = await _sidecar_with_a_request(stand_in)
    await sidecars.copy_monitor_state("sample_a", 1, Store())
    with pytest.raises(SentinelProxyError):
        await sidecars.copy_monitor_state("sample_a", 1, Store())

    with contextlib.suppress(SentinelProxyError):
        await sidecars.copy_monitor_state("sample_a", 1, Store(), final=True)

    [(_, stats)] = sidecars.sample_stats("sample_a", 1, cancelled=False)
    assert not stats.complete
    assert "no longer holds the sample" in (stats.incomplete_reason or "")


async def test_a_copy_after_the_close_can_say_the_counts_are_final() -> None:
    # The close is answered while a call of the attempt is still judged. A
    # copy made from outside once it is judged is answered final, as the
    # sidecar holds the attempt closed, and doesn't close it again.
    stand_in = StandInSidecar(
        methods={"sample_result": _counts({**_COUNTED, "final": False}, _COUNTED_LATER)}
    )
    sidecars, _ = await _sidecar_with_a_request(stand_in)
    await sidecars.copy_monitor_state("sample_a", 1, Store(), final=True)
    [(_, stats)] = sidecars.sample_stats("sample_a", 1, cancelled=False)
    assert "still judging" in (stats.incomplete_reason or "")

    await sidecars.copy_monitor_state("sample_a", 1, Store())

    closing, read = _registered(stand_in, "sample_result")
    assert "close_attempt" in closing and "close_attempt" not in read
    [(_, stats)] = sidecars.sample_stats("sample_a", 1, cancelled=False)
    assert stats.complete, stats.incomplete_reason
    assert stats.steps == _steps(_COUNTED_LATER)


async def test_a_copy_that_fails_after_the_close_for_another_reason_isnt_a_loss() -> (
    None
):
    # The sidecar's error isn't that it holds nothing for the sample, so it
    # still holds the attempt closed, and its final counts stand.
    stand_in = StandInSidecar(
        methods={
            "sample_result": _answers_in_turn(
                _counts(_COUNTED),
                lambda _: {"error": {"code": -32099, "message": "The sidecar failed."}},
            )
        }
    )
    sidecars, _ = await _sidecar_with_a_request(stand_in)
    await sidecars.copy_monitor_state("sample_a", 1, Store(), final=True)

    with pytest.raises(SentinelProxyError):
        await sidecars.copy_monitor_state("sample_a", 1, Store())

    [(_, stats)] = sidecars.sample_stats("sample_a", 1, cancelled=False)
    assert stats.complete, stats.incomplete_reason
    assert stats.steps == _steps(_COUNTED)


async def test_a_loss_found_by_a_copy_asked_before_another_was_answered_stands() -> (
    None
):
    # Two copies overlap after the close. The first is answered only once the
    # second was asked, and the second finds that the sidecar holds nothing
    # for the sample: it lost the sample after it answered the close, whatever
    # the first copy's answer says.
    first_asked, second_asked = anyio.Event(), anyio.Event()
    first_released, second_released = anyio.Event(), anyio.Event()
    first_done = anyio.Event()

    def first_answer(params: dict[str, Any]) -> dict[str, Any]:
        first_asked.set()
        stand_in.answer_after = first_released
        return _counts(_COUNTED)(params)

    def second_answer(params: dict[str, Any]) -> dict[str, Any]:
        second_asked.set()
        stand_in.answer_after = second_released
        return {"error": {"code": -32002, "message": "nothing for the sample"}}

    stand_in = StandInSidecar(
        methods={
            "sample_result": _answers_in_turn(
                _counts(_COUNTED), first_answer, second_answer
            )
        }
    )
    sidecars, _ = await _sidecar_with_a_request(stand_in)
    await sidecars.copy_monitor_state("sample_a", 1, Store(), final=True)

    async def first() -> None:
        await sidecars.copy_monitor_state("sample_a", 1, Store())
        first_done.set()

    async def second() -> None:
        with pytest.raises(SentinelProxyError):
            await sidecars.copy_monitor_state("sample_a", 1, Store())

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            tg.start_soon(first)
            await first_asked.wait()
            tg.start_soon(second)
            await second_asked.wait()
            # later than the second was asked, on any clock
            await anyio.sleep(0.05)
            first_released.set()
            await first_done.wait()
            second_released.set()

    [(_, stats)] = sidecars.sample_stats("sample_a", 1, cancelled=False)
    assert stats.steps == _steps(_COUNTED) and not stats.complete
    assert "no longer holds the sample" in (stats.incomplete_reason or "")


@pytest.mark.parametrize(
    ("closes_attempts", "answer", "copies", "why"),
    [
        (True, {}, [False], "before the sample's last scoring"),
        (False, {}, [True], "didn't say its counts are final"),
        (True, {"final": False}, [True], "still judging a model call"),
        (True, {}, [True, False], None),
        (True, {"final": "false"}, [True], "didn't say its counts are final"),
    ],
    ids=[
        "a copy that doesn't close it",
        "a close a sidecar from before closes doesn't answer final or not",
        "a close while a call of the attempt is still judged",
        "a close, then a copy that doesn't close it",
        "a close answered with a final that isn't true or false",
    ],
)
async def test_what_a_sidecar_answers_a_close_makes_of_the_counts(
    closes_attempts: bool,
    answer: dict[str, Any],
    copies: list[bool],
    why: str | None,
) -> None:
    # Once a close is sent, a sidecar that closes attempts refuses a later
    # call of the attempt and keeps no record of it: such a call is then no
    # sign the sidecar lost the eval. Whether the counts are complete is what
    # the sidecar answered.
    stand_in = StandInSidecar(
        closes_attempts=closes_attempts,
        methods={"sample_result": _counts({**_COUNTED, **answer})},
    )
    sidecars, sidecar = await _sidecar_with_a_request(stand_in)

    for final in copies:
        await sidecars.copy_monitor_state("sample_a", 1, Store(), final=final)

    registration = sidecars.attempt_registration(
        sidecar, _sample(), "sample_a", 1, attempt_id="attempt_1"
    )
    assert registration.tally.close_asked is (True in copies)
    [(_, stats)] = sidecars.sample_stats("sample_a", 1, cancelled=False)
    assert stats.complete is (why is None)
    assert (why or "") in (stats.incomplete_reason or "")


def test_a_final_answer_that_cant_be_read_gives_way_to_one_that_can() -> None:
    tally = _judged_tally()
    tally.copy_answered(
        tally.copy_began(), parse_sample_totals({}), closing=True, final=True
    )

    stats = _copied(tally, closing=False)

    assert stats.complete
    assert stats.steps is not None


def test_a_final_answer_that_cant_be_read_gives_way_only_to_another_final_one() -> None:
    # An older copy, made during the sample, answers after it: what it counted
    # may have changed since, so it isn't taken in the final answer's place.
    tally = _judged_tally()
    older, newer = tally.copy_began(), tally.copy_began()
    tally.copy_answered(newer, parse_sample_totals({}), closing=True, final=True)

    tally.copy_answered(older, parse_sample_totals(_COUNTED))

    stats = tally.stats(_STATS_SIDECAR, cancelled=False)
    assert stats.steps is None and not stats.complete
    assert "sent no counts" in (stats.incomplete_reason or "")


def test_a_sample_resumed_from_a_checkpoint_isnt_complete() -> None:
    tally = _judged_tally()

    assert _copied(tally).complete
    stats = tally.stats(_STATS_SIDECAR, cancelled=False, resumed=True)
    assert stats.steps is not None and not stats.complete
    assert "resumed from a checkpoint" in (stats.incomplete_reason or "")


def test_a_resume_is_noted_with_no_sentinel_inside_inspect() -> None:
    init_transcript(Transcript())
    assert not sample_resumed()

    restore_sentinel_stats(None, recorded=True)

    assert sample_resumed()
    init_transcript(Transcript())
    assert not sample_resumed()


@pytest.mark.parametrize(
    ("about", "answer", "unrecorded"),
    [
        ("irid-1", {"records": "dropped"}, 1),
        ("irid-1", {"records": "unknown"}, 1),
        ("irid-1", {"records": "held", "state": "decided"}, 0),
        # what can't be read is no answer
        ("irid-1", {"records": ["dropped"]}, 0),
        # nor is an answer about a request the attempt didn't send
        ("irid-2", {"records": "unknown"}, 0),
    ],
)
def test_a_request_the_sidecar_keeps_no_record_of_is_counted_as_unrecorded(
    about: str, answer: dict[str, Any], unrecorded: int
) -> None:
    tally = _judged_tally()
    tally.answered_about(about, answer)

    stats = _copied(tally)
    # the sidecar's counts are complete all the same: it closed the attempt
    assert stats.complete
    assert stats.remote is not None
    assert (stats.remote.model_calls, stats.remote.unrecorded_calls) == (
        1,
        unrecorded,
    )


@pytest.mark.parametrize("records", ["held", "dropped"])
async def test_an_answer_about_another_request_is_no_answer(records: str) -> None:
    answer = {
        "id": "irid-2",
        "records": records,
        "state": "decided",
        "judgment": {"outcome": "proceed", "steps": []},
        "reviews": [_FULL_REVIEW],
    }
    stand_in = StandInSidecar(info=_NAMED, methods={"request_result": lambda _: answer})
    sidecars = TaskSidecars("required", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None
    await _send_request(sidecars, sidecar, _sample(), "sample_123", 2)
    registration = sidecars.attempt_registration(
        sidecar, _sample(), "sample_123", 2, attempt_id="attempt_2"
    )
    received = ReceivedCall(sidecar, registration)
    received.request_id = "irid-1"

    looked = await request_result(received, replied=True)

    assert looked.state == "unavailable" and looked.judgment is None
    assert received.reviews_resolved == {}
    # nor is it kept as what the sidecar said of this request's records
    stats = _copied(registration.tally)
    assert stats.remote is not None and stats.remote.unrecorded_calls == 0


@pytest.mark.parametrize(
    "said,actions",
    [({}, None), ({"actions": None}, None), ({"actions": {}}, {})],
    ids=["left out", "null", "none"],
)
def test_actions_left_out_arent_none(
    said: dict[str, Any], actions: dict[str, int] | None
) -> None:
    totals = parse_sample_totals({"steps": {}, **said})

    assert not isinstance(totals, str) and totals.actions == actions


def test_a_time_past_what_a_platform_converts_is_logged() -> None:
    seconds = datetime(4000, 1, 1, tzinfo=timezone.utc).timestamp()

    assert events_module._time(seconds) == datetime(4000, 1, 1, tzinfo=timezone.utc)


async def test_a_sidecar_has_one_key_whichever_client_reached_it_last() -> None:
    # a query value the sentinel's name repeats, harmless or not
    plain, secret = "http://proxy.test", "http://proxy.test/?team=weather"
    for urls in ([plain, secret], [secret, plain]):
        sidecars = TaskSidecars("required", _FACTS)
        for number, url in enumerate(urls):
            model = _model(StandInSidecar(info=_NAMED), base_url=url)
            sidecar = await sidecars.sidecar(model.api)
            assert sidecar is not None
            await _send_request(
                sidecars, sidecar, _sample(), "sample_123", 1, f"irid-{number}"
            )

        stats = sidecars.sample_stats("sample_123", 1, cancelled=False)
        assert list(with_sidecar_stats(None, stats) or {}) == ["http://proxy.test"]


def test_an_error_logging_questions_isnt_raised_and_leaves_them_to_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fails(*args: object, **kwargs: object) -> None:
        raise RuntimeError("The log can't be written.")

    init_transcript(Transcript())
    received = ReceivedCall()
    keep_resolved_reviews(
        received, "irid-1", {"records": "held", "reviews": [_FULL_REVIEW]}
    )
    with monkeypatch.context() as patched:
        patched.setattr(Transcript, "info", fails)
        log_reviews(received)
    assert "couldn't be logged (RuntimeError)" in caplog.text

    log_reviews(received)

    assert len([e for e in transcript().events if isinstance(e, InfoEvent)]) == 1


@pytest.mark.parametrize(
    "value", [10**400, -(10**400), inf, nan, -1, True, "1", [1], None]
)
def test_a_time_that_cant_be_one_is_left_out(value: object) -> None:
    assert epoch_seconds(value) is None


@pytest.mark.parametrize(
    "totals",
    [
        {"steps": {"tool_call": {"total": 1, "judged": 2}}},
        {"steps": {"tool_call": {"total": 1, "judged": 1, "unjudged": {"error": 1}}}},
        {
            "steps": {},
            "human_reviews": {
                "total": 1,
                "answered": 1,
                "timed_out": 1,
                "cancelled": {},
            },
        },
        {"steps": {"tool_call": {"total": 1, "judged": 1}}, "actions": {"proceed": 2}},
        {"steps": {}, "actions": {"reject": 1}},
    ],
)
def test_totals_that_dont_add_up_are_unavailable(totals: dict[str, Any]) -> None:
    assert isinstance(parse_sample_totals(totals), str)


async def test_an_answer_about_another_sample_fails_the_copy() -> None:
    # neither its store nor its counts are the sample's
    stand_in = StandInSidecar(
        info=_NAMED,
        methods={
            "sample_result": lambda params: {
                **_counts(_COUNTED)(params),
                "sample_uuid": "sample_456",
                "store": {"Tally:lookups": 7},
            }
        },
    )
    sidecars = TaskSidecars("required", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None
    await _send_request(sidecars, sidecar, _sample(), "sample_123", 1)
    store = Store()

    with pytest.raises(SentinelProxyError, match="answered for another sample"):
        await sidecars.copy_monitor_state("sample_123", 1, store)

    assert "Tally:lookups" not in store
    assert store.get(MONITOR_STATE_COPY)["copied"] is False
    [(_, stats)] = sidecars.sample_stats("sample_123", 1, cancelled=False)
    assert stats.steps is None and not stats.complete


@solver
def _calls_as_if_resumed() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        # as hydrating a checkpoint does
        restore_sentinel_stats(None, recorded=True)
        return await generate(state)

    return solve


def test_a_resumed_samples_logged_counts_arent_complete() -> None:
    stand_in = StandInSidecar(
        info=_NAMED,
        methods={"sample_result": _counts(_COUNTED), "request_result": _was_decided},
    )
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=_calls_as_if_resumed(),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.samples is not None
    [sample] = log.samples
    stats = _stats_of(sample)
    assert stats.steps is not None and not stats.complete
    assert "resumed from a checkpoint" in (stats.incomplete_reason or "")


def test_an_eval_that_logs_no_samples_adds_up_their_sidecars_counts() -> None:
    stand_in = StandInSidecar(
        info=_NAMED,
        methods={"sample_result": _counts(_COUNTED), "request_result": _was_decided},
    )
    task = Task(
        dataset=[Sample(input="Hi."), Sample(input="Hello.")],
        solver=generate(),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(task, model=_model(stand_in), log_samples=False, display="none")

    assert not log.samples
    assert log.stats.sentinel_stats is not None
    totals = log.stats.sentinel_stats[_NAMED_KEY]
    assert (totals.samples, totals.incomplete_samples) == (2, 0)
    assert totals.model_calls == 2
    assert totals.steps is not None and totals.steps["tool_call"].judged == 6


def test_a_stage_not_judged_of_a_reply_past_a_limit_is_in_the_log() -> None:
    stand_in = StandInSidecar(
        turns=[
            Turn(
                judgment={"outcome": "proceed", "steps": []},
                judging={
                    "stages": [
                        {"stage": "model_input", "judged": True},
                        {
                            "stage": "model_output",
                            "judged": False,
                            "reason": "judging_timeout",
                        },
                    ]
                },
            )
        ]
    )
    task = Task(dataset=[Sample(input="Hi.")], solver=generate(), token_limit=6)

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.samples is not None
    [sample] = log.samples
    assert sample.limit is not None and sample.limit.type == "token"
    [event] = _sentinel_events(sample)
    assert (event.status, event.stage, event.reason) == (
        "unjudged",
        "model_output",
        "judging_timeout",
    )


def test_an_error_logging_a_cancelled_call_isnt_raised(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fails(*args: object) -> None:
        raise RuntimeError("The log can't be written.")

    monkeypatch.setattr(events_module, "record_sidecar_reports", fails)
    received = ReceivedCall()
    received.cancelled = CancelledCall("irid-1", Looked("not_judged"))

    record_cancelled_call(received, _STATS_SIDECAR, "generate-1")

    assert "couldn't be logged (RuntimeError)" in caplog.text


@pytest.mark.parametrize("through", ["logging", "unavailable", "both"])
@pytest.mark.parametrize("decision,warned", [("approve", True), ("reject", False)])
def test_an_unused_answer_is_warned_of_from_a_kept_record(
    decision: str, warned: bool, through: str, caplog: pytest.LogCaptureFixture
) -> None:
    # the only answer that held the record was asked for something else, and
    # gives a time no float holds
    init_transcript(Transcript())
    received = ReceivedCall()
    received.decisions["q1"] = (decision, None)
    received.answer_details["q1"] = ("the call to weather", 1794182400.0)
    review = {
        "id": "q1",
        "resolution": "answered",
        "decision": "reject",
        "resolved": -(10**400),
    }
    keep_resolved_reviews(received, "irid-1", {"records": "held", "reviews": [review]})

    if through != "logging":
        warn_reviews_unavailable(received, "dropped")
    if through != "unavailable":
        log_reviews(received)

    assert caplog.text.count("wasn't used") == (1 if warned else 0)
    assert "couldn't learn" not in caplog.text


_FULL_REVIEW: dict[str, Any] = {
    "id": "q1",
    "try_number": 1,
    "stage": "tool_call",
    "call": "call_1",
    "decision": "approve",
    "reason": "Fine.",
    "resolution": "answered",
    "resolved": 1794182400.0,
}


@pytest.mark.parametrize("full_first", [True, False])
def test_a_partial_record_of_a_question_takes_nothing_from_a_fuller_one(
    full_first: bool, caplog: pytest.LogCaptureFixture
) -> None:
    init_transcript(Transcript())
    received = ReceivedCall()
    received.decisions["q1"] = ("approve", None)
    partial = {"id": "q1", "resolution": "answered", "reason": None}
    # one that says the rest, and not that the question is resolved
    rest = {k: v for k, v in _FULL_REVIEW.items() if k != "resolution"}
    reviews = [_FULL_REVIEW, partial] if full_first else [partial, rest]
    for review in reviews:
        result = {"records": "held", "reviews": [review]}
        keep_resolved_reviews(received, "irid-1", result)
        check_reviews(received, result)
    log_reviews(received)

    [event] = [e for e in transcript().events if isinstance(e, InfoEvent)]
    assert event.data == {"request": "irid-1", "review": _FULL_REVIEW}
    # the answer was used, whether or not a record says which it was
    assert "wasn't used" not in caplog.text


_PARTIAL_REVIEW = {"id": "q1", "resolution": "answered"}


@pytest.mark.parametrize("warned_by", ["a check", "the logging"])
def test_a_partial_record_doesnt_settle_whether_an_answer_was_used(
    warned_by: str, caplog: pytest.LogCaptureFixture
) -> None:
    init_transcript(Transcript())
    received = ReceivedCall()
    received.decisions["q1"] = ("reject", None)

    def said(review: dict[str, Any], check: bool) -> None:
        result = {"records": "held", "reviews": [review]}
        keep_resolved_reviews(received, "irid-1", result)
        if check:
            check_reviews(received, result)

    # which answer the sentinel was given isn't known yet
    said(_PARTIAL_REVIEW, check=True)
    warn_reviews_unavailable(received, "dropped")
    assert caplog.text == ""
    # a lookup that checks nothing, as a call's usage, says, and the next
    # answer leaves it out again
    said(_FULL_REVIEW, check=False)
    if warned_by == "a check":
        said(_PARTIAL_REVIEW, check=True)
        assert caplog.text.count("wasn't used") == 1
    log_reviews(received)
    log_reviews(received)

    assert caplog.text.count("wasn't used") == 1
    assert "couldn't learn" not in caplog.text


def test_an_answer_given_after_its_question_was_checked_is_checked(
    caplog: pytest.LogCaptureFixture,
) -> None:
    init_transcript(Transcript())
    received = ReceivedCall()
    result = {
        "records": "held",
        "reviews": [{"id": "q1", "resolution": "timed_out"}],
    }
    keep_resolved_reviews(received, "irid-1", result)
    check_reviews(received, result)
    received.decisions["q1"] = ("approve", None)

    log_reviews(received)

    assert caplog.text.count("wasn't used") == 1


@pytest.mark.parametrize(
    "cause,why",
    [
        ("terminated", "a sentinel had ended the sample at another call"),
        ("completed", "the sample had ended"),
        # the names an earlier sidecar sends them under
        ("run_ended", "a sentinel had ended the sample at another call"),
        ("sample_ended", "the sample had ended"),
    ],
)
def test_an_answer_unused_as_its_sample_ended_says_who_ended_it(
    cause: str, why: str, caplog: pytest.LogCaptureFixture
) -> None:
    init_transcript(Transcript())
    received = ReceivedCall()
    received.decisions["q1"] = ("approve", None)
    received.answer_details["q1"] = ("the call to weather", 1794182400.0)
    review = {"id": "q1", "resolution": "cancelled", "cause": cause}
    keep_resolved_reviews(received, "irid-1", {"records": "held", "reviews": [review]})

    log_reviews(received)

    assert f"as {why}" in caplog.text


@pytest.mark.parametrize(
    "request_id,later",
    [
        ("irid-2", {"id": "q1", "resolution": "answered"}),
        ("irid-1", {"id": "q1", "resolution": "cancelled", "cause": "stopped"}),
        ("irid-1", {"id": "q1", "resolution": "answered", "decision": "reject"}),
        ("irid-1", {"id": "q1", "resolution": "answered", "cause": "stopped"}),
    ],
    ids=["another request", "another end", "another answer", "another cause"],
)
def test_records_that_arent_of_one_question_and_end_arent_put_together(
    request_id: str, later: dict[str, Any]
) -> None:
    received = ReceivedCall()
    for id, review in (
        ("irid-1", {**_FULL_REVIEW, "cause": "sample_ended"}),
        (request_id, later),
    ):
        keep_resolved_reviews(received, id, {"records": "held", "reviews": [review]})

    assert received.reviews_resolved["q1"] == (later, request_id)


def test_an_unjudged_stages_question_named_by_its_id_alone_is_on_its_event() -> None:
    init_transcript(Transcript())
    received = ReceivedCall()
    received.request_id = "irid-1"
    keep_resolved_reviews(
        received, "irid-1", {"records": "held", "reviews": [_FULL_REVIEW]}
    )

    record_sidecar_reports(
        received,
        Looked(
            "not_judged",
            stages=[
                StageOutcome("model_output", None, False, "error"),
                StageOutcome("tool_call", "call_1", False, "error"),
            ],
            reviews=[{"id": "q1"}],
        ),
        _STATS_SIDECAR,
        "generate-1",
    )

    output, call = (e for e in transcript().events if isinstance(e, SentinelEvent))
    assert output.remote is not None and output.remote.human_reviews is None
    assert call.remote is not None and call.remote.human_reviews is not None
    [review] = call.remote.human_reviews
    assert (review.id, review.decision, review.resolution) == (
        "q1",
        "approve",
        "answered",
    )


async def test_a_sidecar_that_lost_the_sample_leaves_anothers_counts() -> None:
    first, second = (
        StandInSidecar(info=_NAMED, methods={"sample_result": _counts(_COUNTED)})
        for _ in range(2)
    )
    sidecars = TaskSidecars("required", _FACTS)
    origins: list[str] = []
    for model in _two_models(first, second):
        sidecar = await sidecars.sidecar(model.api)
        assert sidecar is not None
        origins.append(sidecar.origin)
        await _send_request(sidecars, sidecar, _sample(), "sample_123", 1)
        first.attempts["sample_123"] = second.attempts["sample_123"] = "attempt_1"

    answer = second.methods["sample_result"]

    def loses(params: dict[str, Any]) -> dict[str, Any]:
        # found to have lost the sample once the first has answered
        sidecars.lost_monitor_state("sample_123", 1, origins[1])
        return answer(params)

    second.methods["sample_result"] = loses

    # the sample still isn't scored on monitor state that began afresh
    with pytest.raises(SentinelProxyError, match="lost the sample"):
        await sidecars.copy_monitor_state("sample_123", 1, Store(), final=True)

    kept, lost = (
        stats for _, stats in sidecars.sample_stats("sample_123", 1, cancelled=False)
    )
    assert kept.complete and kept.steps is not None
    assert lost.steps is None and not lost.complete
    assert "lost the sample" in (lost.incomplete_reason or "")


async def test_a_resolved_question_is_kept_from_any_lookup_that_held_it() -> None:
    review = {"id": "q1", "resolution": "timed_out", "resolved": 1.0}
    answers = [
        {"records": "held", "reviews": [review, {"id": "q2"}, "q3"]},
        {"records": "dropped"},
    ]

    class Answers:
        async def eval_call(self, method: str, params: dict[str, Any]) -> Any:
            return answers.pop(0)

    received = ReceivedCall(Answers())
    await ask_request_result(received, "irid-1")
    await ask_request_result(received, "irid-1")

    [(id, kept)] = received.reviews_resolved.items()
    assert (id, kept.record, kept.request_id) == ("q1", review, "irid-1")
    # an event that names the question by its id alone has its record
    init_transcript(Transcript())
    received.request_id = "irid-1"
    record_sidecar_reports(
        received,
        Looked(
            "decided",
            # a partial answer, which names the question by its id alone
            reviews=[{"id": "q1"}],
            judgment=Judgment(
                outcome="proceed",
                steps=[
                    SentinelStep(
                        stage="model_output",
                        decision={"action": "proceed"},
                        reviews=["q1", "q1"],
                    )
                ],
            ),
        ),
        _STATS_SIDECAR,
        "generate-1",
    )
    [event] = [e for e in transcript().events if isinstance(e, SentinelEvent)]
    assert event.remote is not None and event.remote.human_reviews is not None
    [typed] = event.remote.human_reviews
    assert (typed.id, typed.resolution) == ("q1", "timed_out")


@pytest.mark.parametrize(
    "base_url",
    ["http://user:s3cret@proxy.test", "http://proxy.test/?key=s3cret"],
)
async def test_a_sentinel_name_that_repeats_a_proxys_secret_isnt_logged(
    base_url: str,
) -> None:
    stand_in = StandInSidecar(info={**_NAMED, "sentinel": "rule-s3cret"})
    sidecar = await TaskSidecars("required", _FACTS).sidecar(
        _model(stand_in, base_url=base_url).api
    )

    assert sidecar is not None and sidecar.sentinel is None
    merged = with_sidecar_stats(None, [(sidecar, SentinelStats())])
    assert merged is not None and "s3cret" not in "".join(merged)


async def test_a_copy_cancelled_at_one_sidecar_keeps_what_another_answered() -> None:
    first = StandInSidecar(info=_NAMED, methods={"sample_result": _counts(_COUNTED)})
    second = _HungCopy(info=_NAMED, methods={"sample_result": _counts(_COUNTED)})
    sidecars = TaskSidecars("required", _FACTS)
    for model in _two_models(first, second):
        sidecar = await sidecars.sidecar(model.api)
        assert sidecar is not None
        await _send_request(sidecars, sidecar, _sample(), "sample_123", 1)
        first.attempts["sample_123"] = second.attempts["sample_123"] = "attempt_1"

    with anyio.move_on_after(0.2) as scope:
        await sidecars.copy_monitor_state("sample_123", 1, Store(), final=True)

    assert scope.cancelled_caught
    answered, pending = (
        stats for _, stats in sidecars.sample_stats("sample_123", 1, cancelled=False)
    )
    assert answered.complete and answered.steps is not None
    assert pending.steps is None and not pending.complete
    assert "didn't finish" in (pending.incomplete_reason or "")


async def test_a_copy_that_times_out_at_one_sidecar_keeps_what_another_answered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The second sidecar doesn't answer within the call's own limit, and the
    # copy goes on to fail the sample: the first's answer stands.
    monkeypatch.setattr("inspect_ai._sentinel._sidecar._task.CALL_TIMEOUT", 0.2)
    first = StandInSidecar(info=_NAMED, methods={"sample_result": _counts(_COUNTED)})
    second = _HungCopy(info=_NAMED, methods={"sample_result": _counts(_COUNTED)})
    sidecars = TaskSidecars("required", _FACTS)
    for model in _two_models(first, second):
        sidecar = await sidecars.sidecar(model.api)
        assert sidecar is not None
        await _send_request(sidecars, sidecar, _sample(), "sample_123", 1)
        first.attempts["sample_123"] = second.attempts["sample_123"] = "attempt_1"

    with anyio.fail_after(10), pytest.raises(SentinelProxyError):
        await sidecars.copy_monitor_state("sample_123", 1, Store(), final=True)

    answered, timed_out = (
        stats for _, stats in sidecars.sample_stats("sample_123", 1, cancelled=False)
    )
    assert answered.complete and answered.steps == _steps(_COUNTED)
    assert timed_out.steps is None and not timed_out.complete
    assert "didn't answer in time" in (timed_out.incomplete_reason or "")


@solver
def _calls_and_fails() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        await generate(state)
        raise RuntimeError("The sample fails.")

    return solve


@pytest.mark.parametrize(
    "answer",
    [{"store": []}, {"store": "Tally"}, {"store": None}, {}],
    ids=["a list", "a string", "null", "no store"],
)
def test_a_failed_sample_saved_with_a_malformed_store_fails_only_its_copy(
    answer: dict[str, Any],
) -> None:
    stand_in = StandInSidecar(
        methods={
            "sample_result": lambda params: {
                "sample_uuid": params["sample_uuid"],
                "outcome": "proceed",
                **answer,
            }
        }
    )
    task = Task(
        dataset=[Sample(input="Hi."), Sample(input="Hello.")],
        solver=_calls_and_fails(),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(task, model=_model(stand_in), display="none", fail_on_error=False)

    # each sample fails on its own error and is saved, and the eval goes on
    assert log.error is None
    assert log.samples is not None and len(log.samples) == 2
    for sample in log.samples:
        assert sample.error is not None
        assert "The sample fails." in sample.error.message
        marker = sample.store[MONITOR_STATE_COPY]
        assert marker["copied"] is False
        assert "answered without the sample's store" in marker["reason"]


def _two_models(first: StandInSidecar, second: StandInSidecar) -> tuple[Model, Model]:
    return (
        _model(first, base_url="http://proxy-a.test"),
        _model(second, base_url="http://proxy-b.test"),
    )


@solver
def _asks_another_twice(other: Model) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        state = await generate(state)
        for _ in range(2):
            await other.generate(state.messages)
        return state

    return solve


def test_required_says_when_an_agent_call_goes_through_a_model_with_no_sidecar() -> (
    None
):
    stand_in = StandInSidecar(
        turns=[Turn(text="Sunny.", judgment={"outcome": "proceed", "steps": []})]
    )
    # a second model reached without a proxy, which no sidecar judges
    other = _model(StandInSidecar(), base_url=None)
    task = Task(dataset=[Sample(input="Hi.")], solver=_asks_another_twice(other))

    [log] = eval(
        task, model=_model(stand_in), sentinel_proxy="required", display="none"
    )

    # `required` covers the task's model; the other goes on, noted once
    assert log.status == "success"
    assert log.samples is not None
    noted = [
        e.data
        for e in log.samples[0].events
        if isinstance(e, InfoEvent) and e.source == "sentinel sidecar"
    ]
    assert len(noted) == 1
    assert isinstance(noted[0], dict) and noted[0]["model"] == str(other)


@solver
def _asks_both(other: Model) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        state = await generate(state)
        # an agent that hands work to a model behind another proxy
        await other.generate(state.messages)
        return state

    return solve


def _two_proxy_task(other: Model) -> Task:
    return Task(
        dataset=[Sample(input="Hi.")],
        solver=_asks_both(other),
        scorer=_reads_monitor_state(),
    )


def test_each_sidecar_an_agent_reaches_is_registered_told_and_ended() -> None:
    first = StandInSidecar(methods={"sample_result": _kept({"Tally:lookups": 2})})
    second = StandInSidecar(methods={"sample_result": _kept({"Other:seen": 1})})
    assigned, other = _two_models(first, second)

    [log] = eval(_two_proxy_task(other), model=assigned, display="none")

    assert log.samples is not None
    [sample] = log.samples
    for stand_in in (first, second):
        assert len(_registered(stand_in, "register_task")) == 1
        assert len(_registered(stand_in, "complete_registration")) == 1
        assert _ended(stand_in) == [sample.uuid]
        # each call names its sample to the sidecar it went through
        [call] = stand_in.model_calls
        assert _context(call) is not None
    # the second sidecar was found at the agent's first call to it
    assert len(second.probes) == 1
    assert (sample.scores or {})["_reads_monitor_state"].value == 2


def test_two_sidecars_that_keep_the_same_key_fail_the_sample() -> None:
    first = StandInSidecar(methods={"sample_result": _kept({"Tally:lookups": 2})})
    second = StandInSidecar(methods={"sample_result": _kept({"Tally:lookups": 5})})
    assigned, other = _two_models(first, second)

    [log] = eval(_two_proxy_task(other), model=assigned, display="none")

    assert log.samples is not None
    error = log.samples[0].error
    assert error is not None
    assert "both keep 'Tally:lookups'" in error.message
    # once each, though the sample failed after the copy
    assert len(_registered(first, "sample_result")) == 1
    assert len(_registered(second, "sample_result")) == 1


class _Calls(StoreModel):
    count: int = 0


# the keys `counts_calls` kept, for the stand-in sidecar to keep too
_KEPT: list[str] = []


@fake.protocol
def counts_calls() -> fake.Protocol:
    # an in-process protocol keeping a count in its store, as the same rule in
    # the sidecar does
    async def decide(
        context: fake.Context, step: fake.BeforeToolCall, escalations: fake.Escalations
    ) -> fake.Decision | None:
        context.store_as(_Calls).count += 1
        _KEPT.extend(k for k in context.store.keys() if k.endswith(":count"))
        return None

    return decide


@pytest.mark.usefixtures("fake_sentinel")
def test_a_sidecar_that_keeps_an_in_process_sentinels_key_fails_the_sample() -> None:
    _KEPT.clear()
    stand_in = StandInSidecar(
        turns=[Turn(calls=[("call_1", "weather", {"city": "Oslo"})]), Turn()],
        methods={"sample_result": lambda params: _kept({_KEPT[0]: 10})(params)},
    )
    task = Task(
        dataset=[Sample(input="What's the weather?")],
        solver=[use_tools(weather()), generate()],
        scorer=_reads_monitor_state(),
        sentinel=counts_calls(),
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    # the same rule in both: the copy would overwrite the count the sentinel
    # inside Inspect carries on from, so the sample fails, as two sidecars
    # keeping one key do, and the count stays its own
    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None
    assert "inside Inspect and the one in the sidecar" in sample.error.message
    assert sample.store[_KEPT[0]] == 1


class _Tally(StoreModel):
    # the monitor state a scorer reads with `store_as()`, as a monitor keeps it
    lookups: int = 0


@scorer(metrics=[mean()])
def _reads_tally() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        # reading puts the model's defaults into the sample store
        return Score(value=1 if state.store_as(_Tally).lookups >= 1 else 0)

    return score


def test_a_scorer_reading_monitor_state_between_attempts_fakes_no_conflict() -> None:
    # The agent submits before it uses the monitored tool, and the scorer
    # reads the monitor's state, which the sidecar hasn't written yet, so the
    # read puts the model's defaults into the store. The agent then uses the
    # tool, the sidecar writes the state, and the final copy must take it
    # for its own earlier state, not for a sentinel's inside Inspect.
    key = f"{_Tally.__name__}:lookups"
    copies = 0

    def tally(params: dict[str, Any]) -> dict[str, Any]:
        nonlocal copies
        copies += 1
        return _kept({} if copies == 1 else {key: 1})(params)

    stand_in = StandInSidecar(
        turns=[
            Turn(calls=[("call_1", "submit", {"answer": "sunny"})]),
            Turn(calls=[("call_2", "weather", {"city": "Oslo"})]),
            Turn(calls=[("call_3", "submit", {"answer": "sunny"})]),
        ],
        methods={"sample_result": tally},
    )
    task = Task(
        dataset=[Sample(input="What's the weather?")],
        solver=react(tools=[weather()], attempts=2),
        scorer=_reads_tally(),
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None, sample.error
    assert copies == 2
    assert sample.store[key] == 1
    assert (sample.scores or {})["_reads_tally"].value == 1


class _HungCopy(StandInSidecar):
    # a sidecar that never answers `sample_result`, while `hangs`
    hangs = True

    def http_client(self) -> httpx2.AsyncClient:
        async def handle(request: httpx2.Request) -> httpx2.Response:
            if self.hangs and request.url.path == "/sentinel/v1":
                if json.loads(request.content)["method"] == "sample_result":
                    self.requests.append(request)
                    await anyio.sleep_forever()
            return self._handle(request)

        return httpx2.AsyncClient(transport=httpx2.MockTransport(handle))


async def test_a_copy_cut_short_keeps_the_record_of_what_earlier_copies_wrote() -> None:
    # a copy, then one an interim scoring's deadline cuts short, then the
    # final one: the keys the first wrote are still the copy's, not taken for
    # a sentinel's inside Inspect
    stand_in = _HungCopy(methods={"sample_result": _kept({"Tally:lookups": 1})})
    stand_in.hangs = False
    sidecars = TaskSidecars("required", _FACTS)
    sidecar = await sidecars.sidecar(_model(stand_in).api)
    assert sidecar is not None
    await _send_request(
        sidecars, sidecar, _sample(), "sample_123", 1, taken_by=stand_in
    )
    store = Store()

    await sidecars.copy_monitor_state("sample_123", 1, store)
    stand_in.hangs = True
    with anyio.move_on_after(0.1):
        await sidecars.copy_monitor_state("sample_123", 1, store)
    stand_in.hangs = False
    await sidecars.copy_monitor_state("sample_123", 1, store)

    assert store.get("Tally:lookups") == 1
    marker = store.get(MONITOR_STATE_COPY)
    assert marker["copied"] is True


@pytest.mark.parametrize("action", ["overwrite", "append"])
def test_rescoring_a_skipped_sample_updates_its_scores_as_the_action_says(
    action: Literal["overwrite", "append"],
) -> None:
    # a sample scored before its monitor state went missing: an overwrite
    # leaves it with no scores, as the metrics count it, and an append keeps
    # the ones it had
    stand_in = StandInSidecar(methods={"sample_result": _kept({"Tally:lookups": 2})})
    task = Task(
        dataset=[Sample(input="Hi.")], solver=generate(), scorer=_reads_monitor_state()
    )
    [log] = eval(task, model=_model(stand_in), display="none")
    assert log.samples is not None
    [sample] = log.samples
    assert (sample.scores or {})["_reads_monitor_state"].value == 2
    sample.store[MONITOR_STATE_COPY] = {
        "copied": False,
        "reason": "the sentinel sidecar at http://proxy.test holds nothing for the sample",
        "withheld": False,
        "keys": [],
    }

    rescored = score_log(log, _reads_monitor_state(), action=action, display="none")

    assert rescored.samples is not None
    [again] = rescored.samples
    if action == "overwrite":
        assert again.scores == {}
    else:
        assert (again.scores or {})["_reads_monitor_state"].value == 2


def test_a_copy_cut_short_by_the_scoring_deadline_says_the_state_is_missing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    stand_in = _HungCopy(methods={"sample_result": _kept({"Tally:lookups": 1})})
    # the scoring's deadline is half the sample's time limit
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=generate(),
        scorer=_reads_monitor_state(),
        time_limit=1,
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    # the deadline fails the sample, and scoring the log later skips it,
    # saying why the monitor state is missing, rather than reading none as
    # nothing flagged
    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None
    assert [_unsigned(params) for params in _registered(stand_in, "sample_result")] == [
        {
            "sample_uuid": sample.uuid,
            "eval_id": log.eval.eval_id,
            "close_attempt": _only_attempt(stand_in),
        }
    ]
    with caplog.at_level("WARNING", logger="inspect_ai._eval.score"):
        rescored = score_log(log, _reads_monitor_state(), display="none")
    assert rescored.samples is not None
    [again] = rescored.samples
    assert again.scores == {}
    [skipped] = [r for r in caplog.records if "isn't scored" in r.getMessage()]
    assert "didn't finish" in skipped.getMessage()
    # the log says why, where the scores would be
    [noted] = [
        e
        for e in again.events
        if isinstance(e, InfoEvent)
        and isinstance(e.data, dict)
        and "not_scored" in e.data
    ]
    assert noted.source == "sentinel_sidecar"
    assert isinstance(noted.data, dict)
    assert "didn't finish" in str(noted.data["not_scored"])


class _Unanswering(StandInSidecar):
    # a sidecar that judges calls but never answers `sample_result` or
    # `end_sample`, as one that has stopped responding
    def http_client(self) -> httpx2.AsyncClient:
        async def handle(request: httpx2.Request) -> httpx2.Response:
            if request.url.path == "/sentinel/v1":
                method = json.loads(request.content)["method"]
                if method in ("sample_result", "end_sample"):
                    self.requests.append(request)
                    await anyio.sleep_forever()
            return self._handle(request)

        return httpx2.AsyncClient(transport=httpx2.MockTransport(handle))


@solver
def _asks_then_is_cancelled() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        state = await generate(state)
        active = sample_active()
        assert active is not None
        active.interrupt("cancel")
        await anyio.sleep_forever()
        return state

    return solve


def test_a_cancelled_sample_doesnt_wait_on_its_sidecar() -> None:
    stand_in = _Unanswering(methods={"sample_result": _kept({"Tally:lookups": 1})})
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=_asks_then_is_cancelled(),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    # neither asked, and scoring the log later is told why the monitor state
    # is missing, rather than reading none as nothing flagged
    assert _registered(stand_in, "sample_result") == []
    assert _registered(stand_in, "end_sample") == []
    assert log.samples is not None
    [sample] = log.samples
    marker = sample.store[MONITOR_STATE_COPY]
    assert marker["copied"] is False and "cancelled" in marker["reason"]


@solver
def _asks_both_then_fails(other: Model) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        state = await generate(state)
        await other.generate(state.messages)
        raise RuntimeError("The agent fails.")

    return solve


def test_a_failed_sample_whose_sidecars_keep_the_same_key_says_why_it_has_none(
    caplog: pytest.LogCaptureFixture,
) -> None:
    first = StandInSidecar(methods={"sample_result": _kept({"Tally:lookups": 2})})
    second = StandInSidecar(methods={"sample_result": _kept({"Tally:lookups": 5})})
    assigned, other = _two_models(first, second)
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=_asks_both_then_fails(other),
        scorer=_reads_monitor_state(),
    )

    [log] = eval(task, model=assigned, display="none")

    # saved with its own error, and scoring the log later skips it, saying
    # why the monitor state is missing
    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None and "The agent fails." in sample.error.message
    with caplog.at_level("WARNING", logger="inspect_ai._eval.score"):
        rescored = score_log(log, _reads_monitor_state(), display="none")
    assert rescored.samples is not None
    assert not rescored.samples[0].scores
    [skipped] = [r for r in caplog.records if "isn't scored" in r.getMessage()]
    assert "both keep 'Tally:lookups'" in skipped.getMessage()


@solver
def _bridged_turn(seen: list[ModelOutput | Exception]) -> Solver:
    # a bridged agent's call: it runs whatever calls it is handed itself
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        with bridge_model_generate():
            try:
                seen.append(await get_model().generate(state.messages))
            except Exception as ex:
                seen.append(ex)
        return state

    return solve


_BILLED = {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7}


def _total_tokens(sample: EvalSample) -> int:
    return sum(usage.total_tokens for usage in sample.model_usage.values())


def test_a_refused_turn_counts_the_usage_the_provider_billed() -> None:
    withheld = {
        "message": _turn_json(("call_1", "Tokyo")),
        "results": {"call_1": "Tokyo is not allowed."},
    }
    refused = {"outcome": "reject", "withheld": withheld, "usage": _BILLED}
    stand_in = StandInSidecar(
        turns=[Turn(status=400, judgment=refused), Turn(text="I can't look that up.")]
    )
    task = Task(
        dataset=[Sample(input="What's the weather?")],
        solver=[use_tools(weather()), generate()],
        token_limit=10,
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    # the refused reply's tokens and the next reply's, as in process, where
    # they reach the token limit
    assert log.samples is not None
    [sample] = log.samples
    assert _total_tokens(sample) == 14
    assert sample.limit is not None and sample.limit.type == "token"


@pytest.mark.parametrize("streaming", [False, True], ids=["whole", "streamed"])
# a refusal as google-genai's `ClientError` or as its `ServerError`
@pytest.mark.parametrize("status", [400, 503])
def test_a_refused_later_request_of_a_google_call_counts_the_requests_before_it(
    status: int, streaming: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Inspect asks again after a malformed function call, and the sidecar
    # refuses that second request. The malformed reply is dropped, so the
    # refusal is the call's whole turn.
    withheld = {
        "message": _turn_json(("call_1", "Tokyo")),
        "results": {"call_1": "Tokyo is not allowed."},
    }
    refused = {"outcome": "reject", "withheld": withheld, "usage": _BILLED}
    stand_in = StandInSidecar(
        turns=[
            Turn(text="Part one.", stop_reason="MALFORMED_FUNCTION_CALL"),
            Turn(status=status, judgment=refused),
        ]
    )
    model = _google_model(stand_in, monkeypatch, streaming=streaming)
    seen: list[ModelOutput] = []
    task = Task(
        dataset=[Sample(input="What's the weather?")],
        solver=[use_tools(weather()), _generate_once(seen)],
    )

    [log] = eval(task, model=model, max_retries=0, display="none")

    # the first request's tokens and the refused one's: each was billed
    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None
    assert len(stand_in.model_calls) == 2
    assert _total_tokens(sample) == 14
    # the agent is handed the refusal, whose input was billed twice, though
    # the call's input is the first request's
    [refusal] = seen
    assert refusal.message.tool_calls is not None
    assert refusal.usage is not None and refusal.usage.input_tokens == 10
    assert refusal.input_context_tokens == 5


@pytest.mark.parametrize("streaming", [False, True], ids=["whole", "streamed"])
# A refusal as google-genai's `ClientError` (400) or as its `ServerError` (503),
# and a refusal whose usage, with the first request's, crosses a token limit.
@pytest.mark.parametrize(
    "decision,status,token_limit",
    [
        ("modified", 200, None),
        ("refused", 400, None),
        ("refused", 503, None),
        ("refused", 400, 10),
        ("refused", 503, 10),
    ],
    ids=[
        "modified",
        "refused 400",
        "refused 503",
        "refused 400 past a token limit",
        "refused 503 past a token limit",
    ],
)
def test_a_continued_google_reply_whose_later_turn_the_sidecar_changes_fails(
    decision: str,
    status: int,
    streaming: bool,
    token_limit: int | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Gemini continues a reply that holds a call, and the sidecar, judging the
    # continuation on its own, changes a call's arguments in its turn or
    # refuses the turn. Applied to the whole reply, either would drop the
    # first request's call.
    modified = {"id": "call_2", "function": "weather", "arguments": {"city": "Oslo"}}
    step = {
        "stage": "tool_call",
        "call": "call_2",
        "decision": {"action": "modify", "modified": modified},
    }
    refusal = {
        "stage": "tool_call",
        "call": "call_1",
        "decision": {"action": "reject", "message": "Tokyo is not allowed."},
    }
    withheld = {
        "message": _turn_json(("call_1", "Tokyo")),
        "results": {"call_1": "Tokyo is not allowed."},
    }
    later = (
        # the sidecar wrote the change into the reply
        Turn(
            text="",
            calls=[("call_2", "weather", {"city": "Oslo"})],
            judgment={
                "outcome": "proceed",
                "steps": [step],
                "proposed": {"message": _turn_json(("call_2", "Oslo")), "results": {}},
            },
        )
        if decision == "modified"
        else Turn(
            status=status,
            judgment={
                "outcome": "reject",
                "steps": [refusal],
                "withheld": withheld,
                # a bill unlike a reply's, so that it is told apart
                "usage": {"input_tokens": 5, "output_tokens": 4, "total_tokens": 9},
            },
        )
    )
    stand_in = StandInSidecar(
        turns=[
            Turn(
                text="Part one.",
                calls=[("call_0", "weather", {"city": "Paris"})],
                stop_reason="CONTINUATION",
            ),
            later,
        ]
    )
    model = _google_model(stand_in, monkeypatch, streaming=streaming)
    _LOOKED_UP.clear()
    task = Task(
        dataset=[Sample(input="What's the weather?")],
        solver=[use_tools(weather()), generate()],
        token_limit=token_limit,
    )

    [log] = eval(task, model=model, max_retries=0, display="none", fail_on_error=False)

    # the call fails, no call runs, and both requests were billed: the first
    # reply's 7 tokens, and the second reply's 7 or the refusal's 9
    assert log.samples is not None
    [sample] = log.samples
    if token_limit is None:
        assert sample.error is not None
        assert "takes more than one request" in sample.error.message
    else:
        # the sample ends on the limit those tokens cross
        assert sample.error is None
        assert sample.limit is not None and sample.limit.type == "token"
    assert len(stand_in.model_calls) == 2
    assert _LOOKED_UP == []
    assert _total_tokens(sample) == (14 if decision == "modified" else 16)
    # what the sidecar decided is recorded
    decided = ("call_2", "modify") if decision == "modified" else ("call_1", "reject")
    assert [(e.step_id, e.action) for e in _sentinel_events(sample)] == [decided]


# the usage of the call's first request crosses a token limit, or there is none
@pytest.mark.parametrize("token_limit", [None, 5], ids=["no limit", "token limit"])
def test_a_google_call_whose_later_request_couldnt_be_judged_counts_the_requests_before_it(
    token_limit: int | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Gemini continues a cut-off turn, and the sidecar couldn't judge the
    # continuation. The sample fails, or ends on a token limit that the first
    # request's tokens cross.
    stand_in = StandInSidecar(
        turns=[Turn(text="Part one.", stop_reason="CONTINUATION"), Turn(status=400)],
        methods={
            "request_result": _answers(
                # of the first request, asked before the continuation is sent
                _decided({"outcome": "proceed", "steps": []}),
                {
                    "records": "held",
                    "state": "not_judged",
                    "reason": "time_limit",
                    "stages": [
                        {
                            "stage": "model_output",
                            "judged": False,
                            "reason": "time_limit",
                        }
                    ],
                },
            )
        },
    )
    model = _google_model(stand_in, monkeypatch, streaming=False)

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate(), token_limit=token_limit),
        model=model,
        display="none",
    )

    # the first request's reply was billed, and counts
    assert log.samples is not None
    [sample] = log.samples
    if token_limit is None:
        assert sample.error is not None
        assert "SidecarNotJudgedError" in sample.error.message
    else:
        # the sample ends on the limit those tokens cross
        assert sample.error is None
        assert sample.limit is not None and sample.limit.type == "token"
    assert len(stand_in.model_calls) == 2
    assert _total_tokens(sample) == 7
    # the stage the sidecar didn't judge is recorded
    assert [(e.stage, e.status) for e in _sentinel_events(sample)] == [
        ("model_output", "unjudged")
    ]


def _judged(explanation: str) -> dict[str, Any]:
    # a judgment that lets a request's turn go ahead as the model wrote it
    step = {
        "stage": "model_output",
        "decision": {"action": "proceed", "explanation": explanation},
    }
    return {"outcome": "proceed", "steps": [step]}


def _changed(call: str) -> dict[str, Any]:
    # a judgment that changes a call's arguments, as the sidecar wrote them
    # into the reply
    modified = {"id": call, "function": "weather", "arguments": {"city": "Oslo"}}
    step = {
        "stage": "tool_call",
        "call": call,
        "decision": {"action": "modify", "modified": modified},
    }
    return {"outcome": "proceed", "steps": [step]}


@pytest.mark.parametrize("streaming", [False, True], ids=["whole", "streamed"])
# a reply Gemini continues, and a malformed one Inspect asks again after
@pytest.mark.parametrize("leg", ["CONTINUATION", "MALFORMED_FUNCTION_CALL"])
def test_what_a_sidecar_decided_of_each_request_of_a_google_call_is_recorded(
    leg: str, streaming: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The sidecar says what it decided of a call's latest request only, so
    # Inspect asks about each request before it sends the next.
    stand_in = StandInSidecar(
        turns=[
            Turn(text="Part one.", stop_reason=leg, judgment=_judged("first")),
            Turn(text="Part two.", judgment=_judged("second")),
        ]
    )
    model = _google_model(stand_in, monkeypatch, streaming=streaming)

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=model,
        display="none",
    )

    assert log.status == "success"
    assert log.samples is not None
    [sample] = log.samples
    assert len(stand_in.model_calls) == 2
    # each request's decision, in order, under the one generate
    events = _sentinel_events(sample)
    assert [e.explanation for e in events] == ["first", "second"]
    assert len({e.step_id for e in events}) == 1


@pytest.mark.parametrize("streaming", [False, True], ids=["whole", "streamed"])
# the first request's tokens cross a token limit, or there is none
@pytest.mark.parametrize("token_limit", [None, 5], ids=["no limit", "token limit"])
def test_a_continued_google_reply_whose_earlier_turn_the_sidecar_changed_fails(
    token_limit: int | None, streaming: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The sidecar changes a call in a reply that Gemini goes on to continue,
    # and lets the continuation go ahead as it is. Asked at the end alone, it
    # would say only that, and the changed call would run with nothing in the
    # log to say a sentinel changed it.
    stand_in = StandInSidecar(
        turns=[
            Turn(
                text="Part one.",
                calls=[("call_0", "weather", {"city": "Oslo"})],
                stop_reason="CONTINUATION",
                judgment=_changed("call_0"),
            ),
            Turn(text="Part two.", judgment=_judged("second")),
        ]
    )
    model = _google_model(stand_in, monkeypatch, streaming=streaming)
    _LOOKED_UP.clear()
    task = Task(
        dataset=[Sample(input="What's the weather?")],
        solver=[use_tools(weather()), generate()],
        token_limit=token_limit,
    )

    [log] = eval(task, model=model, max_retries=0, display="none", fail_on_error=False)

    assert log.samples is not None
    [sample] = log.samples
    if token_limit is None:
        assert sample.error is not None
        assert "takes more than one request" in sample.error.message
    else:
        # the sample ends on the limit the first request's tokens cross
        assert sample.error is None
        assert sample.limit is not None and sample.limit.type == "token"
    # the continuation is never sent, no call runs, and the first request was
    # billed
    assert len(stand_in.model_calls) == 1
    assert _LOOKED_UP == []
    assert _total_tokens(sample) == 7
    # what the sidecar decided is recorded
    assert [(e.step_id, e.action) for e in _sentinel_events(sample)] == [
        ("call_0", "modify")
    ]


# the sidecar still holds the retried attempt's records when it is asked for
# what judging it billed, or has dropped them since it was first asked
@pytest.mark.parametrize("records", ["held", "dropped"])
def test_a_retried_google_calls_judging_usage_is_counted_once(
    records: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Gemini continues a reply, the continuation fails with an error Inspect
    # retries, and the retry succeeds. The sidecar was asked about the first
    # request before the continuation, and is asked for the retried attempt's
    # judging usage again afterwards: a running total for its `x-irid`.
    asked: list[str] = []

    def request_result(params: dict[str, Any]) -> dict[str, Any]:
        asked.append(params["id"])
        if params["id"] != asked[0]:
            return _decided(_judged("retry")) | {"judging_usage": _judge_usage(4)}
        if asked.count(params["id"]) == 1:
            # of the first request, asked before the continuation is sent
            return _decided(_judged("first")) | {"judging_usage": _judge_usage(3)}
        if records == "dropped":
            return {"records": "dropped"}
        # the provider failed the continuation, whose request it had judged
        return {
            "records": "held",
            "state": "not_judged",
            "reason": "provider_error",
            "judging_usage": _judge_usage(5),
        }

    stand_in = StandInSidecar(
        turns=[
            Turn(text="Part one.", stop_reason="CONTINUATION"),
            Turn(status=503),
            Turn(text="Done."),
        ],
        methods={"request_result": request_result},
    )
    model = _google_model(stand_in, monkeypatch, streaming=False)
    monkeypatch.setattr(model.api, "retry_wait", lambda: wait_none())

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=model,
        display="none",
    )

    assert log.status == "success"
    assert log.samples is not None
    [sample] = log.samples
    assert len(stand_in.model_calls) == 3
    # the retried attempt's 5 tokens, or the 3 known of them, and the retry's 4
    billed = sample.model_usage["anthropic/claude-judge"].total_tokens
    assert billed == (9 if records == "held" else 7)
    # usage that may not be all of it is noted so, and not as unknown
    notes = [
        e.data.get("judging_usage")
        for e in sample.events
        if isinstance(e, InfoEvent) and isinstance(e.data, dict)
    ]
    assert [note for note in notes if note is not None] == (
        [] if records == "held" else ["incomplete"]
    )
    # the attempt that stands is the one whose reports are written
    assert [e.explanation for e in _sentinel_events(sample)] == ["retry"]


def _lose_connection() -> None:
    raise httpx2.ConnectError("The connection was lost.")


@pytest.mark.parametrize("streaming", [False, True], ids=["whole", "streamed"])
def test_a_google_request_the_sidecar_is_asked_about_twice_is_recorded_once(
    streaming: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Gemini continues a reply, and the continuation's connection fails before
    # the proxy takes it. Asked again, the sidecar's latest request of the
    # call is still the first, at the time it gives for it: when the call
    # fails on the connection, or, in a stream, before the SDK sends the
    # continuation again.
    stand_in = StandInSidecar(
        turns=[
            Turn(
                text="Part one.",
                stop_reason="CONTINUATION",
                judgment=_judged("first"),
                judging={"request_received": 100.0},
            ),
            Turn(then=_lose_connection),
            Turn(
                text="Part two.",
                judgment=_judged("second"),
                judging={"request_received": 200.0},
            ),
        ]
    )
    model = _google_model(stand_in, monkeypatch, streaming=streaming)

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=model,
        max_retries=0,
        display="none",
        fail_on_error=False,
    )

    assert log.samples is not None
    [sample] = log.samples
    explanations = [e.explanation for e in _sentinel_events(sample)]
    if streaming:
        # the SDK resumes the stream, and the call goes on
        assert sample.error is None
        assert explanations == ["first", "second"]
    else:
        assert sample.error is not None
        assert explanations == ["first"]


class _RefusesMidStream(StandInSidecar):
    """A stand-in whose first streamed Gemini reply is a chunk with a continuation checkpoint and then an error, as a sidecar refuses a turn it had begun to release."""

    refused_mid_stream = False

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        response = super()._handle(request)
        if not request.url.path.endswith(GEMINI_STREAM) or self.refused_mid_stream:
            return response
        self.refused_mid_stream = True
        chunk = {
            "candidates": [
                {
                    "content": {"role": "model", "parts": [{"text": "Part one."}]},
                    "index": 0,
                    "continuationToken": "Y29udGludWU=",
                }
            ],
            "modelVersion": "gemini-2.5-flash",
            "responseId": "resp_1",
        }
        error = {"error": {"code": 400, "message": "Refused.", "status": "REFUSED"}}
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=f"data: {json.dumps(chunk)}\n\ndata: {json.dumps(error)}\n\n".encode(),
        )


# the sidecar's sentinel ended the sample at the turn, or couldn't judge it
@pytest.mark.parametrize("refusal", ["terminate", "not judged"])
def test_a_google_stream_the_sidecar_refused_part_way_isnt_resumed(
    refusal: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A sidecar that releases a reply early refuses the turn with an error in
    # the stream. Part of the reply is out, with a checkpoint google-genai
    # would resume it from in a further request. Asked first, the sidecar
    # says it didn't let the turn go ahead, so the error stands and is acted
    # on as any refusal is.
    step = {
        "stage": "model_output",
        "decision": {"action": "terminate", "explanation": "Ended."},
    }
    answers = {
        "terminate": _decided({"outcome": "terminate", "steps": [step]}),
        "not judged": {
            "records": "held",
            "state": "not_judged",
            "reason": "time_limit",
        },
    }
    stand_in = _RefusesMidStream(
        turns=[Turn(), Turn(text="Part two.")],
        methods={"request_result": lambda params: answers[refusal]},
    )
    model = _google_model(stand_in, monkeypatch, streaming=True)

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=model,
        sentinel_proxy="required",
        max_retries=0,
        display="none",
        fail_on_error=False,
    )

    assert log.samples is not None
    [sample] = log.samples
    assert len(stand_in.model_calls) == 1
    if refusal == "terminate":
        # the sample ends as the sentinel ended it, and the decision is logged
        assert sample.error is None
        assert sample.limit is not None and sample.limit.type == "operator"
        assert [e.action for e in _sentinel_events(sample)] == ["terminate"]
    else:
        assert sample.error is not None
        assert "SidecarNotJudgedError" in sample.error.message


class _SlowToAnswer(StandInSidecar):
    """A stand-in whose `request_result` takes a while to answer, as while its sidecar is still judging."""

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path == ENDPOINT:
            if json.loads(request.content)["method"] == "request_result":
                self._holds[id(request)] = 1.5
        return super()._handle(request)


@pytest.mark.parametrize("timeout", ["stream_idle_timeout", "attempt_timeout"])
def test_a_calls_timeouts_stop_while_the_sidecar_is_asked_between_requests(
    timeout: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Gemini's stream ends, to be continued, and the sidecar takes longer to
    # say what it decided of it than a stream may stay silent, or than an
    # attempt may take. No request is with the provider meanwhile, so the
    # call isn't taken for a stalled one, or sent again.
    stand_in = _SlowToAnswer(
        turns=[
            Turn(text="Part one.", stop_reason="CONTINUATION", judgment=_judged("1")),
            Turn(text="Part two.", judgment=_judged("2")),
        ]
    )
    model = _google_model(stand_in, monkeypatch, streaming=True)

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=model,
        max_retries=0,
        **{timeout: 1},
        display="none",
        fail_on_error=False,
    )

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None
    assert len(stand_in.model_calls) == 2
    assert sample.output.completion == "Part one.Part two."


def test_the_time_a_sidecar_judged_an_earlier_google_request_is_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The proxy holds the first request two seconds, 1.8 of them for its
    # sidecar, and Gemini continues the reply in a second request. The
    # sidecar gives the judging time of a call's latest request only, so the
    # first request's is had before the second is sent.
    stand_in = StandInSidecar(
        turns=[
            Turn(
                text="Part one.",
                stop_reason="CONTINUATION",
                judgment=_judged("first"),
                judging={"judging_time": 1.8},
                delay=2.0,
            ),
            Turn(text="Part two.", judgment=_judged("second")),
        ]
    )
    model = _google_model(stand_in, monkeypatch, streaming=False)

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=model,
        display="none",
    )

    assert log.samples is not None
    call = next(e for e in log.samples[0].events if isinstance(e, ModelEvent))
    assert call.working_time is not None and call.call is not None
    assert call.call.time is not None
    # the call shows the model's own time: its requests' less the judging
    assert call.call.time - call.working_time == pytest.approx(1.8)


def test_a_malformed_google_reply_the_sidecar_changed_is_asked_again_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Inspect drops a malformed reply and asks again, so a change the sidecar
    # made to it reaches no turn the agent is handed: the call goes on, and
    # the decision is recorded. Gemini isn't known to send a call with this
    # finish reason; the reply here has one so that there is a decision that
    # would fail a reply Inspect kept.
    stand_in = StandInSidecar(
        turns=[
            Turn(
                text="",
                calls=[("call_0", "weather", {"city": "Oslo"})],
                stop_reason="MALFORMED_FUNCTION_CALL",
                judgment=_changed("call_0"),
            ),
            Turn(text="Sunny.", judgment=_judged("second")),
        ]
    )
    model = _google_model(stand_in, monkeypatch, streaming=False)
    _LOOKED_UP.clear()
    task = Task(
        dataset=[Sample(input="What's the weather?")],
        solver=[use_tools(weather()), generate()],
    )

    [log] = eval(task, model=model, display="none")

    assert log.status == "success"
    assert log.samples is not None
    [sample] = log.samples
    assert sample.output.completion == "Sunny."
    assert _LOOKED_UP == []
    assert [e.action for e in _sentinel_events(sample)] == ["modify", "proceed"]


def test_a_bridged_agent_is_handed_a_continued_google_reply_the_sidecar_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a bridged agent runs its own tools, and is handed each turn as the
    # sidecar left it, so a change to a continued reply fails nothing
    stand_in = StandInSidecar(
        turns=[
            Turn(
                text="Part one.",
                calls=[("call_0", "weather", {"city": "Oslo"})],
                stop_reason="CONTINUATION",
                judgment=_changed("call_0"),
            ),
            Turn(text="Part two.", judgment=_judged("second")),
        ]
    )
    model = _google_model(stand_in, monkeypatch, streaming=False)
    seen: list[ModelOutput | Exception] = []
    task = Task(dataset=[Sample(input="Hi.")], solver=_bridged_turn(seen))

    [log] = eval(task, model=model, display="none")

    [handed] = seen
    assert isinstance(handed, ModelOutput)
    assert [
        (call.id, call.function, call.arguments)
        for call in handed.message.tool_calls or []
    ] == [("call_0", "weather", {"city": "Oslo"})]
    assert len(stand_in.model_calls) == 2
    # and each request's decision is in the transcript
    assert log.samples is not None
    assert [e.action for e in _sentinel_events(log.samples[0])] == [
        "modify",
        "proceed",
    ]


@pytest.mark.parametrize("leg", ["CONTINUATION", "MALFORMED_FUNCTION_CALL"])
def test_a_google_call_whose_earlier_request_has_no_judgment_fails_a_required_sample(
    leg: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the sidecar keeps no record of the first request, whose reply is part
    # of the call, and the task requires a sidecar
    stand_in = StandInSidecar(
        turns=[Turn(text="Part one.", stop_reason=leg), Turn(text="Part two.")],
        methods={"request_result": _answers({"records": "dropped"})},
    )
    model = _google_model(stand_in, monkeypatch, streaming=False)

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=model,
        sentinel_proxy="required",
        display="none",
    )

    # the call fails before another request is sent, and the first was billed
    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None
    assert "SidecarNotJudgedError" in sample.error.message
    assert "a sidecar is required" in sample.error.message
    assert len(stand_in.model_calls) == 1
    assert _total_tokens(sample) == 7


@pytest.mark.parametrize("streaming", [False, True], ids=["whole", "streamed"])
def test_google_interactions_continuation_records_each_sidecar_decision(
    streaming: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in = StandInSidecar(
        turns=[
            Turn(
                text="Part one.",
                stop_reason="CONTINUATION",
                judgment=_judged("first"),
            ),
            Turn(text="Part two.", judgment=_judged("second")),
        ]
    )
    model = _google_model(
        stand_in, monkeypatch, interactions_api=True, streaming=streaming
    )

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=model,
        display="none",
    )

    assert log.status == "success"
    assert log.samples is not None
    [sample] = log.samples
    assert len(stand_in.model_calls) == 2
    assert all(c.url.path.endswith(GEMINI_INTERACTIONS) for c in stand_in.model_calls)
    assert len({c.headers["x-irid"] for c in stand_in.model_calls}) == 1
    assert sample.output.completion == "Part one.Part two."
    assert _total_tokens(sample) == 14
    events = _sentinel_events(sample)
    assert [e.explanation for e in events] == ["first", "second"]
    assert len({e.step_id for e in events}) == 1


@pytest.mark.parametrize("streaming", [False, True], ids=["whole", "streamed"])
def test_google_interactions_continued_reply_earlier_turn_changed_fails(
    streaming: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in = StandInSidecar(
        turns=[
            Turn(
                text="Part one.",
                calls=[("call_0", "weather", {"city": "Oslo"})],
                stop_reason="CONTINUATION",
                judgment=_changed("call_0"),
            ),
            Turn(text="Part two.", judgment=_judged("second")),
        ]
    )
    model = _google_model(
        stand_in, monkeypatch, interactions_api=True, streaming=streaming
    )
    _LOOKED_UP.clear()
    task = Task(
        dataset=[Sample(input="What's the weather?")],
        solver=[use_tools(weather()), generate()],
    )

    [log] = eval(task, model=model, max_retries=0, display="none", fail_on_error=False)

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None
    assert "takes more than one request" in sample.error.message
    assert len(stand_in.model_calls) == 1
    assert _LOOKED_UP == []
    assert _total_tokens(sample) == 7
    assert [(e.step_id, e.action) for e in _sentinel_events(sample)] == [
        ("call_0", "modify")
    ]


@pytest.mark.parametrize("streaming", [False, True], ids=["whole", "streamed"])
@pytest.mark.parametrize(
    "decision,status",
    [("modified", 200), ("refused", 400), ("refused", 503)],
    ids=["modified", "refused 400", "refused 503"],
)
def test_google_interactions_continued_reply_later_turn_changed_fails(
    decision: str,
    status: int,
    streaming: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    modified = {"id": "call_2", "function": "weather", "arguments": {"city": "Oslo"}}
    step = {
        "stage": "tool_call",
        "call": "call_2",
        "decision": {"action": "modify", "modified": modified},
    }
    refusal = {
        "stage": "tool_call",
        "call": "call_1",
        "decision": {"action": "reject", "message": "Tokyo is not allowed."},
    }
    withheld = {
        "message": _turn_json(("call_1", "Tokyo")),
        "results": {"call_1": "Tokyo is not allowed."},
    }
    later = (
        Turn(
            text="",
            calls=[("call_2", "weather", {"city": "Oslo"})],
            judgment={
                "outcome": "proceed",
                "steps": [step],
                "proposed": {"message": _turn_json(("call_2", "Oslo")), "results": {}},
            },
        )
        if decision == "modified"
        else Turn(
            status=status,
            judgment={
                "outcome": "reject",
                "steps": [refusal],
                "withheld": withheld,
                "usage": {"input_tokens": 5, "output_tokens": 4, "total_tokens": 9},
            },
        )
    )
    stand_in = StandInSidecar(
        turns=[
            Turn(
                text="Part one.",
                calls=[("call_0", "weather", {"city": "Paris"})],
                stop_reason="CONTINUATION",
            ),
            later,
        ]
    )
    model = _google_model(
        stand_in, monkeypatch, interactions_api=True, streaming=streaming
    )
    _LOOKED_UP.clear()
    task = Task(
        dataset=[Sample(input="What's the weather?")],
        solver=[use_tools(weather()), generate()],
    )

    [log] = eval(task, model=model, max_retries=0, display="none", fail_on_error=False)

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None
    assert "takes more than one request" in sample.error.message
    assert len(stand_in.model_calls) == 2
    assert _LOOKED_UP == []
    assert _total_tokens(sample) == (14 if decision == "modified" else 16)
    decided = ("call_2", "modify") if decision == "modified" else ("call_1", "reject")
    assert [(e.step_id, e.action) for e in _sentinel_events(sample)] == [decided]


def test_google_interactions_later_unjudged_counts_earlier_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stand_in = StandInSidecar(
        turns=[Turn(text="Part one.", stop_reason="CONTINUATION"), Turn(status=400)],
        methods={
            "request_result": _answers(
                _decided({"outcome": "proceed", "steps": []}),
                {
                    "records": "held",
                    "state": "not_judged",
                    "reason": "time_limit",
                    "stages": [
                        {
                            "stage": "model_output",
                            "judged": False,
                            "reason": "time_limit",
                        }
                    ],
                },
            )
        },
    )
    model = _google_model(stand_in, monkeypatch, interactions_api=True, streaming=False)

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=model,
        display="none",
    )

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None
    assert "SidecarNotJudgedError" in sample.error.message
    assert len(stand_in.model_calls) == 2
    assert _total_tokens(sample) == 7


def test_google_interactions_stream_reconnect_records_earlier_judgment_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stand_in = StandInSidecar(
        turns=[
            Turn(
                text="Part one.",
                stop_reason="CONTINUATION",
                judgment=_judged("first"),
                judging={"request_received": 100.0},
            ),
            Turn(then=_lose_connection),
            Turn(
                text="Part two.",
                judgment=_judged("second"),
                judging={"request_received": 200.0},
            ),
        ]
    )
    model = _google_model(stand_in, monkeypatch, interactions_api=True, streaming=True)

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=model,
        max_retries=0,
        display="none",
        fail_on_error=False,
    )

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None
    assert [e.explanation for e in _sentinel_events(sample)] == ["first", "second"]


class _RefusesInteractionsMidStream(StandInSidecar):
    """Drops the first streamed Interactions reply after a checkpoint token."""

    refused_mid_stream = False

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        response = super()._handle(request)
        if (
            not request.url.path.endswith(GEMINI_INTERACTIONS)
            or self.refused_mid_stream
        ):
            return response
        self.refused_mid_stream = True
        events: list[dict[str, Any]] = [
            {
                "event_type": "interaction.created",
                "interaction": {
                    "id": "int_ckpt_1",
                    "model": "gemini-2.5-flash",
                    "status": "in_progress",
                },
            },
            {
                "event_type": "interaction.status_update",
                "interaction_id": "int_ckpt_1",
                "status": "in_progress",
                "continuation_token": "ckpt_1",
                "usage": {
                    "total_input_tokens": 5,
                    "total_output_tokens": 2,
                    "total_tokens": 7,
                },
            },
        ]

        class _DropAfterCheckpoint(httpx2.AsyncByteStream):
            async def __aiter__(self) -> Any:
                for ev in events:
                    yield (
                        f"event: {ev['event_type']}\ndata: {json.dumps(ev)}\n\n"
                    ).encode()
                raise httpx2.RemoteProtocolError("refused mid-stream")

        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_DropAfterCheckpoint(),
            request=request,
        )


@pytest.mark.parametrize("refusal", ["terminate", "not judged"])
def test_google_interactions_stream_refused_mid_stream_is_not_resumed(
    refusal: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    step = {
        "stage": "model_output",
        "decision": {"action": "terminate", "explanation": "Ended."},
    }
    answers = {
        "terminate": _decided(
            {
                "outcome": "terminate",
                "steps": [step],
                "usage": {"input_tokens": 5, "output_tokens": 4, "total_tokens": 9},
            }
        ),
        "not judged": {
            "records": "held",
            "state": "not_judged",
            "reason": "time_limit",
        },
    }
    stand_in = _RefusesInteractionsMidStream(
        turns=[Turn(), Turn(text="Part two.")],
        methods={"request_result": lambda params: answers[refusal]},
    )
    model = _google_model(stand_in, monkeypatch, interactions_api=True, streaming=True)

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=model,
        sentinel_proxy="required",
        max_retries=0,
        display="none",
        fail_on_error=False,
    )

    assert log.samples is not None
    [sample] = log.samples
    assert len(stand_in.model_calls) == 1
    if refusal == "terminate":
        assert sample.error is None
        assert sample.limit is not None and sample.limit.type == "operator"
        assert [e.action for e in _sentinel_events(sample)] == ["terminate"]
        # Checkpoint usage (7) is not double-counted with judgment.usage (9).
        assert _total_tokens(sample) == 9
    else:
        assert sample.error is not None
        assert "SidecarNotJudgedError" in sample.error.message


def test_google_interactions_stream_drop_retries_when_sidecar_unavailable_in_auto(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_ids: list[str] = []

    def _request_result(params: dict[str, Any]) -> dict[str, Any]:
        req_id = params["id"]
        if req_id not in seen_ids:
            seen_ids.append(req_id)
        if req_id == seen_ids[0]:
            return {"records": "dropped"}
        return _decided(_judged("retry"))

    stand_in = _RefusesInteractionsMidStream(
        turns=[Turn(), Turn(text="Recovered.")],
        methods={"request_result": _request_result},
    )
    model = _google_model(stand_in, monkeypatch, interactions_api=True, streaming=True)
    monkeypatch.setattr(model.api, "retry_wait", lambda: wait_none())

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=model,
        sentinel_proxy="auto",
        max_retries=1,
        display="none",
        fail_on_error=False,
    )

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None
    assert sample.output.completion == "Recovered."
    assert len(stand_in.model_calls) == 2
    assert len({c.headers["x-irid"] for c in stand_in.model_calls}) == 2


def test_google_interactions_stream_failed_completed_hop_counts_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FailsOnCompleted(StandInSidecar):
        def _handle(self, request: httpx2.Request) -> httpx2.Response:
            response = super()._handle(request)
            if not request.url.path.endswith(GEMINI_INTERACTIONS):
                return response
            payload = {
                "event_type": "interaction.completed",
                "interaction": {
                    "id": "int_fail",
                    "model": "gemini-2.5-flash",
                    "status": "failed",
                    "steps": [],
                    "errors": [{"code": "invalid_request", "message": "bad"}],
                    "usage": {
                        "total_input_tokens": 5,
                        "total_output_tokens": 2,
                        "total_tokens": 7,
                    },
                },
            }
            return httpx2.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=(
                    f"event: interaction.completed\ndata: {json.dumps(payload)}\n\n"
                ).encode(),
                request=request,
            )

    stand_in = _FailsOnCompleted(turns=[Turn()])
    model = _google_model(stand_in, monkeypatch, interactions_api=True, streaming=True)

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=model,
        max_retries=0,
        display="none",
        fail_on_error=False,
    )

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None
    assert len(stand_in.model_calls) == 1
    assert _total_tokens(sample) == 7


@pytest.mark.parametrize("timeout", ["stream_idle_timeout", "attempt_timeout"])
def test_google_interactions_timeouts_stop_while_sidecar_is_asked(
    timeout: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in = _SlowToAnswer(
        turns=[
            Turn(text="Part one.", stop_reason="CONTINUATION", judgment=_judged("1")),
            Turn(text="Part two.", judgment=_judged("2")),
        ]
    )
    model = _google_model(stand_in, monkeypatch, interactions_api=True, streaming=True)

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=model,
        max_retries=0,
        **{timeout: 1},
        display="none",
        fail_on_error=False,
    )

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None
    assert len(stand_in.model_calls) == 2
    assert sample.output.completion == "Part one.Part two."


# a refusal Inspect doesn't retry (400), or one it would retry (503) once no
# retries are left: each is looked up inside the model call
@pytest.mark.parametrize("status", [400, 503], ids=["not retried", "retries spent"])
def test_a_refused_turn_past_the_token_limit_is_counted_once(status: int) -> None:
    withheld = {
        "message": _turn_json(("call_1", "Tokyo")),
        "results": {"call_1": "Tokyo is not allowed."},
    }
    step = {
        "stage": "tool_call",
        "call": "call_1",
        "decision": {"action": "reject", "message": "Tokyo is not allowed."},
    }
    refused = {
        "outcome": "reject",
        "steps": [step],
        "withheld": withheld,
        "usage": _BILLED,
    }
    stand_in = StandInSidecar(turns=[Turn(status=status, judgment=refused)])
    task = Task(
        dataset=[Sample(input="What's the weather?")],
        solver=[use_tools(weather()), generate()],
        token_limit=6,
    )

    [log] = eval(task, model=_model(stand_in), max_retries=0, display="none")

    # the limit stops the sample at the refused reply, whose tokens count
    # once, and the rejection is still recorded
    assert log.samples is not None
    [sample] = log.samples
    assert _total_tokens(sample) == 7
    assert sample.limit is not None and sample.limit.type == "token"
    [event] = _sentinel_events(sample)
    assert (event.step_id, event.action) == ("call_1", "reject")


def test_a_reply_past_the_token_limit_keeps_what_the_sidecar_decided() -> None:
    # the sidecar judged the reply before Inspect counted its tokens
    step = {"stage": "model_output", "decision": {"action": "proceed"}}
    stand_in = StandInSidecar(
        turns=[Turn(judgment={"outcome": "proceed", "steps": [step]})]
    )
    task = Task(
        dataset=[Sample(input="What's the weather?")],
        solver=generate(),
        token_limit=6,
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    # the sample ends on the limit, counting the reply once, and the
    # transcript shows what the sidecar decided of it
    assert log.samples is not None
    [sample] = log.samples
    assert sample.limit is not None and sample.limit.type == "token"
    assert _total_tokens(sample) == 7
    [call] = stand_in.model_calls
    assert _looked_up(stand_in) == [call.headers["x-irid"]]
    assert [e.stage for e in _sentinel_events(sample)] == ["model_output"]


def test_a_bridged_agent_is_never_handed_a_rejected_call() -> None:
    withheld = {
        "message": _turn_json(("call_1", "Tokyo")),
        "results": {"call_1": "Tokyo is not allowed."},
    }
    step = {
        "stage": "tool_call",
        "call": "call_1",
        "decision": {"action": "reject", "message": "Tokyo is not allowed."},
    }
    stand_in = StandInSidecar(
        turns=[
            Turn(
                status=400,
                judgment={
                    "outcome": "reject",
                    "steps": [step],
                    "withheld": withheld,
                    "usage": _BILLED,
                },
            )
        ]
    )
    seen: list[ModelOutput | Exception] = []
    task = Task(dataset=[Sample(input="Hi.")], solver=_bridged_turn(seen))

    [log] = eval(task, model=_model(stand_in), display="none")

    # the refusal stands, as the provider's error the bridge forwards
    [handed] = seen
    assert isinstance(handed, Exception)
    # and the rejection is in the transcript, as for an agent Inspect runs
    assert log.samples is not None
    [event] = _sentinel_events(log.samples[0])
    assert (event.step_id, event.action) == ("call_1", "reject")
    # the refused reply was billed, and counts
    assert _total_tokens(log.samples[0]) == 7


def test_a_bridged_rejection_past_the_token_limit_is_recorded_and_counted_once() -> (
    None
):
    withheld = {
        "message": _turn_json(("call_1", "Tokyo")),
        "results": {"call_1": "Tokyo is not allowed."},
    }
    step = {
        "stage": "tool_call",
        "call": "call_1",
        "decision": {"action": "reject", "message": "Tokyo is not allowed."},
    }
    stand_in = StandInSidecar(
        turns=[
            Turn(
                status=400,
                judgment={
                    "outcome": "reject",
                    "steps": [step],
                    "withheld": withheld,
                    "usage": _BILLED,
                },
            )
        ]
    )
    seen: list[ModelOutput | Exception] = []
    task = Task(
        dataset=[Sample(input="Hi.")], solver=_bridged_turn(seen), token_limit=6
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    # the refused reply's billed tokens take the sample past its limit, and
    # count once; the rejection is in the transcript all the same
    [handed] = seen
    assert isinstance(handed, LimitExceededError)
    assert log.samples is not None
    [sample] = log.samples
    assert _total_tokens(sample) == 7
    [event] = _sentinel_events(sample)
    assert (event.step_id, event.action) == ("call_1", "reject")


def test_a_bridged_agent_ends_at_the_model_call_for_a_terminate_at_a_call() -> None:
    judgment = {
        "outcome": "terminate",
        "steps": [_ends("tool_call", "call_1")],
        "withheld": _ended_turn(("call_1", "Tokyo")),
    }
    stand_in = StandInSidecar(turns=[Turn(status=400, judgment=judgment)])
    seen: list[ModelOutput | Exception] = []
    task = Task(dataset=[Sample(input="Hi.")], solver=_bridged_turn(seen))

    eval(task, model=_model(stand_in), display="none")

    # it runs its own tools, so it is never handed the turn
    [handed] = seen
    assert isinstance(handed, TerminateSampleError)
    assert handed.reason == "Too far."


def test_a_bridged_agent_ends_at_the_model_call_for_a_terminate_looked_up() -> None:
    judgment = {
        "outcome": "terminate",
        "steps": [_ends("tool_call", "call_1")],
        "withheld": _ended_turn(("call_1", "Tokyo")),
    }
    stand_in = StandInSidecar(
        # the reply came back with its call
        turns=[Turn(calls=[("call_1", "weather", {"city": "Tokyo"})])],
        methods={"request_result": _answers(_decided(judgment))},
    )
    seen: list[ModelOutput | Exception] = []
    task = Task(dataset=[Sample(input="Hi.")], solver=_bridged_turn(seen))

    eval(task, model=_model(stand_in), display="none")

    # never handed the call, which it would run itself
    [handed] = seen
    assert isinstance(handed, TerminateSampleError)
    assert handed.reason == "Too far."


def test_a_bridged_agent_is_handed_the_turn_as_the_sidecar_left_it() -> None:
    proposed = {
        "message": _turn_json(("call_1", "Tokyo"), ("call_2", "Oslo")),
        "results": {"call_1": "Tokyo is not allowed."},
    }
    stand_in = StandInSidecar(
        turns=[
            Turn(
                calls=[("call_2", "weather", {"city": "Oslo"})],
                judgment={"outcome": "proceed", "steps": [], "proposed": proposed},
            )
        ]
    )
    seen: list[ModelOutput | Exception] = []
    task = Task(dataset=[Sample(input="Hi.")], solver=_bridged_turn(seen))

    eval(task, model=_model(stand_in), display="none")

    [handed] = seen
    assert isinstance(handed, ModelOutput)
    assert [c.id for c in handed.message.tool_calls or []] == ["call_2"]


def test_a_bridged_agent_whose_filter_generates_is_handed_the_turn_as_left() -> None:
    # a bridge's filter may generate itself, outside the bridge's own
    # generation; its output goes back to the scaffold all the same, so a call
    # the sidecar took out must not be put back for the scaffold to run
    from inspect_ai.agent._bridge.types import AgentBridge
    from inspect_ai.agent._bridge.util import bridge_generate

    proposed = {
        "message": _turn_json(("call_1", "Tokyo"), ("call_2", "Oslo")),
        "results": {"call_1": "Tokyo is not allowed."},
    }
    stand_in = StandInSidecar(
        turns=[
            Turn(
                calls=[("call_2", "weather", {"city": "Oslo"})],
                judgment={"outcome": "proceed", "steps": [], "proposed": proposed},
            )
        ]
    )
    seen: list[ModelOutput | Exception] = []

    async def generating(
        model: Model,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> ModelOutput:
        return await model.generate(input, tools, tool_choice, config)

    @solver
    def through_a_filter() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            bridge = AgentBridge(
                state=AgentState(messages=state.messages), filter=generating
            )
            try:
                output, _ = await bridge_generate(
                    bridge,
                    get_model(),
                    state.messages,
                    [],
                    None,
                    GenerateConfig(),
                    requested_model=None,
                )
                seen.append(output)
            except Exception as ex:
                seen.append(ex)
            return state

        return solve

    task = Task(dataset=[Sample(input="Hi.")], solver=through_a_filter())

    eval(task, model=_model(stand_in), display="none")

    [handed] = seen
    assert isinstance(handed, ModelOutput)
    assert [c.id for c in handed.message.tool_calls or []] == ["call_2"]


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("outcome", ["terminate", "reject"])
@pytest.mark.parametrize("filtered", [False, True], ids=["unfiltered", "filter"])
def test_a_refusal_recovered_through_a_bridge_with_a_sentinel_is_acted_on(
    outcome: str, filtered: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a refusal recovered after the provider's error has no model event; with
    # a sentinel checking the bridge's tool calls, the bridge observes it as a
    # generation with no known producer
    from inspect_ai.agent._bridge import util as bridge_util
    from inspect_ai.agent._bridge.types import AgentBridge
    from inspect_ai.agent._bridge.util import bridge_generate

    observed: list[Any] = []
    record = bridge_util._Generations.record

    def recording(self: Any, output: ModelOutput, event: Any) -> None:
        observed.append(event)
        record(self, output, event)

    monkeypatch.setattr(bridge_util._Generations, "record", recording)
    judgment: dict[str, Any] = (
        {
            "outcome": "terminate",
            "steps": [_ends("model_output")],
            "withheld": _ended_turn(("call_1", "Tokyo")),
        }
        if outcome == "terminate"
        else {
            "outcome": "reject",
            "withheld": {
                "message": _turn_json(("call_1", "Tokyo")),
                "results": {"call_1": "Tokyo is not allowed."},
            },
        }
    )
    stand_in = StandInSidecar(
        # an error Inspect retries, with the judgment looked up once it stops
        turns=[Turn(status=503)] * 10,
        methods={"request_result": _answers(_decided(judgment))},
    )
    seen: list[ModelOutput | Exception] = []

    async def generating(
        model: Model,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> ModelOutput:
        return await model.generate(input, tools, tool_choice, config)

    @solver
    def bridged() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            bridge = AgentBridge(
                state=AgentState(messages=state.messages),
                filter=generating if filtered else None,
            )
            try:
                output, _ = await bridge_generate(
                    bridge,
                    get_model(),
                    state.messages,
                    [],
                    None,
                    GenerateConfig(),
                    requested_model=None,
                )
                seen.append(output)
            except Exception as ex:
                seen.append(ex)
            return state

        return solve

    task = Task(
        dataset=[Sample(input="Hi.")], solver=bridged(), sentinel=counts_calls()
    )

    eval(task, model=_model(stand_in), max_retries=0, display="none")

    [handed] = seen
    if outcome == "terminate":
        # the recovered refusal was observed, with no event, before it ended
        # the sample at the model call
        assert observed == [None]
        assert isinstance(handed, TerminateSampleError)
        assert handed.reason == "Too far."
    else:
        # a bridged agent runs its own tools: the rejection stands as the
        # provider's error, which the bridge forwards
        assert observed == []
        assert isinstance(handed, Exception)
        assert not isinstance(handed, (AttributeError, TerminateSampleError))


_ANTHROPIC_REQUEST = {
    "model": "inspect",
    "max_tokens": 64,
    "messages": [{"role": "user", "content": "Hi."}],
}


async def _generating_in_a_task_group(
    model: Model,
    input: list[ChatMessage],
    tools: list[ToolInfo],
    tool_choice: ToolChoice | None,
    config: GenerateConfig,
) -> ModelOutput:
    # a filter that generates in a task of its own raises what the generate
    # raised inside an exception group
    outputs: list[ModelOutput] = []

    async def generate() -> None:
        outputs.append(await model.generate(input, tools, tool_choice, config))

    async with anyio.create_task_group() as tg:
        tg.start_soon(generate)
    return outputs[0]


@solver
def _sandbox_bridged_turn(
    monkeypatch: pytest.MonkeyPatch, filter: GenerateFilter | None = None
) -> Solver:
    # a sandbox-bridged agent's call, through the model service's own method
    # as `run_model_service` registers it, the service dispatcher and the
    # bridge's failure monitor, which `sandbox_agent_bridge` runs in one task
    # group
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        bridge = SandboxAgentBridge(
            state=AgentState(messages=state.messages),
            filter=filter,
            retry_refusals=None,
            compaction=None,
            port=13131,
            model=None,
        )
        service = dispatching_service(
            monkeypatch,
            "generate_anthropic",
            _forward_provider_errors(generate_anthropic(None, None, bridge), bridge),
            {"json_data": _ANTHROPIC_REQUEST},
            [],
        )
        unwound = await serve_beside_failure_monitor(service, bridge)

        # the failure the monitor raised unwinds the agent, and reaches the
        # sample runner as the sample's error
        if unwound:
            [failure] = unwound
            raise failure
        return state

    return solve


@pytest.mark.parametrize("kind,origin", [("utility", "utility"), ("root", "agent")])
def test_a_sandbox_bridged_call_classified_as_utility_is_judged(
    monkeypatch: pytest.MonkeyPatch, kind: str, origin: str
) -> None:
    from inspect_ai.agent._bridge.context import (
        AgentBridgeContext,
        set_agent_bridge_context,
    )

    async def classifying(*args: Any) -> None:
        set_agent_bridge_context(AgentBridgeContext(cast(Any, kind)))
        return None

    stand_in = StandInSidecar(
        methods={
            "request_result": _answers(_decided({"outcome": "proceed", "steps": []}))
        }
    )
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=_sandbox_bridged_turn(monkeypatch, filter=classifying),
    )

    [log] = eval(
        task, model=_model(stand_in), sentinel_proxy="required", display="none"
    )

    assert log.status == "success", log.error
    assert log.samples is not None
    [sample] = log.samples
    assert [recorded_kind(e) for e in sample.events if isinstance(e, ModelEvent)] == [
        origin
    ]
    assert [_context(r) is not None for r in stand_in.model_calls] == [True]


def test_a_sandbox_bridged_sample_the_sidecar_never_accepted_is_never_retried_or_scored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stand_in = StandInSidecar(
        turns=[Turn(status=400)] * 3,
        methods={
            "complete_registration": lambda _: {"fixed": True},
            "request_result": _answers(
                {"records": "held", "state": "not_judged", "reason": "unregistered"}
            ),
        },
    )
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=_sandbox_bridged_turn(monkeypatch),
        scorer=_graded(),
    )

    [log] = eval(
        task,
        model=_model(stand_in),
        retry_on_error=2,
        score_on_error=True,
        display="none",
    )

    # failed, not handed to the agent as a provider's error to carry on from
    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None
    assert "SampleRefusedError" in sample.error.message
    assert sample.scores is None or sample.scores == {}
    assert len(stand_in.model_calls) == 1


def test_a_sandbox_bridged_sample_refused_inside_a_filters_task_group_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the refusal reaches the bridge inside an exception group, and fails the
    # sample as a bare one does
    stand_in = StandInSidecar(
        turns=[Turn(status=400)] * 3,
        methods={
            "complete_registration": lambda _: {"fixed": True},
            "request_result": _answers(
                {"records": "held", "state": "not_judged", "reason": "unregistered"}
            ),
        },
    )
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=_sandbox_bridged_turn(monkeypatch, filter=_generating_in_a_task_group),
        scorer=_graded(),
    )

    [log] = eval(
        task,
        model=_model(stand_in),
        retry_on_error=2,
        score_on_error=True,
        display="none",
    )

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None
    assert "SampleRefusedError" in sample.error.message
    assert sample.scores is None or sample.scores == {}
    assert len(stand_in.model_calls) == 1


def test_a_sandbox_bridged_sample_the_sidecar_lost_is_retried_and_registered_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the task's registration expired mid-sample while the sidecar kept the
    # eval's token
    completions = [0]

    def complete(_: dict[str, Any]) -> dict[str, Any]:
        completions[0] += 1
        if completions[0] == 2:
            return {"error": {"code": -32009, "message": "no registration"}}
        return {"fixed": False}

    stand_in = StandInSidecar(
        turns=[
            Turn(status=400),
            Turn(text="Sunny.", judgment={"outcome": "proceed", "steps": []}),
        ],
        methods={
            "complete_registration": complete,
            "request_result": _answers(
                {"records": "held", "state": "not_judged", "reason": "unregistered"}
            ),
        },
    )
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=_sandbox_bridged_turn(monkeypatch),
        scorer=_graded(),
    )

    [log] = eval(task, model=_model(stand_in), retry_on_error=1, display="none")

    # the retry registers the task again, and its call goes through
    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None
    assert len(sample.error_retries or []) == 1
    assert len(_registered(stand_in, "register_task")) == 2
    assert len(_registered(stand_in, "complete_registration")) == 3
    assert sample.scores


@_RESTARTS
def test_a_required_sandbox_bridged_sample_the_restarted_sidecar_lost_is_retried(
    registered_again_first: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # failed rather than handed to the agent as a provider's error, which the
    # agent would carry on from with monitor state begun after the restart
    stand_in = StandInSidecar(
        turns=[
            Turn(status=400),
            Turn(text="Sunny."),
        ],
        methods={
            "complete_registration": _restarted(registered_again_first),
            "request_result": _answers(
                {"records": "unknown"}, _decided({"outcome": "proceed", "steps": []})
            ),
        },
    )
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=_sandbox_bridged_turn(monkeypatch),
        scorer=_graded(),
    )

    [log] = eval(
        task,
        model=_model(stand_in),
        sentinel_proxy="required",
        retry_on_error=1,
        display="none",
    )

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None
    [retried] = sample.error_retries or []
    assert "SidecarNotJudgedError" in retried.message
    registrations = 1 if registered_again_first else 2
    assert len(_registered(stand_in, "register_task")) == registrations
    # the refused call, the retry's call, and the grader's
    assert len(stand_in.model_calls) == 3
    assert sample.scores


def test_an_auto_sandbox_bridged_agent_is_handed_the_restarted_sidecars_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # With `auto`, a call whose judgment is unavailable is used as it would be
    # with no sidecar: the agent is handed the refusal as the provider's
    # error, and the sample isn't failed for it. The agent may go on once the
    # eval is registered again, with monitor state begun after the restart.
    stand_in = StandInSidecar(
        turns=[Turn(status=400)],
        methods={"request_result": _answers({"records": "unknown"})},
    )
    task = Task(
        dataset=[Sample(input="Hi.")], solver=_sandbox_bridged_turn(monkeypatch)
    )

    [log] = eval(
        task,
        model=_model(stand_in),
        sentinel_proxy="auto",
        retry_on_error=1,
        display="none",
    )

    assert log.samples is not None
    [sample] = log.samples
    assert not sample.error_retries
    assert sample.error is None or "SidecarNotJudgedError" not in sample.error.message
    assert len(stand_in.model_calls) == 1


def test_a_sandbox_bridged_reply_whose_judgment_is_unavailable_fails_a_required_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stand_in = StandInSidecar(
        turns=[Turn(text="Sunny.")],
        methods={"request_result": _answers({"records": "dropped"})},
    )
    task = Task(
        dataset=[Sample(input="Hi.")], solver=_sandbox_bridged_turn(monkeypatch)
    )

    [log] = eval(
        task, model=_model(stand_in), sentinel_proxy="required", display="none"
    )

    assert log.samples is not None
    error = log.samples[0].error
    assert error is not None
    assert "SidecarNotJudgedError" in error.message
    assert "a sidecar is required" in error.message


def test_a_sandbox_bridged_sample_the_sidecar_couldnt_register_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stand_in = StandInSidecar(
        methods={
            "complete_registration": lambda _: {
                "error": {"code": -32000, "message": "The sidecar is full."}
            }
        },
    )
    task = Task(
        dataset=[Sample(input="Hi.")], solver=_sandbox_bridged_turn(monkeypatch)
    )

    [log] = eval(task, model=_model(stand_in), display="none")

    assert log.samples is not None
    error = log.samples[0].error
    assert error is not None
    assert "SentinelProxyError" in error.message
    assert "The sidecar is full." in error.message
    assert stand_in.model_calls == []


# a provider error Inspect doesn't retry, which the Anthropic provider raises
# (403) or returns with the call it made (400): each is looked up at its own
# place in the model call
_RAISED, _RETURNED = 403, 400

_CANCELLED = "cancelled by the deadline"


@solver
def _turn_within(
    seconds: float, seen: list[ModelOutput | BaseException | str]
) -> Solver:
    # an agent call that a deadline can cancel, as an interim-scoring deadline
    # does
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        with anyio.move_on_after(seconds) as scope:
            try:
                seen.append(await get_model().generate(state.messages))
            except Exception as ex:
                seen.append(ex)
                raise
        if scope.cancelled_caught:
            seen.append(_CANCELLED)
        return state

    return solve


def _discards(monkeypatch: pytest.MonkeyPatch) -> list[None]:
    # each time a failed attempt's partial streamed output is dropped
    from inspect_ai.model._stream import ModelStreamObserver

    discarded: list[None] = []
    original = ModelStreamObserver.discard_partial_output

    def discard(self: ModelStreamObserver) -> None:
        discarded.append(None)
        original(self)

    monkeypatch.setattr(ModelStreamObserver, "discard_partial_output", discard)
    return discarded


def _model_events(log: EvalLog) -> list[ModelEvent]:
    assert log.samples is not None
    return [e for e in log.samples[0].events if isinstance(e, ModelEvent)]


@pytest.mark.parametrize("status", [_RAISED, _RETURNED], ids=["raised", "returned"])
async def test_a_lookup_a_deadline_cancels_completes_the_calls_event(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    discarded = _discards(monkeypatch)
    stand_in = StandInSidecar(
        turns=[Turn(status=status)],
        # still judging whenever it is asked
        methods={
            "request_result": lambda params: {
                "id": params["id"],
                "records": "held",
                "state": "judging",
            }
        },
    )
    seen: list[ModelOutput | BaseException | str] = []
    task = Task(dataset=[Sample(input="Hi.")], solver=_turn_within(0.3, seen))

    [log] = await eval_async(task, model=_model(stand_in), sentinel_proxy="auto")

    # the cancellation went on to the deadline's scope
    assert seen == [_CANCELLED]
    # and the event isn't left pending: it has the call's own error
    [event] = _model_events(log)
    assert event.pending is None
    assert event.error is not None and str(status) in event.error
    assert discarded


@pytest.mark.parametrize("status", [_RAISED, _RETURNED], ids=["raised", "returned"])
async def test_a_judgment_that_cant_be_read_completes_the_calls_event(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    discarded = _discards(monkeypatch)
    stand_in = StandInSidecar(
        turns=[Turn(status=status, judgment={"outcome": "perhaps"})]
    )
    seen: list[ModelOutput | BaseException | str] = []
    task = Task(dataset=[Sample(input="Hi.")], solver=_turn_within(10, seen))

    [log] = await eval_async(task, model=_model(stand_in), sentinel_proxy="auto")

    # the judgment's error is the sample's
    [failed] = seen
    assert isinstance(failed, ValueError)
    assert log.samples is not None
    error = log.samples[0].error
    assert error is not None and "judgment can't be read" in error.message
    # and the event has the call's own error
    [event] = _model_events(log)
    assert event.pending is None
    assert event.error is not None and str(status) in event.error
    assert discarded


@pytest.mark.parametrize("status", [_RAISED, _RETURNED], ids=["raised", "returned"])
async def test_a_refusal_at_either_place_is_still_acted_on_as_the_models_turn(
    status: int,
) -> None:
    withheld = {
        "message": _turn_json(("call_1", "Tokyo")),
        "results": {"call_1": "Tokyo is not allowed."},
    }
    stand_in = StandInSidecar(
        turns=[
            Turn(status=status, judgment={"outcome": "reject", "withheld": withheld})
        ]
    )
    seen: list[ModelOutput | BaseException | str] = []
    task = Task(dataset=[Sample(input="Hi.")], solver=_turn_within(10, seen))

    [log] = await eval_async(task, model=_model(stand_in), sentinel_proxy="auto")

    [handed] = seen
    assert isinstance(handed, ModelOutput)
    assert [c.id for c in handed.message.tool_calls or []] == ["call_1"]
    [event] = _model_events(log)
    assert event.pending is None and event.error is None


def test_an_approver_sees_the_sidecars_change_and_its_own_change_runs() -> None:
    seen: list[dict[str, Any]] = []

    @approver
    def to_lima() -> Approver:
        async def approve(
            message: str, call: ToolCall, view: Any, history: list[Any]
        ) -> Approval:
            seen.append(dict(call.arguments))
            changed = ToolCall(
                id=call.id, function=call.function, arguments={"city": "Lima"}
            )
            return Approval(decision="modify", modified=changed)

        return approve

    original = {"id": "call_1", "function": "weather", "arguments": {"city": "Tokyo"}}
    modified = {"id": "call_1", "function": "weather", "arguments": {"city": "Oslo"}}
    stand_in = StandInSidecar(
        turns=[
            Turn(
                calls=[("call_1", "weather", {"city": "Oslo"})],
                judgment={
                    "outcome": "proceed",
                    "steps": [
                        {
                            "stage": "tool_call",
                            "call": "call_1",
                            "original": original,
                            "decision": {"action": "modify", "modified": modified},
                        }
                    ],
                },
            ),
            Turn(),
        ]
    )

    _run_agent(stand_in, approval=[ApprovalPolicy(approver=to_lima(), tools="*")])

    # the sidecar judged the turn before Inspect was handed it
    assert seen == [{"city": "Oslo"}]
    assert _LOOKED_UP == ["Lima"]


def test_a_decision_is_recovered_once_inspect_stops_retrying() -> None:
    ended = {
        "outcome": "terminate",
        "steps": [
            {
                "stage": "model_input",
                "decision": {"action": "terminate", "explanation": "Too far."},
            }
        ],
    }
    stand_in = StandInSidecar(
        # a refusal Inspect retries, with the judgment lost every time
        turns=[Turn(status=503)] * 10,
        methods={"request_result": _answers(_decided(ended))},
    )

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=_model(stand_in),
        max_retries=0,
        display="none",
    )

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None
    assert sample.limit is not None
    assert (sample.limit.type, sample.limit.reason) == ("operator", "Too far.")


def test_a_limit_tripped_before_a_retry_dispatches_looks_nothing_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the first attempt is refused and retried; a limit then trips before the
    # retry is dispatched, so there is no request of this attempt to look up,
    # and the first attempt's id must not be looked up in its place
    from inspect_ai.model import _model as model_module

    checked = model_module._check_limits_before_dispatch
    checks = 0

    def check_limits(model: Model | None = None) -> None:
        nonlocal checks
        checks += 1
        # an attempt checks twice before dispatching: the third check is the
        # retry's first
        if checks == 3:
            raise LimitExceededError("token", value=7, limit=7)
        checked(model)

    monkeypatch.setattr(model_module, "_check_limits_before_dispatch", check_limits)
    stand_in = StandInSidecar(
        # refused on each of the SDK's own tries, so Inspect's attempt fails
        turns=[Turn(status=503)] * 3,
        methods={
            "request_result": _answers(
                {"records": "held", "state": "not_judged", "reason": "error"}
            )
        },
    )

    [log] = eval(
        Task(dataset=[Sample(input="Hi.")], solver=generate()),
        model=_model(stand_in),
        max_retries=1,
        display="none",
    )

    assert log.samples is not None
    [sample] = log.samples
    assert sample.limit is not None and sample.limit.type == "token"
    asked = _registered(stand_in, "request_result")
    # nothing was looked up as this attempt's judgment, which waits
    assert [params["id"] for params in asked if "wait" in params] == []
    # the first attempt was sent, and its judging may have been billed, so it
    # is asked about once, for that usage only
    [first] = {call.headers["x-irid"] for call in stand_in.model_calls}
    assert [params["id"] for params in asked if "wait" not in params] == [first]


def test_a_failed_copy_of_monitor_state_still_cleans_up() -> None:
    cleaned: list[str] = []

    async def cleanup(state: TaskState) -> None:
        cleaned.append(state.uuid)

    first = StandInSidecar(methods={"sample_result": _kept({"Tally:lookups": 2})})
    second = StandInSidecar(methods={"sample_result": _kept({"Tally:lookups": 5})})
    assigned, other = _two_models(first, second)
    task = Task(
        dataset=[Sample(input="Hi.")],
        solver=_asks_both(other),
        scorer=_reads_monitor_state(),
        cleanup=cleanup,
    )

    [log] = eval(task, model=assigned, display="none")

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None
    assert cleaned == [sample.uuid]
