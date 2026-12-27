import os
import subprocess
import sys
from pathlib import Path

import pytest
from tenacity import Future, RetryError

from inspect_ai._util.error import PrerequisiteError, exception_message

# Extension tests install a startup hook into this interpreter's environment.
ISOLATE_EXTENSIONS = (
    "from unittest.mock import patch; "
    "patch('inspect_ai._util.entrypoints.entry_points', return_value=[]).start(); "
)
CLI_ARGS = [
    "-c",
    ISOLATE_EXTENSIONS + "import runpy; "
    "runpy.run_module('inspect_ai._cli.main', run_name='__main__')",
]


@pytest.mark.parametrize("entrypoint", ["cli", "environment", "python"])
def test_quiet_display_reports_prerequisite_errors(
    entrypoint: str, tmp_path: Path
) -> None:
    env = {**os.environ, "INSPECT_EVAL_CTL_SERVER": "false"}
    expected = "No inspect tasks were found"
    args = [
        *CLI_ARGS,
        "eval",
        "missing.py",
        "--model",
        "mockllm/model",
    ]
    if entrypoint == "cli":
        args.extend(["--display", "none"])
    elif entrypoint == "environment":
        env["INSPECT_DISPLAY"] = "none"
    else:
        args = [
            "-c",
            ISOLATE_EXTENSIONS + "from inspect_ai import Task, eval; "
            "from inspect_ai.dataset import Sample; "
            "eval(Task(dataset=[Sample(input='hi')]), "
            "model='mockllm/model[dev]', cost_limit=1, display='none')",
        ]
        expected = "mockllm/model[dev]"

    result = subprocess.run(
        [sys.executable, *args],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 1
    assert result.stdout == ""
    assert expected in result.stderr
    assert "Traceback" not in result.stderr


def test_quiet_prerequisite_error_uses_current_stderr(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            ISOLATE_EXTENSIONS + "import sys; "
            "sys.stderr = open('errors.txt', 'w'); "
            "from inspect_ai import Task, eval; "
            "from inspect_ai.dataset import Sample; "
            "eval(Task(dataset=[Sample(input='hi')]), "
            "model='mockllm/model', cost_limit=1, display='none')",
        ],
        cwd=tmp_path,
        env={**os.environ, "INSPECT_EVAL_CTL_SERVER": "false"},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 1
    assert result.stdout == result.stderr == ""
    assert "cost_limit requires cost data" in (tmp_path / "errors.txt").read_text()


@pytest.mark.parametrize("args", [["--display", "plain"], ["--no-ansi"]])
def test_nonquiet_prerequisite_error_keeps_rendering(
    args: list[str], tmp_path: Path
) -> None:
    result = subprocess.run(
        [
            sys.executable,
            *CLI_ARGS,
            "eval",
            "missing.py",
            "--model",
            "mockllm/model",
            *args,
        ],
        cwd=tmp_path,
        env={**os.environ, "INSPECT_EVAL_CTL_SERVER": "false"},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 1
    assert "No inspect tasks were found" in result.stdout
    assert result.stderr == ""
    assert "\x1b" not in result.stdout


def test_successful_quiet_eval_stays_silent(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            ISOLATE_EXTENSIONS + "from inspect_ai import Task, eval; "
            "from inspect_ai.dataset import Sample; "
            "eval(Task(dataset=[Sample(input='hi')]), "
            "model='mockllm/model', display='none')",
        ],
        cwd=tmp_path,
        env={**os.environ, "INSPECT_EVAL_CTL_SERVER": "false"},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == result.stderr == ""


def _retry_error(cause: BaseException, *, chain: bool = True) -> RetryError:
    attempt: Future = Future(1)
    attempt.set_exception(cause)
    error = RetryError(attempt)
    if chain:
        error.__cause__ = cause
    return error


def test_exception_message_plain_error_unchanged() -> None:
    assert exception_message(ValueError("boom")) == "ValueError('boom')"
    assert exception_message(PrerequisiteError("install x")) == "install x"


def test_exception_message_unwraps_retry_error() -> None:
    error = _retry_error(ValueError("429 RESOURCE_EXHAUSTED: quota exceeded"))
    message = exception_message(error)
    assert "429 RESOURCE_EXHAUSTED" in message
    assert "RetryError" not in message


def test_exception_message_unwraps_nested_retry_error() -> None:
    inner = _retry_error(ValueError("429 RESOURCE_EXHAUSTED"))
    outer = _retry_error(inner)
    assert "429 RESOURCE_EXHAUSTED" in exception_message(outer)


def test_exception_message_retry_error_without_cause() -> None:
    error = _retry_error(ValueError("429 RESOURCE_EXHAUSTED"), chain=False)
    assert "429 RESOURCE_EXHAUSTED" in exception_message(error)


class _ProviderClientError(Exception):
    """Google-shaped provider error: code/status separate from message."""

    def __init__(self, message: str | None) -> None:
        self.code = 429
        self.status = "RESOURCE_EXHAUSTED"
        self.message = message
        self.details = {
            "error": {
                "status": self.status,
                "details": [
                    {
                        "violations": [
                            {
                                "quotaMetric": "generativelanguage.googleapis.com/"
                                "generate_content_free_tier_requests",
                                "quotaValue": "15",
                            }
                        ]
                    }
                ],
            }
        }
        super().__init__(f"{self.code} {self.status}. {self.details}")


def test_exception_message_retry_preserves_code_status_and_quota() -> None:
    error = _retry_error(
        _ProviderClientError("You exceeded your current quota, limit 15/min")
    )
    assert exception_message(error) == (
        "429 RESOURCE_EXHAUSTED: You exceeded your current quota, limit 15/min"
    )


@pytest.mark.parametrize("message", [None, "", "  "])
def test_exception_message_retry_missing_provider_message(
    message: str | None,
) -> None:
    text = exception_message(_retry_error(_ProviderClientError(message)))
    assert text.strip()
    assert "429 RESOURCE_EXHAUSTED" in text
    assert "quota" in text.lower()
    assert "RetryError" not in text


def test_exception_message_retry_empty_text_fallback_keeps_details() -> None:
    error = _ProviderClientError(None)
    error.args = ()
    text = exception_message(_retry_error(error))
    assert text.startswith("429 RESOURCE_EXHAUSTED:")
    assert "quota" in text.lower()

    del error.code, error.status
    text = exception_message(_retry_error(error))
    assert "quota" in text.lower()


def test_exception_message_retry_code_not_matched_inside_number() -> None:
    error = _retry_error(_ProviderClientError("limit 14290/min quota exceeded"))
    assert exception_message(error).startswith("429 RESOURCE_EXHAUSTED:")


def test_exception_message_missing_message_is_nonempty() -> None:
    # ordinary formatting is stable when a message exists, but a missing
    # message must not produce empty/None saved error text
    assert exception_message(_ProviderClientError(None)).strip()
    assert exception_message(_retry_error(ValueError())) == "ValueError()"
