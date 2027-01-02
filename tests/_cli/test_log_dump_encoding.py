"""Regression tests for `inspect log dump` writing non-UTF-8 output.

See https://github.com/UKGovernmentBEIS/inspect_ai/issues/6686: on a non-UTF-8
locale (simulated here with `CliRunner(charset="cp949")`, which reproduces
regardless of host OS or locale since the codec itself is what matters),
`dump_command` uses `print()`, which re-encodes the already-UTF-8 JSON text
with the locale charset instead of writing UTF-8 bytes.
"""

from pathlib import Path

from click.testing import CliRunner

from inspect_ai import Task, eval
from inspect_ai._cli.log import log_command
from inspect_ai.dataset import Sample


def test_log_dump_non_ascii_is_utf8_under_non_utf8_locale(tmp_path: Path) -> None:
    log = eval(
        Task(dataset=[Sample(input="수도는 어디인가요?", target="서울")]),
        model="mockllm/model",
        log_dir=tmp_path.as_posix(),
        display="none",
    )[0]

    result = CliRunner(charset="cp949").invoke(log_command, ["dump", log.location])

    assert result.exit_code == 0, result.output
    try:
        result.stdout_bytes.decode("utf-8")
    except UnicodeDecodeError as e:
        raise AssertionError(
            f"dump output is not valid UTF-8 (encoded with locale charset): {e}"
        ) from e


def test_log_dump_emoji_does_not_crash_under_non_utf8_locale(tmp_path: Path) -> None:
    log = eval(
        Task(dataset=[Sample(input="수도는 어디인가요? \U0001f389", target="서울")]),
        model="mockllm/model",
        log_dir=tmp_path.as_posix(),
        display="none",
    )[0]

    result = CliRunner(charset="cp949").invoke(log_command, ["dump", log.location])

    assert result.exit_code == 0, f"dump crashed under cp949 locale: {result.exception}"
