import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from click.testing import CliRunner

from inspect_ai import Task, eval
from inspect_ai._cli.info import info_command
from inspect_ai._cli.log import _TS_MONO_APP, log_command, view_type_resource
from inspect_ai.dataset import Sample
from inspect_ai.scorer import match

_submodule_missing = not (_TS_MONO_APP / "src").exists()


@pytest.mark.skipif(_submodule_missing, reason="ts-mono submodule not initialized")
def test_view_type_resource():
    ts_types = view_type_resource("generated.ts")
    assert isinstance(ts_types, str)
    assert "auto-generated" in ts_types


def _cli_json(command: Any, args: list[str]) -> Any:
    result = CliRunner().invoke(command, args)
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def test_log_schema_validates_logs(tmp_path: Path) -> None:
    log = eval(
        Task(dataset=[Sample(input="2+2", target="4")], scorer=match()),
        model="mockllm/model",
        log_dir=tmp_path.as_posix(),
        display="none",
    )[0]
    header = _cli_json(log_command, ["dump", "--header-only", log.location])

    validator = jsonschema.Draft202012Validator(_cli_json(log_command, ["schema"]))

    assert validator.is_valid(header)
    assert not validator.is_valid({**header, "status": "not-a-status"})
    assert not validator.is_valid({**header, "eval": 42})
    assert not validator.is_valid(
        {**header, "eval": {**header["eval"], "created": None}}
    )


def test_info_log_schema_matches_log_schema() -> None:
    assert _cli_json(info_command, ["log-schema"]) == _cli_json(log_command, ["schema"])
