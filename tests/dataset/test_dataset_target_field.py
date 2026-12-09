import logging
from pathlib import Path

import pytest

from inspect_ai.dataset import FieldSpec, csv_dataset
from inspect_ai.dataset._util import record_to_sample_fn


def test_missing_target_field_warns_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "data.csv"
    path.write_text("input,answer\n2+2,4\n3+3,6\n")

    with caplog.at_level(logging.WARNING, logger="inspect_ai.dataset._util"):
        dataset = csv_dataset(str(path), FieldSpec(target="gold"))

    assert [sample.target for sample in dataset] == ["", ""]
    messages = [r.getMessage() for r in caplog.records if "target" in r.getMessage()]
    assert len(messages) == 1
    assert "'gold'" in messages[0]


@pytest.mark.parametrize(
    "fields, record",
    [
        # targets are optional, so a dataset without the default field is fine
        pytest.param(None, {"input": "a"}, id="default"),
        pytest.param(FieldSpec(input="q"), {"q": "a"}, id="default-in-spec"),
        pytest.param(FieldSpec(target="gold"), {"input": "a", "gold": "b"}, id="read"),
        # the field exists: a row may leave it blank
        pytest.param(FieldSpec(target="gold"), {"input": "a", "gold": ""}, id="blank"),
    ],
)
def test_target_field_does_not_warn(
    fields: FieldSpec | None,
    record: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="inspect_ai.dataset._util"):
        record_to_sample_fn(fields)(record)

    assert not caplog.records
