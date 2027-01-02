"""Import hygiene for `import inspect_ai` and the `inspect` CLI entry point.

The `acp` package builds its full protocol schema (a large set of pydantic
models) when imported, and importing any `acp.*` submodule runs that too. It
used to be the single largest cost of `inspect --version`, so every module on
the eager import path defers its `acp` imports to first use. This guards
against a new module-level import putting it back.
"""

import subprocess
import sys

import pytest

_REPORT_ACP_MODULES = (
    "import sys; "
    "print(sorted(m for m in sys.modules if m == 'acp' or m.startswith('acp.')))"
)


@pytest.mark.parametrize("module", ["inspect_ai", "inspect_ai._cli.main"])
def test_import_does_not_load_acp(module: str) -> None:
    result = subprocess.run(
        [sys.executable, "-c", f"import {module}; {_REPORT_ACP_MODULES}"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "[]", (
        f"`import {module}` eagerly loaded the acp package: {result.stdout.strip()}"
    )


@pytest.mark.parametrize("module", ["inspect_ai", "inspect_ai._cli.main"])
def test_import_does_not_load_inspect_sentinel(module: str) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import {module}, sys; "
            "print(sorted(m for m in sys.modules if m.startswith('inspect_sentinel')))",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "[]", result.stdout.strip()


def test_import_inspect_ai_without_google_genai() -> None:
    code = """
import builtins
original_import = builtins.__import__
def without_google_genai(name, *args, **kwargs):
    if name == 'google.genai' or name.startswith('google.genai.'):
        raise ModuleNotFoundError("No module named 'google.genai'")
    return original_import(name, *args, **kwargs)
builtins.__import__ = without_google_genai
import inspect_ai
print('imported')
"""
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "imported"


_WITHOUT_OPENAI = """
import builtins
original_import = builtins.__import__
def without_openai(name, *args, **kwargs):
    if name == 'openai' or name.startswith('openai.'):
        raise ModuleNotFoundError("No module named 'openai'")
    return original_import(name, *args, **kwargs)
builtins.__import__ = without_openai
"""


def test_import_inspect_ai_without_openai() -> None:
    code = _WITHOUT_OPENAI + "import inspect_ai\nprint('imported')\n"
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "imported"


def test_bridge_generate_without_openai() -> None:
    """An agent bridge generation that never reaches OpenAI needs no OpenAI SDK."""
    code = (
        _WITHOUT_OPENAI
        + """
import anyio
from inspect_ai.agent import AgentState
from inspect_ai.agent._bridge.types import AgentBridge
from inspect_ai.agent._bridge.util import bridge_generate
from inspect_ai.model import ChatMessageUser, GenerateConfig, get_model

async def main():
    output, _, _ = await bridge_generate(
        AgentBridge(AgentState(messages=[])),
        get_model("mockllm/model"),
        [ChatMessageUser(content="hi")],
        [],
        None,
        GenerateConfig(),
        requested_model="mockllm/model",
    )
    print(output.completion)

anyio.run(main)
"""
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip()
