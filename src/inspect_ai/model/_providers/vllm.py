import functools
import logging
import os
import socket
from subprocess import Popen
from typing import Any, cast
from urllib.parse import urlparse

import anyio
from openai import APIConnectionError, APIStatusError, AsyncOpenAI
from tenacity.wait import WaitBaseT, wait_fixed
from typing_extensions import override

from inspect_ai._util.content import (
    Content,
    ContentImage,
    ContentReasoning,
    ContentText,
)
from inspect_ai._util.error import PrerequisiteError, pip_dependency_error
from inspect_ai._util.local_server import (
    DEFAULT_RETRY_DELAY,
    configure_devices,
    generate_api_key,
    load_server_config_file,
    merge_env_server_args,
    split_api_key_server_arg,
    start_local_server,
    terminate_process,
)
from inspect_ai._util.redact import is_redacted_url
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageTool,
    ChatMessageUser,
)
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._model import RetryDecision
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

from ._vllm_lora import (
    VLLMServer,
    _vllm_servers,
    ensure_adapter_loaded,
    get_adapter_rank,
    parse_vllm_model,
)
from .openai_compatible import OpenAICompatibleAPI

VLLM_DEFAULT_SERVER_ARGS = "VLLM_DEFAULT_SERVER_ARGS"
VLLM_CONFIGURE_LOGGING = "VLLM_CONFIGURE_LOGGING"

EXISTING_SERVER_DEFAULT_API_KEY = "inspectai"
"""Key sent to an existing server when no key is configured.

A server started without `--api-key` accepts any key. A server Inspect starts
never uses this value: it gets a generated key instead.
"""

CONTEXT_WINDOW_TIMEOUT = 30.0
"""Timeout for the /v1/models fetch that resolves the served context window."""

CONTEXT_WINDOW_MAX_ATTEMPTS = 3
"""Attempts to reach /v1/models before settling for the static catalog."""

_registered_context_windows: dict[str, int] = {}
"""Context windows registered from a vLLM server, keyed by model info name.

set_model_info() records no provenance, so this is what tells a caller's own
registration (which wins) apart from one of ours (which a restarted server
serving a different max_model_len needs to replace).
"""

logger = logging.getLogger(__name__)


class VLLMAPI(OpenAICompatibleAPI):
    """Provider for using vLLM models with optional LoRA adapter support.

    This provider can either:
    1. Connect to an existing vLLM server (if base_url or port is provided)
    2. Start a new vLLM server for the specified model

    LoRA adapters are specified with ``"base-model:adapter[@revision]"``
    syntax::

        # HuggingFace repo
        get_model("vllm/meta-llama/Llama-3-8B:myorg/my-lora-adapter")
        # HuggingFace repo pinned to a specific branch/tag/commit
        get_model("vllm/meta-llama/Llama-3-8B:myorg/my-lora-adapter@v2")
        # Local path
        get_model("vllm/meta-llama/Llama-3-8B:/abs/path/to/adapter")
        # Pre-loaded adapter on an external server (see VLLM_BASE_URL)
        get_model("vllm/meta-llama/Llama-3-8B:my-preloaded-name")

    Multiple models sharing the same base reuse a single server.  The
    server is started lazily on the first ``generate()`` call, after all
    model ``__init__`` calls have completed so that ``enable_lora`` and
    ``max_lora_rank`` are computed correctly across all adapters.

    Args:
        model_name (str): Name or path of the model to use. Optionally
            include a ``:adapter[@revision]`` suffix to specify a LoRA
            adapter. The adapter portion is interpreted as:

            - a local path, if the path exists on disk;
            - a HuggingFace repo (``org/name`` form), optionally pinned
              to a revision with ``@<branch|tag|commit>``;
            - otherwise (no ``/``), treated as the ``lora_name`` of an
              adapter already loaded on the vLLM server — useful when
              connecting via ``VLLM_BASE_URL`` to a server whose
              adapters were registered out-of-band.

            The adapter is registered on vLLM under its full
            ``path`` (with ``@revision`` appended if specified), so
            ``/v1/models`` is self-describing and same-path-different-revision
            loads don't collide.
        base_url (str | None): Base URL of an existing vLLM server. If
            not provided, a new server will be started on this machine.
        port (int | None): Port of an existing vLLM server on localhost.
            If not provided, a free port is chosen automatically.
        api_key (str | None): API key for the vLLM server. Defaults to
            the ``VLLM_API_KEY`` env var. If neither is set, a server that
            Inspect starts gets a randomly generated key, which Inspect
            uses for its own requests, and ``"inspectai"`` is sent to an
            existing server.
        config (GenerateConfig): Configuration for generation. Defaults
            to ``GenerateConfig()``.
        is_mistral (bool): Whether the model is a Mistral model. If
            ``True``, user messages immediately following tool messages
            are folded together (Mistral does not support this sequence).
            Defaults to ``False``.
        retry_delay (int | None): Seconds to wait between retries
            (default 5).
        lazy_init (bool): If ``True`` (default), defer server startup to
            the first ``generate()`` call.  This ensures ``enable_lora``
            and ``max_lora_rank`` are computed correctly when multiple
            models share a base.  Set to ``False`` to start the server
            immediately in ``__init__`` (useful for single-model setups
            where you want fast failure on misconfiguration).
        **server_args: Additional arguments forwarded to the ``vllm
            serve`` command.  Notable keys:

            - ``timeout`` (int): Server startup timeout in seconds
              (default: 10 minutes).
            - ``host`` (str): Host to bind the server to (default:
              ``"127.0.0.1"``, so only this machine can connect). Set
              it (e.g. ``"0.0.0.0"``) together with ``VLLM_API_KEY`` to
              expose the server to other machines.
            - ``configure_logging`` (bool): Enable fine-grained vLLM
              logging (default: ``False``).
            - ``device`` / ``devices`` (str): GPU device(s) to run the
              server on, as used in ``CUDA_VISIBLE_DEVICES``. If
              ``tensor_parallel_size`` is not provided, it is set to the
              number of devices automatically.
            - ``enable_lora`` (bool): Force LoRA mode even without
              ``:adapter`` syntax (default: auto-detected from model
              name).

    Environment variables:
        VLLM_BASE_URL: Base URL for an existing vLLM server.
        VLLM_API_KEY: API key for the vLLM server.
        VLLM_DEFAULT_SERVER_ARGS: JSON string of default server args,
            e.g. ``'{"tensor_parallel_size": 4, "max_model_len": 8192}'``.
        VLLM_CONFIGURE_LOGGING: Enable fine-grained vLLM logging.
    """

    def __init__(
        self,
        model_name: str,
        base_url: str | None = None,
        port: int | None = None,
        api_key: str | None = None,
        config: GenerateConfig = GenerateConfig(),
        is_mistral: bool = False,
        retry_delay: int | None = None,
        lazy_init: bool = True,
        client_timeout: float | None = None,
        **server_args: Any,
    ) -> None:
        # Parse "base-model" or "base-model:adapter-path[@revision]"
        self.base_model, self.adapter = parse_vllm_model(model_name)

        if base_url and port:
            raise ValueError("base_url and port cannot both be provided.")

        self._configured_api_key = api_key or os.environ.get("VLLM_API_KEY")
        # the key a server this instance is starting was launched with
        self._launch_api_key: str | None = None
        self.api_key = self._configured_api_key
        self.api_key_vars = ["VLLM_API_KEY"]
        self.model_name = model_name
        self.base_url: str | None = None
        self._init_client_requests()

        # Store for deferred OpenAICompatibleAPI.__init__()
        self._init_config = config
        self._init_base_url = f"http://localhost:{port}/v1" if port else base_url
        self._resolved_epoch = -1
        self._context_window_registered = False
        self._context_window_attempts = 0
        self._context_window_generation = 0
        self._context_window_lock = anyio.Lock()

        self.is_mistral = is_mistral
        self.retry_delay = retry_delay or DEFAULT_RETRY_DELAY
        self._client_timeout = client_timeout
        self.port = port
        self.server_args = merge_env_server_args(
            VLLM_DEFAULT_SERVER_ARGS, server_args, logger
        )

        # Handle use_chat_template (same semantics as HF provider)
        self._use_chat_template = self.server_args.pop("use_chat_template", None)
        if self._use_chat_template is False:
            self.server_args["chat_template"] = (
                "{% for message in messages %}"
                "{{ message.role }}: {{ message.content }}\n"
                "{% endfor %}"
            )

        # Get or create the shared server entry for this base model
        # and incrementally update LoRA config.
        self._server = _vllm_servers.setdefault(self.base_model, VLLMServer())
        if self.adapter:
            self._server.enable_lora = True
            rank = get_adapter_rank(self.adapter)
            if rank is not None:
                self._server.max_lora_rank = max(self._server.max_lora_rank or 0, rank)

        # a base URL read back from an eval log is redacted, and the model
        # refuses to send requests. The server is left unresolved, so that
        # nothing is sent to it first, and the URL is kept, so that a log of
        # this model records it again.
        if is_redacted_url(self._init_base_url):
            self.base_url = self._init_base_url
        elif not lazy_init:
            self._resolve_server()

    # -- server lifecycle ----------------------------------------------------

    def _resolve_server(self) -> None:
        """Resolve or start the vLLM server, then call ``super().__init__``.

        Eager construction (``lazy_init=False``) calls this directly and a
        ``generate()`` calls it from a worker thread, so the server's start
        lock makes sure that models sharing a server start it only once.
        """
        with self._server._start_lock:
            self._resolve_server_locked()

    def _resolve_server_locked(self) -> None:
        if self._resolved_epoch == self._server._epoch:
            return

        server = self._server
        # start from the configured key: one adopted from a server that close()
        # stopped must not carry over to its replacement
        self.api_key = self._configured_api_key

        if server.base_url is None:
            external_url = self._init_base_url or os.environ.get("VLLM_BASE_URL")
            if external_url:
                self._resolve_existing_server_key()
                with server._record_lock:
                    server.api_key = self.api_key
                    server.base_url = external_url
                if self._use_chat_template is False:
                    logger.warning(
                        "use_chat_template=False has no effect when connecting "
                        "to an existing vLLM server. Set --chat-template when "
                        "starting the server instead."
                    )
            else:
                # one key, in this order: api_key or VLLM_API_KEY (as hooks
                # resolve it), an api_key among the server args, a new key.
                # It is worked out from what was configured and held in a
                # local: a credential refresh on this instance can write
                # self.api_key at any point while the server starts.
                configured_key = self._configured_key_after_overrides()
                _, server_arg_key = split_api_key_server_arg(self.server_args)
                # vLLM prefers a key in its config file to VLLM_API_KEY, so
                # a file that sets one would start a server Inspect cannot reach
                _reject_config_file_api_key(self.server_args.get("config"))
                launch_key = configured_key or server_arg_key or generate_api_key()
                self.api_key = self._launch_api_key = launch_key
                base_url, process, port = self._start_server(self.base_model, self.port)
                logger.info(f"vLLM server started at {base_url}")

                # other instances adopt this key in _apply_api_key_overrides().
                # Key and process are published together: a refresh on another
                # thread sees the whole record of this server or none of it.
                with server._record_lock:
                    server.api_key = launch_key
                    server.base_url = base_url
                    server.process = process
                    server.port = port
                    self.api_key = launch_key
        elif server.process is None:
            self._resolve_existing_server_key()

        super().__init__(
            model_name=self.base_model,
            base_url=server.base_url,
            api_key=self.api_key,
            config=self._init_config,
            service="vLLM",
            service_base_url=server.base_url,
            client_timeout=self._client_timeout,
        )
        if self.adapter:
            ensure_adapter_loaded(self._server, self.adapter)

        # resolved only once the adapter is loaded: a caller that finds the
        # epoch current skips the lock and uses the server at once
        self._resolved_epoch = self._server._epoch

    def _resolve_existing_server_key(self) -> None:
        # Hooks see the key as it was configured, an empty VLLM_API_KEY
        # included, before the fallback for a server with no key fills it in.
        self._apply_configured_key_overrides()
        self.api_key = self.api_key or EXISTING_SERVER_DEFAULT_API_KEY

    def _apply_configured_key_overrides(self) -> None:
        """Apply key overrides, the `INSPECT_API_KEY_OVERRIDE` callback included.

        With no key configured, the base class asks registered hooks for one
        but not the legacy callback, which is asked here with the same empty
        value.
        """
        from inspect_ai.hooks._hooks import has_api_key_override, override_api_key

        super()._apply_api_key_overrides()
        if (
            not self.api_key
            and os.environ.get("VLLM_API_KEY") is None
            and not has_api_key_override()
        ):
            self.api_key = override_api_key("VLLM_API_KEY", "") or self.api_key

    def _configured_key_after_overrides(self) -> str | None:
        """The configured key as `_apply_configured_key_overrides()` resolves it.

        Reads only what was configured, never `self.api_key`, so the result
        does not depend on a credential refresh running at the same time.
        """
        from inspect_ai.hooks._hooks import override_api_key

        key = self._configured_api_key
        if key is not None:
            override = override_api_key("VLLM_API_KEY", key)
            return key if override is None else override
        value = os.environ.get("VLLM_API_KEY")
        if value is not None:
            # set after this model was created: as in the base class, the
            # override goes to the environment and is not this model's key
            override = override_api_key("VLLM_API_KEY", value)
            if override is not None:
                os.environ["VLLM_API_KEY"] = override
            return None
        return override_api_key("VLLM_API_KEY", "")

    @override
    def _connects_directly(self) -> bool:
        return self._server.process is not None

    @override
    def _apply_api_key_overrides(self) -> None:
        # A server Inspect started accepts only the key it was launched with.
        # Every instance sharing it uses that key, across client rebuilds and
        # credential refreshes, until close() stops the server.
        #
        # Hooks run outside the record lock (they can be slow). What they
        # return is used only if, under the lock, no started server is found:
        # the start path publishes a server's key and process under the same
        # lock, so this never writes over the key of a server that is running.
        server = self._server
        with server._record_lock:
            if server.process is not None:
                assert server.api_key is not None
                self.api_key = server.api_key
                return
        self._apply_configured_key_overrides()
        with server._record_lock:
            if server.process is not None:
                assert server.api_key is not None
                self.api_key = server.api_key
            else:
                server.api_key = self.api_key

    @override
    async def refresh_credentials(self) -> None:
        """Refresh credentials and allow context-window discovery to run again.

        A ``/v1/models`` request that failed authentication latches discovery
        like any other HTTP response, so the next ``generate()`` after a
        refresh fetches the served window again. The reset runs even if the
        refresh is cancelled, since other samples share the new credentials.
        """
        try:
            await super().refresh_credentials()
        finally:
            self._reset_context_window_discovery()

    def _reset_context_window_discovery(self) -> None:
        """Let the next ``generate()`` fetch the served context window again.

        Bumping the generation stops a ``/v1/models`` request that is already
        in flight from latching discovery when its response arrives.
        """
        self._context_window_registered = False
        self._context_window_attempts = 0
        self._context_window_generation += 1

    async def _ensure_server_started(self) -> None:
        """Lazy version of ``_resolve_server`` — thread-safe for concurrent ``generate()`` calls."""
        await self._resolve_server_off_loop()
        await self._register_context_window()

    async def _resolve_server_off_loop(self) -> None:
        """Resolve the server in a worker thread, under the server's lock.

        Resolving may load a LoRA adapter with blocking requests, and two
        models sharing a server must not resolve it at once.
        """
        if self._resolved_epoch != self._server._epoch:
            async with self._server._init_lock:
                await anyio.to_thread.run_sync(self._resolve_server)

    @override
    async def proxy_endpoint(self) -> tuple[AsyncOpenAI, str] | None:
        # An existing server someone named may sit behind a proxy; a server this
        # process starts never does. Resolving with a named server builds the
        # client and starts nothing, and runs as it does before a generate.
        url = self._init_base_url or os.environ.get("VLLM_BASE_URL")
        if not url:
            return None
        await self._resolve_server_off_loop()
        return self.client, url

    def _server_root(self) -> str:
        """Base URL with any trailing ``/v1`` removed.

        ``base_url`` may or may not include ``/v1``; callers append the path
        they need (``/tokenize`` at the root, ``/v1/models`` under ``/v1``).
        """
        return str(self.base_url).rstrip("/").removesuffix("/v1")

    async def _register_context_window(self) -> None:
        """Register the server's ``max_model_len`` (from ``/v1/models``) as the context window.

        The static catalog does not know the served window. Best-effort: any
        failure falls back to the catalog.
        """
        if self._context_window_registered:
            return
        # Double-checked under a dedicated lock so concurrent generate() calls
        # don't each fetch /v1/models or race on set_model_info. Not the
        # server's _init_lock: the fetch would then block server startup for
        # every other model sharing the server.
        async with self._context_window_lock:
            if self._context_window_registered:
                return
            self._context_window_attempts += 1
            generation = self._context_window_generation

            headers: dict[str, str] = {}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            try:
                resp = await self.http_client.get(
                    f"{self._server_root()}/v1/models",
                    headers=headers,
                    timeout=CONTEXT_WINDOW_TIMEOUT,
                )
            except Exception as ex:
                if generation != self._context_window_generation:
                    return
                # No response at all: the server may be briefly unreachable,
                # which generate() itself retries through. Latching here would
                # revert to the catalog for the rest of the run, so leave the
                # flag unset and let a later generate() retry, bounded since
                # a permanently unreachable endpoint shouldn't be re-probed on
                # every call.
                if self._context_window_attempts >= CONTEXT_WINDOW_MAX_ATTEMPTS:
                    self._context_window_registered = True
                # the type only: the message can carry the request's headers
                logger.debug(f"Could not reach vLLM /v1/models: {type(ex).__name__}")
                return

            if generation != self._context_window_generation:
                # sent before a credential refresh or server restart
                return
            # A response settles the question for this server, whatever it says.
            self._context_window_registered = True
            try:
                resp.raise_for_status()
                max_model_len = _server_context_length(
                    resp.json(), self.service_model_name(), self.base_model
                )
                if max_model_len:
                    name = self.input_tokens_name()
                    custom = _get_custom_model_info(name)
                    if (
                        custom is not None
                        and _registered_context_windows.get(name)
                        != custom.context_length
                    ):
                        # an explicit set_model_info() is the caller stating the
                        # window they want, sometimes deliberately below the
                        # served one
                        logger.debug(
                            f"vLLM server reports max_model_len={max_model_len} for "
                            f"{name}; keeping the context window registered with "
                            f"set_model_info()."
                        )
                        return
                    # direct (non provider-resolving) lookup: resolving would
                    # instantiate whichever provider shares the model's org
                    # prefix (e.g. "openai/gpt-oss-120b") just for metadata.
                    existing = _get_model_info_direct(name)
                    previous = existing.context_length if existing is not None else None
                    if existing is not None:
                        # rebuild from public fields rather than model_copy():
                        # a copy carries over the private _input_tokens override
                        # that ModelInfo.input_tokens prefers over context_length,
                        # so the served window would be registered but not used.
                        # Dropping it also caps input capacity at max_model_len,
                        # which bounds input and output together.
                        fields = existing.model_dump()
                        fields["context_length"] = max_model_len
                        info = ModelInfo(**fields)
                    else:
                        info = ModelInfo(context_length=max_model_len)
                    set_model_info(name, info)
                    _registered_context_windows[name] = max_model_len
                    if previous is None:
                        # catalog miss: the model would otherwise run with the
                        # 128k default, the scenario from #4215 — worth surfacing
                        logger.info(
                            f"vLLM server reports max_model_len={max_model_len} for "
                            f"{name}; using it as the context window "
                            f"(model not in catalog)."
                        )
                    elif previous != max_model_len:
                        logger.info(
                            f"vLLM server reports max_model_len={max_model_len} for "
                            f"{name}; using it as the context window "
                            f"(catalog had {previous})."
                        )
                    else:
                        logger.debug(
                            f"Registered context window {max_model_len} for {name} "
                            f"from vLLM /v1/models."
                        )
            except Exception as ex:
                logger.debug(
                    f"Could not read context window from vLLM /v1/models: {ex}"
                )

    def _start_server(
        self,
        model_path: str,
        port: int | None = None,
    ) -> tuple[str, Popen[str], int]:
        """Start a new vLLM server subprocess.

        Args:
            model_path: HuggingFace model ID or local path.
            port: Port to bind to. If ``None``, a free port is chosen.

        Returns:
            Tuple of (base_url, process, port).
        """
        try:
            import vllm  # type: ignore  # noqa: F401
        except ImportError:
            raise pip_dependency_error("vLLM Server", ["vllm"])

        # Work on a copy — the pops below are destructive and the original
        # must survive intact for restarts after close().
        # The key was chosen in _resolve_server(), so one among the args goes.
        server_args, _ = split_api_key_server_arg(self.server_args)

        server = self._server
        if server.enable_lora:
            server_args.setdefault("enable_lora", True)
            if server.max_lora_rank is not None:
                server_args.setdefault("max_lora_rank", server.max_lora_rank)
            os.environ["VLLM_ALLOW_RUNTIME_LORA_UPDATING"] = "True"

        configure_logging = server_args.pop("configure_logging", False)
        os.environ[VLLM_CONFIGURE_LOGGING] = "1" if configure_logging else "0"

        server_args, env_vars = configure_devices(
            server_args, parallel_size_param="tensor_parallel_size"
        )

        timeout = server_args.pop("timeout", None)
        host: str = server_args.pop("host", "127.0.0.1")

        # The key goes to vLLM in VLLM_API_KEY, not as --api-key: other users
        # of the machine can read a process's arguments, not its environment.
        # The key is a str here: __init__ and the override paths set only strs.
        # _launch_api_key, not self.api_key, which a refresh can change meanwhile
        api_key = self._launch_api_key or cast(str, self.api_key)
        env_vars["VLLM_API_KEY"] = api_key
        cmd = ["vllm", "serve", model_path, "--host", host]

        base_url, process, found_port = start_local_server(
            cmd,
            host=host,
            port=port,
            api_key=api_key,
            server_type="vLLM",
            timeout=timeout,
            server_args=server_args,
            env=env_vars,
        )
        return base_url, process, found_port

    @property
    def server_is_running(self) -> bool:
        """Check if the server process is still alive."""
        if self._server.process is None:
            return False
        return self._server.process.poll() is None

    async def aclose(self) -> None:
        """Close the OpenAI client and terminate the server if we started it."""
        if self._resolved_epoch == self._server._epoch:
            await super().aclose()
        self.close()

    def close(self) -> None:
        """Terminate the server if we spawned it.

        Resets internal state so the provider can be restarted by a
        subsequent ``generate()`` call.

        Does not close the OpenAI client (use ``aclose`` for that).
        """
        if self._server.process is not None and self._server.process.poll() is None:
            logger.info("Cleaning up vLLM server")
            terminate_process(self._server.process)

        # Reset runtime state and bump epoch so all instances re-resolve.
        # Preserves LoRA capability metadata (enable_lora, max_lora_rank).
        # NOTE: close() does not hold _init_lock (it is an anyio.Lock and
        # this method is sync).  Concurrent close + resolve on different
        # threads could race; callers should not close while another thread
        # is actively resolving or generating.
        with self._server._record_lock:
            self._server.base_url = None
            self._server.api_key = None
            self._server.port = None
            self._server.process = None
        self._server.loaded_adapters.clear()
        self._server._epoch += 1
        # a restarted server may be serving a different max_model_len
        self._reset_context_window_discovery()

    # -- ModelAPI overrides --------------------------------------------------

    @override
    def collapse_user_messages(self) -> bool:
        return True

    @override
    def collapse_assistant_messages(self) -> bool:
        return True

    @override
    def retry_wait(self) -> WaitBaseT | None:
        return wait_fixed(self.retry_delay)

    @override
    def service_model_name(self) -> str:
        """Return adapter ``name`` for LoRA requests, else the base model.

        vLLM's OpenAI-compatible API routes LoRA requests by the ``model``
        field. The adapter is registered on the server under
        ``adapter.name``, so we send that as the ``model`` when a LoRA
        adapter is in use.
        """
        return self.adapter.name if self.adapter else self.base_model

    @override
    async def tokenize(self, text: str) -> list[int]:
        """Tokenize text via the vLLM ``/tokenize`` endpoint.

        Args:
            text: Text to tokenize.

        Returns:
            List of token IDs.
        """
        await self._ensure_server_started()
        headers: dict[str, str] = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        resp = await self.http_client.post(
            f"{self._server_root()}/tokenize",
            json={
                "model": self.service_model_name(),
                "prompt": text,
                "add_special_tokens": False,
            },
            headers=headers,
            timeout=30.0,
        )
        resp.raise_for_status()
        data = resp.json()
        tokens = data.get("tokens")
        if tokens is None:
            raise ValueError(f"vLLM /tokenize response missing 'tokens' key: {data}")
        return list(tokens)

    @override
    def _client_endpoint(self) -> str | None:
        # a lazy instance has no client until a call resolves its server
        if self._resolved_epoch < 0:
            return self.base_url
        return super()._client_endpoint()

    @override
    def connection_key(self) -> str:
        """Scope max_connections per vLLM endpoint.

        Override the OpenAI-compatible default (which keys by api_key) since
        vLLM is a local server: the rate-limit boundary is the endpoint URL,
        not the credential. Multiple vLLM servers on different hosts/ports
        are independent concurrency scopes, but servers someone started
        often share a key (or have none), so keying by it would collapse
        them to one slot. The key is also a credential, which this scope
        must not contain.

        Keys on construction-time identity rather than the live ``base_url``,
        which resolves lazily on the first generate — a connection key that
        changes mid-run splits the pool / adaptive-controller state and
        detaches the task's sample limiter (see ``ModelAPI.connection_key``).
        An explicit endpoint (``base_url`` / ``port`` / ``VLLM_BASE_URL``) is
        the scope when given; otherwise the base model is — auto-started
        servers are keyed by base model, so same base model, same endpoint.
        """
        return self._init_base_url or os.environ.get("VLLM_BASE_URL") or self.base_model

    @override
    def should_retry(self, ex: BaseException) -> bool | RetryDecision:
        if _is_fatal_vllm_error(ex):
            logger.error(
                "Detected fatal vLLM error (OOM/illegal CUDA state); not retrying."
            )
            return RetryDecision.no()

        if _is_dead_local_vllm_endpoint(ex, self.base_url):
            logger.error(
                "vLLM endpoint %s is unreachable. Failing fast.",
                self.base_url,
            )
            return RetryDecision.no()

        if self._server.process is not None and not self.server_is_running:
            logger.error("Inspect-managed vLLM server process exited; not retrying.")
            return RetryDecision.no()

        # Defer to the OpenAI-compatible classifier inherited from the base.
        return super().should_retry(ex)

    # -- generation ----------------------------------------------------------

    async def generate(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput | tuple[ModelOutput | Exception, ModelCall]:
        await self._ensure_server_started()

        # If the last message is from the assistant, continue it rather
        # than starting a new generation turn.
        if input[-1].role == "assistant":
            config = config.model_copy()
            if config.extra_body is None:
                config.extra_body = {}
            if (
                "add_generation_prompt" not in config.extra_body
                and "continue_final_message" not in config.extra_body
            ):
                config.extra_body["add_generation_prompt"] = False
                config.extra_body["continue_final_message"] = True

        # Mistral does not support a user message immediately after a tool
        # message, so fold them together.
        if self.is_mistral:
            input = functools.reduce(mistral_message_reducer, input, [])

        return await super().generate(input, tools, tool_choice, config)

    @override
    def handle_bad_request(self, ex: APIStatusError) -> ModelOutput | Exception:
        if ex.status_code == 400:
            if isinstance(ex.body, dict) and "message" in ex.body:
                content = str(ex.body.get("message"))
            else:
                content = ex.message

            if (
                "maximum context length" in content
                or "max_tokens must be at least 1" in content
            ):
                return ModelOutput.from_content(
                    self.model_name, content=content, stop_reason="model_length"
                )
        return ex


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _reject_config_file_api_key(config_path: Any) -> None:
    """Stop if a vLLM `--config` YAML file sets an API key.

    vLLM prefers a key in its config file to `VLLM_API_KEY`, which is how
    Inspect hands the server its key. A file that sets one would start a
    server with a key Inspect does not send, so the key has to be given to
    Inspect instead.
    """
    if not config_path:
        return
    loaded = load_server_config_file(str(config_path), "vLLM")
    if isinstance(loaded, dict) and any(
        str(name).replace("_", "-") == "api-key" for name in loaded
    ):
        raise PrerequisiteError(
            f"The vLLM config file {config_path} sets an API key. Remove it "
            "from the file and give the key to Inspect instead, with the "
            "api_key model arg or the VLLM_API_KEY environment variable: "
            "Inspect passes it to the server it starts."
        )


def _server_context_length(
    data: dict[str, Any], model_id: str, base_model_id: str | None = None
) -> int | None:
    """Extract ``max_model_len`` from a vLLM ``/v1/models`` response.

    Prefers the entry whose ``id`` matches ``model_id``. vLLM sets
    ``max_model_len`` on base model cards only; a LoRA adapter's card carries
    ``parent`` (the base model it was loaded against) instead, so a matched
    adapter resolves through ``parent`` and then through ``base_model_id``.
    The window is a property of the base model either way: an adapter runs
    within the server's ``max_model_len``.

    With no match at all, falls back to the sole entry only when the endpoint
    lists exactly one model; when several models are listed the window is
    ambiguous, so returns ``None`` rather than risk registering an unrelated
    model's window. Also returns ``None`` when no positive ``max_model_len``
    is present.
    """
    entries = data.get("data") or []

    def window(entry: dict[str, Any] | None) -> int | None:
        max_model_len = entry.get("max_model_len") if entry else None
        return int(max_model_len) if max_model_len else None

    def find(id: Any) -> dict[str, Any] | None:
        return next((e for e in entries if e.get("id") == id), None) if id else None

    entry = find(model_id)
    if entry is not None:
        return (
            window(entry)
            or window(find(entry.get("parent")))
            or window(find(base_model_id))
        )

    entry = find(base_model_id)
    if entry is not None:
        return window(entry)

    if len(entries) == 1:
        return window(entries[0])

    if entries:
        logger.debug(
            f"vLLM /v1/models lists {len(entries)} models, none matching "
            f"{model_id}; falling back to the static catalog window."
        )
    return None


def _is_fatal_vllm_error(ex: BaseException) -> bool:
    """Match vLLM startup OOM and CUDA OOM variants that are not transient."""
    fatal_markers = (
        "free memory on device",
        "less than desired gpu memory utilization",
        "cuda out of memory",
        "torch.outofmemoryerror",
        "cuda error: an illegal memory access was encountered",
        "cudaerrorillegaladdress",
        "torch.acceleratorerror",
    )

    seen: set[int] = set()
    current: BaseException | None = ex
    messages: list[str] = []

    while current is not None and id(current) not in seen:
        seen.add(id(current))
        messages.append(str(current))
        current = current.__cause__ or current.__context__

    error_text = " ".join(messages).lower()
    return any(marker in error_text for marker in fatal_markers)


def _is_dead_local_vllm_endpoint(ex: BaseException, base_url: str | None) -> bool:
    """Short-circuit connection failures for localhost endpoints only."""
    if not isinstance(ex, APIConnectionError):
        return False
    if not base_url:
        return False

    parsed = urlparse(base_url)
    host = (parsed.hostname or "").lower()
    if host not in {"localhost", "127.0.0.1", "::1"}:
        return False

    port = parsed.port
    if port is None:
        port = 443 if parsed.scheme == "https" else 80

    try:
        with socket.create_connection((host, port), timeout=0.2):
            return False
    except OSError:
        return True


def mistral_message_reducer(
    messages: list[ChatMessage],
    message: ChatMessage,
) -> list[ChatMessage]:
    """Fold any user messages found immediately after tool messages into the last tool message."""
    if (
        len(messages) > 0
        and isinstance(messages[-1], ChatMessageTool)
        and isinstance(message, ChatMessageUser)
    ):
        messages[-1] = fold_user_message_into_tool_message(messages[-1], message)
    else:
        messages.append(message)

    return messages


def fold_user_message_into_tool_message(
    tool_message: ChatMessageTool,
    user_message: ChatMessageUser,
) -> ChatMessageTool:
    def convert_content_items_to_string(list_content: list[Content]) -> str:
        if not all(
            isinstance(item, (ContentText | ContentReasoning | ContentImage))
            for item in list_content
        ):
            raise TypeError("Expected all items to be ContentText or ContentReasoning")

        parts = []
        for item in list_content:
            if isinstance(item, ContentText):
                parts.append(item.text)
            elif isinstance(item, ContentReasoning):
                parts.append(item.reasoning)
            elif isinstance(item, ContentImage):
                parts.append(f"[Image: {item.image}]")
            else:
                raise ValueError("Unexpected content item type")
        return "".join(parts)

    def normalise_content(
        content: str | list[Content] | None,
    ) -> str | None:
        return (
            None
            if content is None
            else convert_content_items_to_string(content)
            if isinstance(content, list)
            else content
        )

    tool_content = normalise_content(tool_message.content)
    user_content = normalise_content(user_message.content)

    return ChatMessageTool(
        content=(tool_content or "") + (user_content or ""),
        tool_call_id=tool_message.tool_call_id,
    )
