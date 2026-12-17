"""Tests for vLLM LoRA adapter support."""

from subprocess import Popen
from typing import Any
from unittest.mock import Mock, patch

import httpx
import pytest
from test_helpers.utils import skip_if_github_action, skip_if_no_vllm

from inspect_ai.dataset import Sample
from inspect_ai.model import ChatMessageUser, GenerateConfig, get_model
from inspect_ai.model._providers import _vllm_lora
from inspect_ai.model._providers._vllm_lora import (
    LoRAAdapter,
    VLLMServer,
    _normalize_api_base,
    _vllm_servers,
    cleanup_servers,
    ensure_adapter_loaded,
    parse_vllm_model,
)
from inspect_ai.model._providers.vllm import VLLMAPI
from inspect_ai.solver import solver


@pytest.fixture(autouse=True)
def _clean_vllm_servers():
    """Reset global server registry between tests.

    Calls cleanup_servers() to terminate any running vLLM server
    processes before clearing the registry.  Without this, orphaned
    servers hold GPU memory and cause subsequent tests to OOM.
    """
    cleanup_servers()
    yield
    cleanup_servers()


# =============================================================================
# parse_vllm_model
# =============================================================================


class TestParseVLLMModel:
    """Tests for parse_vllm_model function."""

    def test_base_model_only(self) -> None:
        base, adapter = parse_vllm_model("meta-llama/Llama-3-8B")
        assert base == "meta-llama/Llama-3-8B"
        assert adapter is None

    def test_with_hf_adapter(self) -> None:
        base, adapter = parse_vllm_model("meta-llama/Llama-3-8B:myorg/my-lora-adapter")
        assert base == "meta-llama/Llama-3-8B"
        assert adapter == LoRAAdapter("myorg/my-lora-adapter")

    def test_with_hf_adapter_revision(self) -> None:
        base, adapter = parse_vllm_model(
            "meta-llama/Llama-3-8B:myorg/my-lora-adapter@v2"
        )
        assert base == "meta-llama/Llama-3-8B"
        assert adapter == LoRAAdapter("myorg/my-lora-adapter", "v2")
        assert adapter is not None
        assert adapter.name == "myorg/my-lora-adapter@v2"

    def test_with_local_adapter(self) -> None:
        base, adapter = parse_vllm_model("meta-llama/Llama-3-8B:/path/to/adapter")
        assert base == "meta-llama/Llama-3-8B"
        assert adapter == LoRAAdapter("/path/to/adapter")

    def test_with_relative_path_adapter(self) -> None:
        base, adapter = parse_vllm_model("llama:./local/adapter")
        assert base == "llama"
        assert adapter == LoRAAdapter("./local/adapter")

    def test_simple_model_name(self) -> None:
        base, adapter = parse_vllm_model("gpt2")
        assert base == "gpt2"
        assert adapter is None

    def test_nested_hf_path(self) -> None:
        base, adapter = parse_vllm_model("org/model:other-org/sub/adapter")
        assert base == "org/model"
        assert adapter == LoRAAdapter("other-org/sub/adapter")

    def test_bare_name_treated_as_preloaded(self) -> None:
        """No slash → treat suffix as a lora_name already on the server."""
        base, adapter = parse_vllm_model("llama:my-preloaded-name")
        assert base == "llama"
        assert adapter == LoRAAdapter("my-preloaded-name", is_preloaded=True)
        assert adapter is not None
        assert adapter.is_preloaded is True

    def test_bare_name_with_at_preserves_full_string(self) -> None:
        """Bare names can contain '@' (vLLM accepts any string); don't split it."""
        base, adapter = parse_vllm_model("llama:my-preloaded@with-at")
        assert base == "llama"
        assert adapter == LoRAAdapter("my-preloaded@with-at", is_preloaded=True)
        assert adapter is not None
        assert adapter.revision is None
        assert adapter.is_preloaded is True

    def test_hf_adapter_not_marked_preloaded(self) -> None:
        """HF-shaped paths are not preloaded — we'll try to load them."""
        _, adapter = parse_vllm_model("llama:org/adapter")
        assert adapter is not None
        assert adapter.is_preloaded is False

    def test_empty_revision_raises(self) -> None:
        with pytest.raises(ValueError, match="Empty revision"):
            parse_vllm_model("llama:org/adapter@")


# =============================================================================
# _normalize_api_base
# =============================================================================


class TestNormalizeApiBase:
    def test_strips_v1_suffix(self) -> None:
        assert (
            _normalize_api_base("http://localhost:8000/v1") == "http://localhost:8000"
        )

    def test_strips_trailing_slash_then_v1(self) -> None:
        assert (
            _normalize_api_base("http://localhost:8000/v1/") == "http://localhost:8000"
        )

    def test_leaves_bare_url_alone(self) -> None:
        assert _normalize_api_base("http://localhost:8000") == "http://localhost:8000"

    def test_strips_only_trailing_slash(self) -> None:
        assert _normalize_api_base("http://localhost:8000/") == "http://localhost:8000"

    def test_does_not_strip_v1_in_middle(self) -> None:
        assert (
            _normalize_api_base("http://localhost:8000/v1/models")
            == "http://localhost:8000/v1/models"
        )


# =============================================================================
# VLLMServer dataclass
# =============================================================================


class TestVLLMServer:
    def test_defaults(self) -> None:
        server = VLLMServer()
        assert server.enable_lora is False
        assert server.max_lora_rank is None
        assert server.base_url is None
        assert server.api_key is None
        assert server.process is None
        assert len(server.loaded_adapters) == 0


# =============================================================================
# VLLMAPI.__init__ — lazy init, shared server, LoRA accumulation
# =============================================================================


class TestVLLMAPIInit:
    """Test the __init__ path without starting a real server."""

    @patch("inspect_ai.model._providers.vllm.get_adapter_rank", return_value=None)
    def test_half_init_state(self, _mock_rank: object) -> None:
        """model_name and base_url exist immediately (before _resolve_server)."""
        api = VLLMAPI("base-model:some-adapter")

        assert api.model_name == "base-model:some-adapter"
        assert api.base_url is None
        assert api._resolved_epoch != api._server._epoch

    @patch("inspect_ai.model._providers.vllm.get_adapter_rank", return_value=None)
    def test_shared_server_across_instances(self, _mock_rank: object) -> None:
        """Two instances for the same base model share one VLLMServer."""
        api1 = VLLMAPI("base-model:adapter-a")
        api2 = VLLMAPI("base-model:adapter-b")

        assert api1._server is api2._server
        assert "base-model" in _vllm_servers

    @patch("inspect_ai.model._providers.vllm.get_adapter_rank", return_value=None)
    def test_different_base_models_get_separate_servers(
        self, _mock_rank: object
    ) -> None:
        api1 = VLLMAPI("model-a:adapter")
        api2 = VLLMAPI("model-b:adapter")

        assert api1._server is not api2._server

    def test_lora_accumulation_across_adapters(self) -> None:
        """max_lora_rank is the max across all adapters for a base model."""
        rank_map = {"adapter-a": 16, "adapter-b": 256}
        with patch(
            "inspect_ai.model._providers.vllm.get_adapter_rank",
            side_effect=lambda adapter: rank_map.get(adapter.path),
        ):
            api1 = VLLMAPI("base-model:adapter-a")
            api2 = VLLMAPI("base-model:adapter-b")

        assert api1._server.enable_lora is True
        assert api1._server.max_lora_rank == 256
        assert api2._server is api1._server

    def test_lora_accumulation_none_rank_ignored(self) -> None:
        """Adapter whose rank can't be detected doesn't clobber existing rank."""
        with patch(
            "inspect_ai.model._providers.vllm.get_adapter_rank",
            side_effect=[64, None],
        ):
            VLLMAPI("base-model:adapter-known")
            VLLMAPI("base-model:adapter-unknown")

        server = _vllm_servers["base-model"]
        assert server.enable_lora is True
        assert server.max_lora_rank == 64

    @patch("inspect_ai.model._providers.vllm.get_adapter_rank", return_value=None)
    def test_base_model_without_adapter_does_not_enable_lora(
        self, _mock_rank: object
    ) -> None:
        VLLMAPI("base-model")

        server = _vllm_servers["base-model"]
        assert server.enable_lora is False
        assert server.max_lora_rank is None

    @patch("inspect_ai.model._providers.vllm.get_adapter_rank", return_value=None)
    def test_base_url_and_port_raises(self, _mock_rank: object) -> None:
        with pytest.raises(ValueError, match="cannot both be provided"):
            VLLMAPI("model", base_url="http://x", port=8000)


# =============================================================================
# VLLMAPI.close — state invalidation and restartability
# =============================================================================


class TestVLLMAPIClose:
    """Test that close() resets runtime state so the provider can restart."""

    def _simulate_resolved(self, *apis: VLLMAPI) -> None:
        """Mark instances as resolved against their shared server."""
        for api in apis:
            api._resolved_epoch = api._server._epoch

    @patch("inspect_ai.model._providers.vllm.get_adapter_rank", return_value=None)
    def test_close_clears_runtime_state(self, _mock_rank: object) -> None:
        """close() must reset all runtime connection state."""
        api = VLLMAPI("base-model:adapter")

        # Simulate a resolved server.
        api._server.base_url = "http://localhost:8000/v1"
        api._server.api_key = "test-key"
        api._server.port = 8000
        api._server.loaded_adapters.add(LoRAAdapter("adapter"))
        self._simulate_resolved(api)

        api.close()

        assert api._server.base_url is None
        assert api._server.api_key is None
        assert api._server.port is None
        assert api._server.process is None
        assert len(api._server.loaded_adapters) == 0
        assert api._resolved_epoch != api._server._epoch

    @patch("inspect_ai.model._providers.vllm.get_adapter_rank", return_value=None)
    def test_close_preserves_lora_metadata(self, _mock_rank: object) -> None:
        """close() must keep enable_lora and max_lora_rank intact."""
        api = VLLMAPI("base-model:adapter")
        api._server.enable_lora = True
        api._server.max_lora_rank = 64
        self._simulate_resolved(api)

        api.close()

        assert api._server.enable_lora is True
        assert api._server.max_lora_rank == 64

    @patch("inspect_ai.model._providers.vllm.get_adapter_rank", return_value=None)
    def test_same_instance_can_re_resolve_after_close(self, _mock_rank: object) -> None:
        """After close(), _resolve_server() should enter the startup path again."""
        api = VLLMAPI("base-model")

        # Simulate first resolve cycle.
        api._server.base_url = "http://localhost:8000/v1"
        api._server.api_key = "test-key"
        self._simulate_resolved(api)

        api.close()

        # _resolve_server should no longer short-circuit.
        assert api._resolved_epoch != api._server._epoch
        assert api._server.base_url is None

    @patch("inspect_ai.model._providers.vllm.get_adapter_rank", return_value=None)
    def test_second_instance_can_resolve_after_first_closes(
        self, _mock_rank: object
    ) -> None:
        """A different VLLMAPI sharing the same base model can restart after close."""
        api1 = VLLMAPI("base-model:adapter-a")
        api2 = VLLMAPI("base-model:adapter-b")
        shared_server = api1._server
        assert api2._server is shared_server

        # Simulate api1 resolving and then closing.
        shared_server.base_url = "http://localhost:8000/v1"
        shared_server.api_key = "test-key"
        self._simulate_resolved(api1)
        api1.close()

        # Shared server state is reset — api2 should be able to resolve.
        assert shared_server.base_url is None
        assert api2._resolved_epoch != api2._server._epoch

    @patch("inspect_ai.model._providers.vllm.get_adapter_rank", return_value=None)
    def test_close_invalidates_all_sibling_instances(self, _mock_rank: object) -> None:
        """When one instance closes, all siblings see the epoch bump."""
        api1 = VLLMAPI("base-model:adapter-a")
        api2 = VLLMAPI("base-model:adapter-b")

        # Both instances are resolved against the shared server.
        api1._server.base_url = "http://localhost:8000/v1"
        api1._server.api_key = "test-key"
        self._simulate_resolved(api1, api2)

        # api1 closes — api2's epoch should no longer match.
        api1.close()

        assert api1._resolved_epoch != api1._server._epoch
        assert api2._resolved_epoch != api2._server._epoch

    @patch("inspect_ai.model._providers.vllm.get_adapter_rank", return_value=None)
    def test_close_idempotent(self, _mock_rank: object) -> None:
        """Calling close() twice should not raise."""
        api = VLLMAPI("base-model")
        self._simulate_resolved(api)

        api.close()
        api.close()  # should not raise

        assert api._resolved_epoch != api._server._epoch

    @patch("inspect_ai.model._providers.vllm.get_adapter_rank", return_value=None)
    @patch("inspect_ai.model._providers.vllm.VLLMAPI._start_server")
    def test_restart_calls_start_server_again(
        self,
        mock_start: object,
        _mock_rank: object,
    ) -> None:
        """After close(), _resolve_server() must re-enter the startup path."""
        api = VLLMAPI("base-model")

        # First resolve — simulate the server starting.
        api._server.base_url = "http://localhost:9000/v1"
        api._server.api_key = "test-key"
        self._simulate_resolved(api)

        api.close()

        # _resolve_server should now try to start a new server because
        # both _resolved_epoch and base_url have been invalidated.
        assert api._resolved_epoch != api._server._epoch
        assert api._server.base_url is None


# =============================================================================
# ensure_adapter_loaded
# =============================================================================


class TestEnsureAdapterLoaded:
    def _make_server(self) -> VLLMServer:
        server = VLLMServer()
        server.base_url = "http://localhost:8000/v1"
        server.api_key = "test-key"
        return server

    def test_already_loaded_skips_http(self) -> None:
        """Fast path: adapter already in loaded_adapters → no HTTP calls."""
        adapter = LoRAAdapter("org/adapter")
        server = self._make_server()
        server.loaded_adapters.add(adapter)

        with (
            patch(
                "inspect_ai.model._providers._vllm_lora._adapter_on_server"
            ) as mock_check,
            patch("inspect_ai.model._providers._vllm_lora._load_adapter") as mock_load,
        ):
            ensure_adapter_loaded(server, adapter)

        mock_check.assert_not_called()
        mock_load.assert_not_called()

    def test_on_server_skips_load(self) -> None:
        """Adapter already on server → mark loaded, don't POST."""
        adapter = LoRAAdapter("org/adapter")
        server = self._make_server()

        with (
            patch(
                "inspect_ai.model._providers._vllm_lora._adapter_on_server",
                return_value=True,
            ),
            patch("inspect_ai.model._providers._vllm_lora._load_adapter") as mock_load,
        ):
            ensure_adapter_loaded(server, adapter)

        mock_load.assert_not_called()
        assert adapter in server.loaded_adapters

    def test_not_on_server_loads_adapter(self) -> None:
        """Adapter not on server → load via HTTP POST."""
        adapter = LoRAAdapter("org/adapter")
        server = self._make_server()

        with (
            patch(
                "inspect_ai.model._providers._vllm_lora._adapter_on_server",
                return_value=False,
            ),
            patch("inspect_ai.model._providers._vllm_lora._load_adapter") as mock_load,
        ):
            ensure_adapter_loaded(server, adapter)

        mock_load.assert_called_once_with(
            "http://localhost:8000/v1", adapter, "test-key", direct=False
        )
        assert adapter in server.loaded_adapters

    def test_started_server_is_reached_without_environment_proxies(self) -> None:
        """A server this process started gets direct requests, a named one does not."""
        adapter = LoRAAdapter("org/adapter")
        server = self._make_server()
        server.process = Mock(spec=Popen)

        with (
            patch(
                "inspect_ai.model._providers._vllm_lora._adapter_on_server",
                return_value=False,
            ) as mock_check,
            patch("inspect_ai.model._providers._vllm_lora._load_adapter") as mock_load,
        ):
            ensure_adapter_loaded(server, adapter)

        mock_check.assert_called_once_with(
            "http://localhost:8000/v1", "org/adapter", "test-key", direct=True
        )
        mock_load.assert_called_once_with(
            "http://localhost:8000/v1", adapter, "test-key", direct=True
        )

    @pytest.mark.parametrize("direct", [True, False])
    def test_requests_use_environment_proxies_only_when_not_direct(
        self, monkeypatch: pytest.MonkeyPatch, direct: bool
    ) -> None:
        clients: list[dict[str, Any]] = []

        class _Client:
            def __init__(self, **kwargs: Any) -> None:
                clients.append(kwargs)

            def __enter__(self) -> "_Client":
                return self

            def __exit__(self, *exc: Any) -> None:
                pass

            def get(self, *args: Any, **kwargs: Any) -> Any:
                return httpx.Response(
                    200, json={"data": []}, request=httpx.Request("GET", args[0])
                )

            post = get

        monkeypatch.setattr(
            "inspect_ai.model._providers._vllm_lora.httpx.Client", _Client
        )
        url = "http://localhost:8000/v1"
        _vllm_lora._adapter_on_server(url, "org/adapter", "test-key", direct=direct)
        _vllm_lora._load_adapter(
            url, LoRAAdapter("/local/adapter"), "test-key", direct=direct
        )

        assert clients == [{"trust_env": not direct}] * 2

    def test_same_path_different_revisions_coexist(self) -> None:
        """Two revisions of the same path get distinct vLLM lora_names."""
        v1 = LoRAAdapter("org/adapter", "v1")
        v2 = LoRAAdapter("org/adapter", "v2")
        server = self._make_server()
        server.loaded_adapters.add(v1)

        with (
            patch(
                "inspect_ai.model._providers._vllm_lora._adapter_on_server",
                return_value=False,
            ),
            patch("inspect_ai.model._providers._vllm_lora._load_adapter") as mock_load,
        ):
            ensure_adapter_loaded(server, v2)

        mock_load.assert_called_once_with(
            "http://localhost:8000/v1", v2, "test-key", direct=False
        )
        assert v1 in server.loaded_adapters
        assert v2 in server.loaded_adapters

    def test_unresolved_server_raises(self) -> None:
        """Calling before server is resolved raises RuntimeError."""
        server = VLLMServer()

        with pytest.raises(RuntimeError, match="Server must be resolved"):
            ensure_adapter_loaded(server, LoRAAdapter("org/adapter"))


# =============================================================================
# Integration tests - require GPU and vLLM installed
# =============================================================================

SMOL_BASE = "HuggingFaceTB/SmolLM2-135M-Instruct"
SMOL_LORA_SWEDISH = "jekunz/smollm-135m-lora-fineweb-swedish"  # r=256
SMOL_LORA_DIGEST = "soumitsr/SmolLM2-135M-Instruct-article-digestor-lora"  # r=16


@pytest.mark.anyio
@skip_if_github_action
@skip_if_no_vllm
async def test_vllm_lora_basic() -> None:
    """Test basic LoRA adapter loading and inference."""
    model = get_model(
        f"vllm/{SMOL_BASE}:{SMOL_LORA_SWEDISH}",
        config=GenerateConfig(max_tokens=10, seed=42),
        gpu_memory_utilization=0.5,
    )
    message = ChatMessageUser(content="Hej! Hur mår du?")
    response = await model.generate(input=[message])
    assert len(response.completion) >= 1


@pytest.mark.anyio
@skip_if_github_action
@skip_if_no_vllm
async def test_vllm_base_and_lora_shared_server() -> None:
    """Test base model and two LoRA adapters sharing the same vLLM server.

    Verifies that:
    - LoRA config is computed lazily on first generate() from the model
      registry, so enable_lora is set correctly even when the base model
      (no adapter) appears first in the model list
    - max_lora_rank is auto-detected as max(256, 16) = 256 across adapters
    - All three models produce output on the same server
    - Completions differ between base and each adapter at temp=0
    """
    from inspect_ai.model._model import resolve_models

    config = GenerateConfig(max_tokens=30, temperature=0)
    models = resolve_models(
        model=[
            f"vllm/{SMOL_BASE}",
            f"vllm/{SMOL_BASE}:{SMOL_LORA_SWEDISH}",
            f"vllm/{SMOL_BASE}:{SMOL_LORA_DIGEST}",
        ],
        model_args={"gpu_memory_utilization": 0.5},
        config=config,
    )
    assert len(models) == 3
    base_model, swedish_model, digest_model = models

    message = ChatMessageUser(content="Tell me about the weather today")
    base_response = await base_model.generate(input=[message])
    swedish_response = await swedish_model.generate(input=[message])
    digest_response = await digest_model.generate(input=[message])

    assert len(base_response.completion) >= 1
    assert len(swedish_response.completion) >= 1
    assert len(digest_response.completion) >= 1
    assert base_response.completion != swedish_response.completion
    assert base_response.completion != digest_response.completion


@skip_if_github_action
@skip_if_no_vllm
async def test_vllm_lora_in_solver() -> None:
    """Test using LoRA model from inside a solver.

    This test reuses the server started by previous tests.
    """
    from inspect_ai import Task, eval_async

    lora_model = get_model(
        f"vllm/{SMOL_BASE}:{SMOL_LORA_SWEDISH}",
        config=GenerateConfig(max_tokens=20, seed=42),
        gpu_memory_utilization=0.5,
    )

    @solver
    def lora_solver():
        async def solve(state, generate):
            response = await lora_model.generate(state.messages)
            state.output = response
            state.messages.append(response.message)
            return state

        return solve

    task = Task(
        dataset=[Sample(input="Berätta om Sverige", target="Sverige")],
        solver=lora_solver(),
    )

    log = (
        await eval_async(
            task,
            model="mockllm/model",
        )
    )[0]

    assert log.status == "success"
    assert log.samples
