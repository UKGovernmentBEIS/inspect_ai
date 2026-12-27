import atexit
import os
import secrets
from logging import getLogger
from subprocess import Popen
from typing import Any

import anyio
from openai import APIStatusError, AsyncOpenAI
from tenacity.wait import WaitBaseT, wait_fixed
from typing_extensions import override

from inspect_ai._util.error import PrerequisiteError, pip_dependency_error
from inspect_ai._util.local_server import (
    DEFAULT_RETRY_DELAY,
    configure_devices,
    merge_env_server_args,
    start_local_server,
    terminate_process,
)
from inspect_ai._util.redact import redact_url
from inspect_ai.model._chat_message import ChatMessage
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._model_call import ModelCall
from inspect_ai.model._model_data.model_data import ModelInfo
from inspect_ai.model._model_info import (
    _get_custom_model_info,
    _get_model_info_direct,
    set_model_info,
)
from inspect_ai.model._model_output import ModelOutput
from inspect_ai.tool._tool_choice import ToolChoice
from inspect_ai.tool._tool_info import ToolInfo

from .openai_compatible import OpenAICompatibleAPI

# Environment variable names
# SGLANG_BASE_URL = "SGLANG_BASE_URL"
# SGLANG_API_KEY = "SGLANG_API_KEY"
SGLANG_DEFAULT_SERVER_ARGS = "SGLANG_DEFAULT_SERVER_ARGS"

CONTEXT_WINDOW_TIMEOUT: float = 30.0
"""Timeout for the /v1/models fetch that resolves the served context window."""

CONTEXT_WINDOW_MAX_ATTEMPTS: int = 3
"""Attempts to reach /v1/models before settling for the static catalog."""

_registered_context_windows: dict[str, int] = {}
"""Context windows registered from an SGLang server, keyed by model info name.

set_model_info() records no provenance, so this distinguishes a caller's own
registration (which wins) from one discovered here (which a restarted server
serving a different max_model_len needs to replace). Inspect runs on a single
event-loop thread and single dict reads/writes are atomic, so no threading lock
is needed around this registry.
"""

logger = getLogger(__name__)


class SGLangAPI(OpenAICompatibleAPI):
    """
    Provider for using SGLang models.

    This provider can either:
    1. Connect to an existing SGLang server (if base_url or port is provided)
    2. Start a new SGLang server for the specified model

    Additional server_args:
        timeout (int): Timeout for the server (default: 10 minutes)
        host (str): Host to bind the server to (default: "127.0.0.1")
        device (str): Devices to run the server on. Can be a single device or a list of devices as used in CUDA_VISIBLE_DEVICES. If tp is not provided, the server will use the number of devices as the tensor parallel size.

    Environment variables:
        SGLANG_BASE_URL: Base URL for an existing SGLang server
        SGLANG_API_KEY: API key for the SGLang server
        SGLANG_DEFAULT_SERVER_ARGS: JSON string of default server args, e.g. '{"tp": 4, "context_length": 8192}'
    """

    def __init__(
        self,
        model_name: str,
        base_url: str | None = None,
        port: int | None = None,
        api_key: str | None = None,
        config: GenerateConfig = GenerateConfig(),
        retry_delay: int | None = None,
        **server_args: Any,
    ) -> None:
        # Validate inputs
        if base_url and port:
            raise ValueError("base_url and port cannot both be provided.")
        if port:
            base_url = f"http://localhost:{port}/v1"

        # save retry delay
        self.retry_delay = retry_delay or DEFAULT_RETRY_DELAY

        # Initialize server process and port variables
        self.server_process: Popen[str] | None = None
        self.port: int | None = port
        self.server_args = merge_env_server_args(
            SGLANG_DEFAULT_SERVER_ARGS, server_args, logger
        )

        # the server someone named, by argument, port or environment: a
        # sentinel sidecar is looked for only behind one of those, never
        # behind a server this process starts
        self._named_base_url = base_url or os.environ.get("SGLANG_BASE_URL")
        self._context_window_registered = False
        self._context_window_attempts = 0
        self._context_window_generation = 0
        self._context_window_lock = anyio.Lock()

        self.server_found = True
        try:
            # Try to initialize with existing server
            super().__init__(
                model_name=model_name,
                base_url=base_url,
                api_key=api_key
                or os.environ.get(
                    "SGLANG_API_KEY", "dummy"
                ),  # we get the env var here so we can fallback to a non-none value
                config=config,
                service="SGLang",
                service_base_url=base_url,
            )
            logger.info(
                f"Using existing SGLang server at {redact_url(str(self.base_url))}"
            )
        except PrerequisiteError:
            self.server_found = False

        if not self.server_found:
            logger.warning(
                f"Existing SGLang server not found. Starting new server for {model_name}."
            )

            # Start the server
            base_url, api_key = self._start_server(model_name, api_key=api_key)
            logger.warning(f"SGLang server started at {base_url}")

            # Initialize with new server
            super().__init__(
                model_name=model_name,
                base_url=base_url,
                api_key=api_key,
                config=config,
                service="SGLang",
                service_base_url=base_url,
            )

    @override
    async def proxy_endpoint(self) -> tuple[AsyncOpenAI, str] | None:
        # A server someone named may sit behind a proxy; one this process
        # started never does. The named URL is also the service's own here,
        # so the base class can't tell the two apart.
        if not self._named_base_url or not self.server_found:
            return None
        return self.client, self._named_base_url

    def _start_server(
        self,
        model_path: str,
        api_key: str | None = None,
    ) -> tuple[str, str]:
        """Start a new SGLang server and return the base URL and API key.

        Args:
            model_path: Path to the model to use
            api_key: API key for the server
        Returns:
            tuple[str, str]: The base URL for the server and the API key
        """
        # Verify sglang package is installed since we're starting a server
        try:
            import sglang  # type: ignore  # noqa: F401
        except ImportError:
            raise pip_dependency_error("SGLang Server", ["sglang"])

        # no key was configured: use a random one, not a publicly known default
        api_key = api_key or secrets.token_hex(32)

        # Handle device configuration
        self.server_args, env_vars = configure_devices(
            self.server_args, parallel_size_param="tp"
        )

        timeout = self.server_args.pop("timeout", None)
        host = self.server_args.pop("host", "127.0.0.1")

        # Create server command as a list instead of a string
        cmd = [
            "python", "-m", "sglang.launch_server",
            "--model-path", model_path,
            "--host", host,
            "--api-key", api_key,
            # while the default backend is supposed to be xgrammar, for some reason leaving this
            # unspecified causes the server to fail when using ebnf grammars
            "--grammar-backend", self.server_args.pop("grammar_backend", "xgrammar"),
        ]  # fmt: skip

        base_url, self.server_process, self.port = start_local_server(
            cmd,
            host=host,
            port=None,  # find a free port
            api_key=api_key,
            server_type="SGLang",
            timeout=timeout,
            server_args=self.server_args,
            env=env_vars,
        )

        # Register cleanup function to run when Python exits
        atexit.register(self._cleanup_server)

        return base_url, api_key

    @property
    def server_is_running(self) -> bool:
        """Check if the server is running."""
        if self.server_process is None:
            return False

        # Check if process is still alive
        return self.server_process.poll() is None

    @override
    def connection_key(self) -> str:
        """Scope max_connections per SGLang endpoint.

        Override the OpenAI-compatible default (which keys by api_key) since
        SGLang is a local server: the rate-limit boundary is the endpoint
        URL, not the credential (which defaults to the literal `"inspectai"`
        for all instances). Without this override two SGLang servers on
        different hosts/ports would collapse to one concurrency slot.
        """
        return self.base_url or "sglang"

    @override
    def collapse_user_messages(self) -> bool:
        return True

    @override
    def collapse_assistant_messages(self) -> bool:
        return True

    @override
    def retry_wait(self) -> WaitBaseT | None:
        return wait_fixed(self.retry_delay)

    def _cleanup_server(self) -> None:
        """Cleanup method to terminate server process when Python exits."""
        if self.server_is_running and self.server_process is not None:
            logger.info("Cleaning up SGLang server")
            terminate_process(self.server_process)
            self.server_process, self.port = None, None

    async def aclose(self) -> None:
        """Close the client and terminate the server if we started it."""
        # Close the OpenAI client
        await super().aclose()

        self.close()

    def _reset_context_window_discovery(self) -> None:
        """Let the next ``generate()`` fetch the served context window again.

        Bumping the generation stops a ``/v1/models`` request that is already
        in flight from latching discovery when its response arrives.
        """
        self._context_window_registered = False
        self._context_window_attempts = 0
        self._context_window_generation += 1

    async def _register_context_window(self) -> None:
        """Register the server's ``max_model_len`` (from ``/v1/models``) as the context window.

        Reads ``http_client``, ``base_url``, and ``api_key`` inside the
        discovery lock so waiters queued behind an in-flight probe see rotated
        credentials or a restarted endpoint after ``_reset_context_window_discovery()``.
        """
        if self._context_window_registered:
            return
        async with self._context_window_lock:
            if self._context_window_registered:
                return
            if not self.base_url:
                return
            generation = self._context_window_generation

            headers: dict[str, str] = {}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            try:
                resp = await self.http_client.get(
                    f"{_server_root(self.base_url)}/v1/models",
                    headers=headers,
                    timeout=CONTEXT_WINDOW_TIMEOUT,
                )
            except Exception as ex:
                if generation != self._context_window_generation:
                    return
                # Count attempts only on failure so mid-request cancellation
                # neither consumes retries nor latches discovery.
                self._context_window_attempts += 1
                if self._context_window_attempts >= CONTEXT_WINDOW_MAX_ATTEMPTS:
                    self._context_window_registered = True
                logger.debug(f"Could not reach SGLang /v1/models: {ex}")
                return

            if generation != self._context_window_generation:
                return
            self._context_window_registered = True
            try:
                resp.raise_for_status()
                max_model_len = _server_context_length(
                    resp.json(), self.service_model_name()
                )
                if max_model_len:
                    self._apply_served_context_window(max_model_len)
            except Exception as ex:
                logger.debug(
                    f"Could not read context window from SGLang /v1/models: {ex}"
                )

    def _apply_served_context_window(self, max_model_len: int) -> None:
        """Register ``max_model_len`` via ``set_model_info()`` unless caller overrode it."""
        name = self.input_tokens_name()
        custom = _get_custom_model_info(name)
        if (
            custom is not None
            and _registered_context_windows.get(name) != custom.context_length
        ):
            logger.debug(
                f"SGLang server reports max_model_len={max_model_len} for "
                f"{name}; keeping the context window registered with "
                f"set_model_info()."
            )
            return
        existing = _get_model_info_direct(name)
        previous = existing.context_length if existing is not None else None
        if existing is not None:
            # Rebuild from public fields so any private _input_tokens catalog
            # override does not mask the served max_model_len.
            fields = existing.model_dump()
            fields["context_length"] = max_model_len
            info = ModelInfo(**fields)
        else:
            info = ModelInfo(context_length=max_model_len)
        set_model_info(name, info)
        _registered_context_windows[name] = max_model_len
        if previous is None:
            logger.info(
                f"SGLang server reports max_model_len={max_model_len} for "
                f"{name}; using it as the context window (model not in catalog)."
            )
        elif previous != max_model_len:
            logger.info(
                f"SGLang server reports max_model_len={max_model_len} for "
                f"{name}; using it as the context window (catalog had {previous})."
            )
        else:
            logger.debug(
                f"Registered context window {max_model_len} for {name} "
                f"from SGLang /v1/models."
            )

    @override
    def _apply_api_key_overrides(self) -> None:
        # a server this process started accepts only the key it was launched
        # with, so that key is kept for the server's lifetime
        if self.server_process is None:
            super()._apply_api_key_overrides()

    @override
    async def refresh_credentials(self) -> None:
        """Refresh credentials and allow context-window discovery to run again.

        The reset runs even if the refresh fails or is cancelled, since other
        samples share the updated credentials.
        """
        try:
            await super().refresh_credentials()
        finally:
            self._reset_context_window_discovery()

    def close(self) -> None:
        """
        Terminate the server if we started it.

        Note that this does not close the OpenAI client as we are not in an async context.
        """
        self._cleanup_server()

        # Deregister the atexit handler since we've manually cleaned up
        atexit.unregister(self._cleanup_server)
        # a restarted server may be serving a different max_model_len
        self._reset_context_window_discovery()

    @override
    def completion_params(self, config: GenerateConfig, tools: bool) -> dict[str, Any]:
        params = super().completion_params(config, tools)
        if config.top_k is not None:
            extra_body: dict[str, Any] = dict(params.get("extra_body") or {})
            extra_body.setdefault("top_k", config.top_k)
            params["extra_body"] = extra_body
        return params

    async def generate(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput | tuple[ModelOutput | Exception, ModelCall]:
        await self._register_context_window()

        # check if last message is an assistant message, in this case we want to
        # continue the final message instead of generating a new one
        if input[-1].role == "assistant":
            # Create a copy of the config to avoid modifying the original
            config = config.model_copy()

            # Set these parameters in extra_body
            if config.extra_body is None:
                config.extra_body = {}

            # Only set these values if they're not already present in extra_body
            if (
                "add_generation_prompt" not in config.extra_body
                and "continue_final_message" not in config.extra_body
            ):
                config.extra_body["add_generation_prompt"] = False
                config.extra_body["continue_final_message"] = True

        return await super().generate(input, tools, tool_choice, config)

    @override
    def handle_bad_request(self, ex: APIStatusError) -> ModelOutput | Exception:
        if ex.status_code == 400:
            # Extract message safely
            if isinstance(ex.body, dict) and "message" in ex.body:
                content = str(ex.body.get("message"))
            else:
                content = ex.message

            if "context length" in content:
                return ModelOutput.from_content(
                    self.model_name, content=content, stop_reason="model_length"
                )
        return ex


def _server_root(base_url: str) -> str:
    """Base URL with any trailing ``/v1`` removed."""
    return str(base_url).rstrip("/").removesuffix("/v1")


def _server_context_length(data: Any, model_id: str) -> int | None:
    """Extract ``max_model_len`` from an SGLang ``/v1/models`` response.

    Prefers the entry whose ``id`` matches ``model_id``. If a matched adapter
    entry carries ``parent`` instead of ``max_model_len``, resolves through
    that ``parent`` entry.

    With no match at all, falls back to the sole entry only when the endpoint
    lists exactly one model; when several models are listed the window is
    ambiguous, so returns ``None``. Also returns ``None`` when ``data`` is
    malformed or no positive integer ``max_model_len`` is present.
    """
    entries_raw = data.get("data") if isinstance(data, dict) else None
    entries: list[dict[str, Any]] = (
        [e for e in entries_raw if isinstance(e, dict)]
        if isinstance(entries_raw, list)
        else []
    )

    def window(entry: dict[str, Any] | None) -> int | None:
        max_model_len = entry.get("max_model_len") if entry else None
        if max_model_len is None or isinstance(max_model_len, bool):
            return None
        try:
            value = int(max_model_len)
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    def find(entry_id: Any) -> dict[str, Any] | None:
        return (
            next((e for e in entries if e.get("id") == entry_id), None)
            if entry_id
            else None
        )

    entry = find(model_id)
    if entry is not None:
        return window(entry) or window(find(entry.get("parent")))

    if len(entries) == 1:
        return window(entries[0])

    if entries:
        logger.debug(
            f"SGLang /v1/models lists {len(entries)} models, none matching "
            f"{model_id}; falling back to the static catalog window."
        )
    return None
