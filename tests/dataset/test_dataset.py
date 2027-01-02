import csv as csv_module
import functools
import http.server
import inspect
import json as json_module
import os
import random
import threading
from pathlib import Path
from typing import Any, Callable, Type, TypeVar
from unittest.mock import Mock

import numpy as np
import pytest
from pydantic import BaseModel, ValidationError
from test_helpers.utils import skip_if_github_action

from inspect_ai._eval.task.hf import HFFieldSpec
from inspect_ai._util.content import ContentImage
from inspect_ai._util.file import exists, file
from inspect_ai.dataset import (
    Dataset,
    FieldSpec,
    Sample,
    csv_dataset,
    example_dataset,
    file_dataset,
    json_dataset,
)
from inspect_ai.dataset._sources.util import default_dataset_name
from inspect_ai.dataset._util import read_choices
from inspect_ai.model._chat_message import ChatMessageUser
from inspect_ai.util import (
    ArchiveSnapshots,
    CheckpointConfig,
    CheckpointSampleConfig,
    ComposeConfig,
    ComposeService,
    Manual,
    SandboxEnvironmentSpec,
    SandboxEnvironmentType,
    SandboxSnapshotConfig,
    TokenInterval,
    TurnInterval,
)
from inspect_ai.util._checkpoint.config import (
    DEFAULT_CHECKPOINT_TRIGGER,
    merge_checkpoint_configs,
)

T_ds = TypeVar("T_ds")


def test_sample_positional_metadata_compatibility() -> None:
    sample = Sample("x", None, "y", 1, {"difficulty": "easy"})

    assert sample.metadata == {"difficulty": "easy"}


def test_sample_description_is_keyword_only() -> None:
    assert (
        inspect.signature(Sample).parameters["description"].kind
        == inspect.Parameter.KEYWORD_ONLY
    )


@pytest.mark.parametrize(
    "sandbox,expected",
    [
        ("docker", SandboxEnvironmentSpec("docker")),
        (("docker", "compose.yaml"), SandboxEnvironmentSpec("docker", "compose.yaml")),
        (
            SandboxEnvironmentSpec("docker", "compose.yaml"),
            SandboxEnvironmentSpec("docker", "compose.yaml"),
        ),
        (
            SandboxEnvironmentSpec(
                "docker",
                ComposeConfig(services={"default": ComposeService(image="python")}),
            ),
            SandboxEnvironmentSpec(
                "docker",
                ComposeConfig(services={"default": ComposeService(image="python")}),
            ),
        ),
        (None, None),
    ],
)
def test_sample_sandbox_round_trip(
    sandbox: SandboxEnvironmentType | None, expected: SandboxEnvironmentSpec | None
) -> None:
    sample = Sample(input="x", sandbox=sandbox)

    assert sample.sandbox == expected
    assert Sample.model_validate(sample.model_dump()).sandbox == expected
    assert Sample.model_validate_json(sample.model_dump_json()).sandbox == expected


def test_sample_sandbox_reads_legacy_list_form() -> None:
    # logs written while SandboxEnvironmentSpec was a NamedTuple store a list
    sample = Sample.model_validate(
        {"input": "x", "sandbox": ["docker", "compose.yaml"]}
    )

    assert sample.sandbox == SandboxEnvironmentSpec("docker", "compose.yaml")


@pytest.mark.parametrize(
    "sandbox",
    [
        1,
        ["docker"],
        ["docker", "compose.yaml", {"unexpected": "value"}],
        ("docker", "compose.yaml", "extra"),
    ],
)
def test_sample_sandbox_unresolvable_value_raises(sandbox: object) -> None:
    with pytest.raises(ValidationError):
        Sample.model_validate({"input": "x", "sandbox": sandbox})


def test_field_spec_positional_metadata_compatibility() -> None:
    fields = ["difficulty"]

    assert FieldSpec("input", "target", "choices", "id", fields).metadata is fields
    assert HFFieldSpec("input", "target", "choices", "id", fields).metadata is fields


def test_field_descriptions_are_keyword_only() -> None:
    assert (
        inspect.signature(FieldSpec).parameters["description"].kind
        == inspect.Parameter.KEYWORD_ONLY
    )
    assert (
        inspect.signature(HFFieldSpec).parameters["description"].kind
        == inspect.Parameter.KEYWORD_ONLY
    )


# test functions are parameterized by dataset type and input file
csv = (csv_dataset, "samples.csv")
json = (json_dataset, "samples.json")
jsonl = (file_dataset, "samples.jsonl")
dataset_params = [csv, json, jsonl]

dataset_md_params = [
    (param[0], param[1].replace(".", "-md.")) for param in dataset_params
]

dataset_mcq_params = [
    (param[0], param[1].replace(".", "-mcq.")) for param in dataset_params
]

limit_dataset_params = [
    (csv_dataset, ".csv", '"input","target"\n"a","1"\n"b","2"\n'),
    (
        json_dataset,
        ".json",
        json_module.dumps(
            [{"input": "a", "target": "1"}, {"input": "b", "target": "2"}]
        ),
    ),
]


def test_csv_dataset_name_is_not_last_column(tmp_path: Path) -> None:
    path = tmp_path / "arithmetic.csv"
    path.write_text("input,target,category\n1+1?,2,easy\n2+2?,4,easy\n")
    assert csv_dataset(str(path), name="x").name == "x"
    assert csv_dataset(str(path)).name == "arithmetic"


@pytest.mark.parametrize(
    ("suffix", "reader", "file_argument"),
    [
        (".csv", "csv_dataset", "csv_file"),
        (".tsv", "csv_dataset", "csv_file"),
        (".tab", "csv_dataset", "csv_file"),
        (".json", "json_dataset", "json_file"),
        (".jsonl", "json_dataset", "json_file"),
    ],
)
def test_file_dataset_url_query_uses_path_extension(
    suffix: str,
    reader: str,
    file_argument: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = f"https://example.test/dataset{suffix}?signature=abc123"
    expected = object()
    mock_reader = Mock(return_value=expected)
    monkeypatch.setattr(f"inspect_ai.dataset._sources.file.{reader}", mock_reader)

    assert file_dataset(url) is expected
    assert mock_reader.call_args.kwargs[file_argument] == url


@pytest.mark.parametrize(
    ("file", "reader", "file_argument"),
    [
        (r"C:\Users\alice\run#1\data.csv", "csv_dataset", "csv_file"),
        ("s3://my-bucket/run#1/data.json", "json_dataset", "json_file"),
        ("s3://my-bucket/run?v=1/data.jsonl", "json_dataset", "json_file"),
        ("/tmp/dir?x/data.tsv", "csv_dataset", "csv_file"),
    ],
)
def test_file_dataset_hash_or_question_in_earlier_segment(
    file: str,
    reader: str,
    file_argument: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = object()
    mock_reader = Mock(return_value=expected)
    monkeypatch.setattr(f"inspect_ai.dataset._sources.file.{reader}", mock_reader)

    assert file_dataset(file) is expected
    assert mock_reader.call_args.kwargs[file_argument] == file


@pytest.mark.parametrize(
    ("address", "contents"),
    [
        (
            "http://example.test/data.json?download=copy.csv",
            '[{"input":"hello","target":"world"}]',
        ),
        (
            "https://example.test/data.json#copy.tsv",
            '[{"input":"hello","target":"world"}]',
        ),
        (
            "https://example.test/data.tsv?next=/copy.csv",
            "input\ttarget\nhello\tworld\n",
        ),
        ("https://example.test/data.csv#copy.tab", "input,target\nhello,world\n"),
    ],
)
def test_file_dataset_conflicting_url_suffix(
    address: str, contents: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "records"
    source.write_text(contents, encoding="utf-8")

    def open_local(url: str, *args: Any, **kwargs: Any) -> Any:
        assert url == address
        return file(str(source), *args, **kwargs)

    monkeypatch.setattr("inspect_ai.dataset._sources.json.file", open_local)
    monkeypatch.setattr("inspect_ai.dataset._sources.csv.file", open_local)
    dataset = file_dataset(address)
    assert len(dataset) == 1
    assert dataset[0].input == "hello"
    assert dataset[0].target == "world"


def test_file_dataset_rejects_unknown_url_path_before_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opener = Mock(side_effect=AssertionError("unexpected open"))
    monkeypatch.setattr("inspect_ai.dataset._sources.csv.file", opener)
    monkeypatch.setattr("inspect_ai.dataset._sources.json.file", opener)
    with pytest.raises(
        ValueError, match=r"No dataset reader for file with extension \.txt"
    ):
        file_dataset("https://example.test/data.txt?download=copy.csv")


@pytest.mark.parametrize(
    ("address", "contents"),
    [
        (
            "s3://my-bucket/data.csv?versionId=abc123",
            "input,target\nhello,world\n",
        ),
        (
            "s3://my-bucket/data.csv?versionId=copy.json",
            "input,target\nhello,world\n",
        ),
        (
            "s3://my-bucket/run#1/data.tsv?versionId=abc123",
            "input\ttarget\nhello\tworld\n",
        ),
    ],
)
def test_file_dataset_s3_version_selector(
    address: str, contents: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "records"
    source.write_text(contents, encoding="utf-8")

    def open_local(url: str, *args: Any, **kwargs: Any) -> Any:
        assert url == address
        return file(str(source), *args, **kwargs)

    monkeypatch.setattr("inspect_ai.dataset._sources.json.file", open_local)
    monkeypatch.setattr("inspect_ai.dataset._sources.csv.file", open_local)
    dataset = file_dataset(address)
    assert len(dataset) == 1
    assert dataset[0].input == "hello"
    assert dataset[0].target == "world"


def test_file_dataset_rejects_unknown_s3_key_before_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opener = Mock(side_effect=AssertionError("unexpected open"))
    monkeypatch.setattr("inspect_ai.dataset._sources.csv.file", opener)
    monkeypatch.setattr("inspect_ai.dataset._sources.json.file", opener)
    with pytest.raises(
        ValueError, match=r"No dataset reader for file with extension \.txt"
    ):
        file_dataset("s3://my-bucket/data.txt?versionId=copy.csv")


def test_file_dataset_reads_csv_under_hash_directory(tmp_path: Path) -> None:
    hash_dir = tmp_path / "dir#1"
    hash_dir.mkdir()
    csv_file = hash_dir / "data.csv"
    csv_file.write_text("input,target\nhello,world\n", encoding="utf-8")

    dataset = file_dataset(str(csv_file))

    assert len(dataset) == 1
    assert dataset[0].input == "hello"


@pytest.mark.parametrize(
    ("suffix", "delimiter"),
    [(".csv", None), (".tsv", "\t"), (".tab", "\t")],
)
def test_file_dataset_delimiter_by_extension(
    suffix: str, delimiter: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_reader = Mock(return_value=object())
    monkeypatch.setattr("inspect_ai.dataset._sources.file.csv_dataset", mock_reader)

    file_dataset(f"dataset{suffix}", fieldnames=["input", "target"])

    kwargs = mock_reader.call_args.kwargs
    assert kwargs["delimiter"] == delimiter
    assert kwargs["fieldnames"] == ["input", "target"]


@pytest.mark.parametrize("suffix", [".tsv", ".tab", ".TSV"])
def test_file_dataset_reads_tab_delimited(tmp_path: Path, suffix: str) -> None:
    tsv_file = tmp_path / f"data{suffix}"
    tsv_file.write_text('input\ttarget\n"hello, world"\tA\nfoo\tbar\n')

    dataset = file_dataset(str(tsv_file))

    assert len(dataset) == 2
    assert dataset[0].input == "hello, world"
    assert dataset[0].target == "A"
    assert dataset[1].input == "foo"


def test_file_dataset_tab_delimited_without_header(tmp_path: Path) -> None:
    tsv_file = tmp_path / "data.tsv"
    tsv_file.write_text("hello\tA\n")

    dataset = file_dataset(str(tsv_file), fieldnames=["input", "target"])

    assert len(dataset) == 1
    assert dataset[0].input == "hello"
    assert dataset[0].target == "A"


def test_file_dataset_csv_honors_dialect_delimiter(tmp_path: Path) -> None:
    csv_file = tmp_path / "data.csv"
    csv_file.write_text("input\ttarget\nhello\tA\n")

    dataset = file_dataset(str(csv_file), dialect="excel-tab")

    assert len(dataset) == 1
    assert dataset[0].input == "hello"
    assert dataset[0].target == "A"


def test_file_dataset_has_no_delimiter_parameter() -> None:
    # custom delimiters belong to csv_dataset(); file_dataset() only
    # defaults by extension
    assert "delimiter" not in inspect.signature(file_dataset).parameters


# test reading a dataset using default configuration
@pytest.mark.parametrize("type,file", dataset_params)
def test_dataset(type: Type[T_ds], file: str) -> None:
    dataset: Dataset = type.__call__(dataset_path(file))
    assert_sample(dataset[0])


# test reading a dataset with an explicit fields specification
@pytest.mark.parametrize("type,file", dataset_params)
def test_dataset_fields(type: Type[T_ds], file: str) -> None:
    dataset: Dataset = type.__call__(
        dataset_path(file), sample_fields=sample_field_spec
    )
    assert_sample(dataset[0])
    assert isinstance(dataset[0].sandbox, BaseModel)
    assert dataset[0].sandbox.type == "docker"


# test reading a dataset with a custom data_to_sample function
@pytest.mark.parametrize("type,file", dataset_params)
def test_dataset_fields_fn(type: Type[T_ds], file: str) -> None:
    dataset: Dataset = type.__call__(
        dataset_path(file),
        sample_fields=data_to_sample,
    )
    assert len(dataset) == 1
    assert_sample(dataset[0])


@pytest.mark.parametrize("type,file", dataset_params)
def test_dataset_multiple_samples_fn(type: Type[T_ds], file: str):
    dataset: Dataset = type.__call__(
        dataset_path(file),
        sample_fields=data_to_sample_multiple,
    )
    assert len(dataset) == 2


@pytest.mark.parametrize("type,suffix,contents", limit_dataset_params)
@pytest.mark.parametrize("limit,expected", [(None, 2), (0, 0), (1, 1)])
def test_dataset_limit(
    type: Type[T_ds],
    suffix: str,
    contents: str,
    limit: int | None,
    expected: int,
    tmp_path: Path,
) -> None:
    dataset_file = tmp_path / f"dataset{suffix}"
    dataset_file.write_text(contents)

    dataset: Dataset = type.__call__(str(dataset_file), limit=limit)

    assert len(dataset) == expected


# test reading metadata field
@pytest.mark.parametrize("type,file", dataset_md_params)
def test_dataset_metadata(type: Type[T_ds], file: str) -> None:
    sample_fields = (
        FieldSpec(metadata=["name", "age", "foo"]) if file.endswith(".json") else None
    )
    dataset: Dataset = type.__call__(dataset_path(file), sample_fields=sample_fields)
    assert dataset[0].metadata and dataset[0].metadata.get("foo") == "bar"


# test pydantic metadata handling
@pytest.mark.parametrize("type,file", dataset_md_params)
def test_dataset_metadata_pydantic(type: Type[T_ds], file: str) -> None:
    class Metadata(BaseModel, frozen=True):
        name: str
        age: int
        foo: str

    dataset: Dataset = type.__call__(
        dataset_path(file), sample_fields=FieldSpec(metadata=Metadata)
    )
    assert dataset[0].metadata and dataset[0].metadata.get("foo") == "bar"
    metadata = dataset[0].metadata_as(Metadata)
    assert metadata.name == "jim"
    assert metadata.age == 42
    assert metadata.foo == "bar"

    class MetadataSlice(BaseModel, frozen=True):
        foo: str

    dataset = type.__call__(
        dataset_path(file), sample_fields=FieldSpec(metadata=MetadataSlice)
    )
    metadata_slice = dataset[0].metadata_as(MetadataSlice)
    assert metadata_slice.foo == "bar"

    class MetadataInvalid(BaseModel, frozen=True):
        x: int
        y: int

    with pytest.raises(ValueError):
        dataset = type.__call__(
            dataset_path(file), sample_fields=FieldSpec(metadata=MetadataInvalid)
        )

    class MetadataNotFrozen(BaseModel):
        name: str
        age: int
        foo: str

    with pytest.raises(ValueError):
        dataset = type.__call__(
            dataset_path(file), sample_fields=FieldSpec(metadata=MetadataNotFrozen)
        )


# test shuffling choices
@pytest.mark.parametrize("type,file", dataset_mcq_params)
def test_dataset_shuffle_choices_true_uses_no_seed(type: Type[T_ds], file: str) -> None:
    dataset_1, dataset_2 = [
        type.__call__(dataset_path(file), shuffle_choices=True) for _ in range(2)
    ]
    assert dataset_1[0].choices != dataset_2[0].choices


# test explicitly not shuffling choices
@pytest.mark.parametrize("type,file", dataset_mcq_params)
def test_dataset_shuffle_choices_false_does_not_shuffle(
    type: Type[T_ds], file: str
) -> None:
    dataset_1, dataset_2 = [
        type.__call__(dataset_path(file), shuffle_choices=False) for _ in range(2)
    ]
    assert dataset_1[0].choices == dataset_2[0].choices


SHUFFLE_RECORDS = [{"input": f"q{i}", "target": f"a{i}"} for i in range(10)]

shuffle_dataset_params = [
    (csv_dataset, ".csv"),
    (json_dataset, ".json"),
    (json_dataset, ".jsonl"),
    (file_dataset, ".csv"),
    (file_dataset, ".jsonl"),
]


def write_shuffle_dataset(tmp_path: Path, suffix: str) -> str:
    dataset_file = tmp_path / f"dataset{suffix}"
    if suffix == ".csv":
        with open(dataset_file, "w", newline="") as f:
            writer = csv_module.DictWriter(f, fieldnames=["input", "target"])
            writer.writeheader()
            writer.writerows(SHUFFLE_RECORDS)
    elif suffix == ".json":
        dataset_file.write_text(json_module.dumps(SHUFFLE_RECORDS))
    else:
        dataset_file.write_text(
            "\n".join(json_module.dumps(record) for record in SHUFFLE_RECORDS)
        )
    return str(dataset_file)


def seeded_shuffle_inputs(seed: int) -> list[str]:
    inputs = [record["input"] for record in SHUFFLE_RECORDS]
    random.Random(seed).shuffle(inputs)
    return inputs


@pytest.mark.parametrize("type,suffix", shuffle_dataset_params)
@pytest.mark.parametrize("seed", [0, 7])
def test_dataset_shuffle_int_is_seed(
    type: Type[T_ds], suffix: str, seed: int, tmp_path: Path
) -> None:
    dataset_file = write_shuffle_dataset(tmp_path, suffix)

    dataset: Dataset = type.__call__(dataset_file, shuffle=seed)

    assert [sample.input for sample in dataset] == seeded_shuffle_inputs(seed)
    assert dataset.shuffled is True


@pytest.mark.parametrize("type,suffix", shuffle_dataset_params)
def test_dataset_shuffle_true_with_seed_unchanged(
    type: Type[T_ds], suffix: str, tmp_path: Path
) -> None:
    dataset_file = write_shuffle_dataset(tmp_path, suffix)

    dataset: Dataset = type.__call__(dataset_file, shuffle=True, seed=7)

    assert [sample.input for sample in dataset] == seeded_shuffle_inputs(7)
    assert dataset.shuffled is True


@pytest.mark.parametrize("type,suffix", shuffle_dataset_params)
def test_dataset_shuffle_false_ignores_seed(
    type: Type[T_ds], suffix: str, tmp_path: Path
) -> None:
    dataset_file = write_shuffle_dataset(tmp_path, suffix)

    dataset: Dataset = type.__call__(dataset_file, shuffle=False, seed=7)

    assert [sample.input for sample in dataset] == [
        record["input"] for record in SHUFFLE_RECORDS
    ]
    assert dataset.shuffled is False


@pytest.mark.parametrize("type,suffix", shuffle_dataset_params)
@pytest.mark.parametrize("shuffle,seed", [(0, 0), (7, 7), (7, 3)])
def test_dataset_shuffle_int_with_seed_raises(
    type: Type[T_ds], suffix: str, shuffle: int, seed: int, tmp_path: Path
) -> None:
    dataset_file = write_shuffle_dataset(tmp_path, suffix)

    with pytest.raises(ValueError, match="seed"):
        type.__call__(dataset_file, shuffle=shuffle, seed=seed)


@pytest.mark.parametrize("type,suffix", shuffle_dataset_params)
def test_dataset_shuffle_numpy_values(
    type: Type[T_ds], suffix: str, tmp_path: Path
) -> None:
    dataset_file = write_shuffle_dataset(tmp_path, suffix)
    unshuffled = [record["input"] for record in SHUFFLE_RECORDS]

    int_seed: Dataset = type.__call__(dataset_file, shuffle=np.int64(7))
    flag_true: Dataset = type.__call__(dataset_file, shuffle=np.bool_(True), seed=7)
    flag_false: Dataset = type.__call__(dataset_file, shuffle=np.bool_(False), seed=7)

    assert [sample.input for sample in int_seed] == seeded_shuffle_inputs(7)
    assert [sample.input for sample in flag_true] == seeded_shuffle_inputs(7)
    assert [sample.input for sample in flag_false] == unshuffled
    assert flag_false.shuffled is False


@pytest.mark.parametrize("type,suffix", shuffle_dataset_params)
def test_dataset_shuffle_none_does_not_shuffle(
    type: Type[T_ds], suffix: str, tmp_path: Path
) -> None:
    dataset_file = write_shuffle_dataset(tmp_path, suffix)

    dataset: Dataset = type.__call__(dataset_file, shuffle=None)

    assert [sample.input for sample in dataset] == [
        record["input"] for record in SHUFFLE_RECORDS
    ]
    assert dataset.shuffled is False


@pytest.mark.parametrize("type,suffix", shuffle_dataset_params)
def test_dataset_shuffle_negative_int_raises(
    type: Type[T_ds], suffix: str, tmp_path: Path
) -> None:
    dataset_file = write_shuffle_dataset(tmp_path, suffix)

    with pytest.raises(ValueError, match="non-negative"):
        type.__call__(dataset_file, shuffle=-1)


@pytest.mark.parametrize("type,suffix", shuffle_dataset_params)
@pytest.mark.parametrize("shuffle", ["true", 1.5])
def test_dataset_shuffle_invalid_type_raises(
    type: Type[T_ds], suffix: str, shuffle: object, tmp_path: Path
) -> None:
    dataset_file = write_shuffle_dataset(tmp_path, suffix)

    with pytest.raises(TypeError, match="shuffle"):
        type.__call__(dataset_file, shuffle=shuffle)


@skip_if_github_action
def test_dataset_read_id() -> None:
    dataset = example_dataset(
        "biology_qa",
        FieldSpec(input="question", target="answer", id="id"),
    )
    assert dataset[0].id == "q1"


def test_example_dataset_not_found() -> None:
    with pytest.raises(ValueError):
        example_dataset("not_found")


def test_dataset_image_paths() -> None:
    dataset = json_dataset(dataset_path("images.jsonl"))
    sample = dataset[0]
    assert not isinstance(sample.input, str)
    assert isinstance(sample.input[0], ChatMessageUser)
    assert isinstance(sample.input[0].content[1], ContentImage)
    image = Path(sample.input[0].content[1].image)
    assert image.exists()


def test_dataset_image_paths_file_uri() -> None:
    # dataset locations that are filesystem URIs should keep their scheme and
    # still resolve relative sample files against the dataset's parent dir
    dataset = json_dataset(Path(dataset_path("images.jsonl")).resolve().as_uri())
    assert dataset.location is not None
    assert dataset.location.startswith("file://")
    sample = dataset[0]
    assert not isinstance(sample.input, str)
    assert isinstance(sample.input[0], ChatMessageUser)
    content = sample.input[0].content[1]
    assert isinstance(content, ContentImage)
    assert content.image.startswith("file://")
    assert exists(content.image)


@pytest.mark.parametrize(
    ("url_tail", "content_suffix"),
    [
        ("data.jsonl?download=1", ".jsonl"),
        ("data.JSONL?download=1", ".jsonl"),
        ("data.jsonl#samples", ".jsonl"),
        ("data.json?download=data.jsonl", ".json"),
    ],
)
def test_dataset_reader_selected_from_url_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    url_tail: str,
    content_suffix: str,
) -> None:
    # a query string or fragment must not pick the reader: JSONL then failed
    # with "Extra data", JSON with "line does not match requested type"
    records = [{"input": "q1", "target": "a1"}, {"input": "q2", "target": "a2"}]
    dataset_file = tmp_path / f"data{content_suffix}"
    if content_suffix == ".jsonl":
        dataset_file.write_text(
            "\n".join(json_module.dumps(record) for record in records)
        )
    else:
        dataset_file.write_text(json_module.dumps(records))

    opened: dict[str, Any] = {}

    # the URL has no host to reach, so serve the local file for it

    def open_local(url: str, *args: Any, **kwargs: Any) -> Any:
        opened["url"] = url
        return file(str(dataset_file), *args, **kwargs)

    monkeypatch.setattr("inspect_ai.dataset._sources.json.file", open_local)

    url = f"http://localhost:8000/{url_tail}"
    dataset = json_dataset(url)

    assert len(dataset) == 2
    assert dataset[0].input == "q1"
    assert dataset[1].input == "q2"
    # the URL reaches the filesystem untouched, so a signed query survives it
    assert opened["url"] == url


def test_dataset_reader_selected_for_local_path_with_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a drive letter reads as a URL scheme, so deriving the extension from
    # urlparse().path alone would cut the path at "#" and pick the JSON reader
    # for a local JSONL file that main reads correctly
    records = [{"input": "q1", "target": "a1"}, {"input": "q2", "target": "a2"}]
    dataset_file = tmp_path / "data.jsonl"
    dataset_file.write_text("\n".join(json_module.dumps(r) for r in records))

    monkeypatch.setattr(
        "inspect_ai.dataset._sources.json.file",
        lambda url, *args, **kwargs: file(str(dataset_file), *args, **kwargs),
    )

    dataset = json_dataset(r"C:\data\run#3\data.jsonl")

    assert len(dataset) == 2
    assert dataset[0].input == "q1"


def test_dataset_reader_selected_for_file_uri_with_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # fsspec strips the scheme from a file:// URI and keeps "#" and "?" in the
    # path, so they are path characters here, not URL delimiters: parsing them
    # off cut the path to "/tmp/run" and picked the JSON reader for a JSONL file
    records = [{"input": "q1", "target": "a1"}, {"input": "q2", "target": "a2"}]
    dataset_file = tmp_path / "data.jsonl"
    dataset_file.write_text("\n".join(json_module.dumps(r) for r in records))

    opened: dict[str, Any] = {}

    def open_local(url: str, *args: Any, **kwargs: Any) -> Any:
        opened["url"] = url
        return file(str(dataset_file), *args, **kwargs)

    monkeypatch.setattr("inspect_ai.dataset._sources.json.file", open_local)

    url = "file:///tmp/run#3/data.jsonl"
    dataset = json_dataset(url)

    assert len(dataset) == 2
    assert dataset[0].input == "q1"
    assert opened["url"] == url


def test_dataset_empty_string_files_not_resolved(tmp_path: Path) -> None:
    # empty-string files/setup values are literal contents, and must not be
    # resolved against the dataset's parent directory (which exists, so would
    # replace the value with a directory path and later copy that whole
    # directory into the sandbox)
    dataset_file = tmp_path / "dataset.jsonl"
    dataset_file.write_text(
        json_module.dumps(
            {
                "input": "Say hello",
                "target": "hello",
                "files": {"submission/report.md": ""},
                "setup": "",
                "sandbox": ["docker", ""],
            }
        )
        + "\n"
    )
    sample = json_dataset(
        dataset_file.as_posix(),
        FieldSpec(sandbox="sandbox", files="files", setup="setup"),
    )[0]
    assert sample.files == {"submission/report.md": ""}
    assert sample.setup == ""
    assert sample.sandbox is not None and sample.sandbox.config == ""


@pytest.mark.parametrize("suffix", [".json", ".jsonl"])
@pytest.mark.parametrize("role", ["system", "user", "assistant", "tool"])
def test_json_dataset_message_metadata(tmp_path: Path, suffix: str, role: str) -> None:
    nested = {"labels": {"difficulty": "hard"}}
    record = {
        "input": [
            {"role": role, "content": "a", "metadata": nested},
            {"role": role, "content": "b", "metadata": {}},
            {"role": role, "content": "c", "metadata": None},
            {"role": role, "content": "d"},
        ],
        "metadata": {"split": "test"},
    }
    path = tmp_path / f"messages{suffix}"
    path.write_text(json_module.dumps([record] if suffix == ".json" else record))

    sample = json_dataset(str(path))[0]
    assert isinstance(sample.input, list)
    assert [message.metadata for message in sample.input] == [nested, {}, None, None]
    assert sample.metadata == {"split": "test"}


@pytest.mark.parametrize("metadata", ["invalid", []])
def test_json_dataset_invalid_message_metadata(
    tmp_path: Path, metadata: object
) -> None:
    message = {"role": "user", "content": "question", "metadata": metadata}
    path = tmp_path / "messages.jsonl"
    path.write_text(json_module.dumps({"input": [message]}))

    with pytest.raises(ValidationError, match="metadata"):
        json_dataset(str(path))


def test_dataset_auto_id() -> None:
    dataset = json_dataset(dataset_path("dataset.jsonl"))
    assert all(sample.id is None for sample in dataset)
    dataset = json_dataset(dataset_path("dataset.jsonl"), auto_id=True)
    assert [sample.id for sample in dataset] == [id for id in range(1, 11)]


def test_dataset_nan_target_treated_as_missing() -> None:
    # HuggingFace / pandas-backed sources represent missing string values as
    # float NaN. These must be treated like None (-> ""), not stringified to
    # the literal "nan" (which would silently become the gold answer).
    from inspect_ai.dataset._util import record_to_sample_fn

    rec2sample = record_to_sample_fn(FieldSpec())

    sample = rec2sample({"input": "What is 2+2?", "target": float("nan")})
    assert not isinstance(sample, list)
    assert sample.target == "", (
        f"float NaN target should be treated as missing, got {sample.target!r}"
    )

    # None already handled correctly; keep as a regression guard
    sample_none = rec2sample({"input": "x", "target": None})
    assert not isinstance(sample_none, list)
    assert sample_none.target == ""

    # numeric (non-NaN) targets should still be stringified
    sample_num = rec2sample({"input": "x", "target": 4})
    assert not isinstance(sample_num, list)
    assert sample_num.target == "4"


def test_dataset_nan_fields_treated_as_missing() -> None:
    from inspect_ai.dataset._util import record_to_sample_fn

    rec2sample = record_to_sample_fn(
        FieldSpec(sandbox="sandbox", files="files", setup="setup")
    )

    # NaN input should raise ValueError("No input in dataset")
    with pytest.raises(ValueError, match="No input in dataset"):
        rec2sample({"input": float("nan"), "target": "4"})

    # NaN choices, setup, sandbox, files, metadata, checkpoint should be treated
    # as missing (None). The HuggingFace fake loader path shares this mapper.
    sample = rec2sample(
        {
            "input": "x",
            "target": "y",
            "choices": float("nan"),
            "setup": float("nan"),
            "sandbox": float("nan"),
            "files": float("nan"),
            "metadata": float("nan"),
            "checkpoint": float("nan"),
        }
    )
    assert not isinstance(sample, list)
    assert sample.choices is None, f"expected None for choices, got {sample.choices!r}"
    assert sample.setup is None, f"expected None for setup, got {sample.setup!r}"
    assert sample.sandbox is None, f"expected None for sandbox, got {sample.sandbox!r}"
    assert sample.files is None, f"expected None for files, got {sample.files!r}"
    assert sample.metadata is None, (
        f"expected None for metadata, got {sample.metadata!r}"
    )
    assert sample.checkpoint is None, (
        f"expected None for checkpoint, got {sample.checkpoint!r}"
    )


def _write_checkpoint_records(path: Path, records: list[dict]) -> None:
    if path.suffix == ".jsonl":
        path.write_text("".join(json_module.dumps(r) + "\n" for r in records))
    else:
        path.write_text(json_module.dumps(records))


@pytest.mark.parametrize(
    "loader,suffix",
    [
        (json_dataset, ".json"),
        (json_dataset, ".jsonl"),
        (file_dataset, ".json"),
        (file_dataset, ".jsonl"),
    ],
)
def test_dataset_checkpoint_settings_preserved(
    tmp_path: Path, loader: Callable[[str], Dataset], suffix: str
) -> None:
    # A serialized sample's checkpoint settings must survive default loading, so
    # the real merge sees the sample's zero and empty-list overrides instead of
    # the task defaults.
    sample = Sample(
        input="Run the sample task",
        id="s1",
        metadata={"phase": "train"},
        checkpoint=CheckpointSampleConfig(
            sandbox_paths={
                "default": SandboxSnapshotConfig(paths=[], strategy=ArchiveSnapshots())
            },
            max_consecutive_failures=0,
        ),
    )
    text = sample.model_dump_json()
    dataset_file = tmp_path / f"dataset{suffix}"
    dataset_file.write_text(text + ("\n" if suffix == ".jsonl" else ""))

    loaded = loader(str(dataset_file))[0]
    direct = Sample.model_validate_json(text)
    assert loaded.checkpoint == direct.checkpoint
    assert loaded.id == "s1"
    assert loaded.metadata == {"phase": "train"}

    resolved = merge_checkpoint_configs(
        task=CheckpointConfig(
            trigger=Manual(),
            sandbox_paths={"default": ["/workspace"]},
            max_consecutive_failures=7,
        ),
        sample=loaded.checkpoint,
    )
    assert resolved is not None
    assert resolved.max_consecutive_failures == 0
    assert resolved.sandbox_paths == {"default": []}
    assert resolved.sandbox_strategy_config("default") == ArchiveSnapshots()

    # A sample-only config must not enable checkpointing.
    assert merge_checkpoint_configs(task=None, sample=loaded.checkpoint) is None


@pytest.mark.parametrize("suffix", [".json", ".jsonl"])
@pytest.mark.parametrize(
    "checkpoint",
    [
        pytest.param({}, id="empty-object"),
        pytest.param({"sandbox_paths": {}}, id="empty-sandbox-paths"),
        pytest.param(
            {"max_consecutive_failures": 0, "sandbox_paths": {}},
            id="zero-and-empty-paths",
        ),
    ],
)
def test_dataset_checkpoint_empty_overrides_preserved(
    tmp_path: Path, suffix: str, checkpoint: dict
) -> None:
    dataset_file = tmp_path / f"dataset{suffix}"
    _write_checkpoint_records(dataset_file, [{"input": "x", "checkpoint": checkpoint}])

    loaded = json_dataset(str(dataset_file))[0]
    assert loaded.checkpoint is not None

    resolved = merge_checkpoint_configs(
        task=CheckpointConfig(
            trigger=Manual(), sandbox_paths={"default": ["/workspace"]}
        ),
        sample=loaded.checkpoint,
    )
    assert resolved is not None
    if "sandbox_paths" in checkpoint:
        assert resolved.sandbox_paths == {}
    else:
        assert resolved.sandbox_paths == {"default": ["/workspace"]}
    if checkpoint.get("max_consecutive_failures") == 0:
        assert resolved.max_consecutive_failures == 0


@pytest.mark.parametrize("suffix", [".json", ".jsonl"])
def test_dataset_checkpoint_missing_and_null_are_none(
    tmp_path: Path, suffix: str
) -> None:
    dataset_file = tmp_path / f"dataset{suffix}"
    _write_checkpoint_records(
        dataset_file, [{"input": "x"}, {"input": "x", "checkpoint": None}]
    )

    samples = json_dataset(str(dataset_file))

    assert [sample.checkpoint for sample in samples] == [None, None]


@pytest.mark.parametrize(
    "value", ["not json", "[1, 2]", 5, ["a"], {"max_consecutive_failures": "x"}]
)
def test_dataset_checkpoint_malformed_rejected(value: object) -> None:
    from inspect_ai.dataset._util import record_to_sample_fn

    rec2sample = record_to_sample_fn(FieldSpec())
    with pytest.raises(ValueError, match="checkpoint") as exc_info:
        rec2sample({"input": "x", "checkpoint": value})

    message = str(exc_info.value)
    assert "sample checkpoint configuration" in message
    assert "FieldSpec(checkpoint=None)" in message
    assert 'FieldSpec(checkpoint="<column>")' in message
    assert "custom sample_fields converter" in message


@pytest.mark.parametrize("serialized", [False, True])
def test_dataset_checkpoint_nested_nan_rejected(serialized: bool) -> None:
    from inspect_ai.dataset._util import record_to_sample_fn

    checkpoint = {"max_consecutive_failures": float("nan")}
    # Missing whole configurations are allowed, but invalid settings must match
    # Sample's validation rather than silently falling back to task defaults.
    with pytest.raises(ValueError, match="max_consecutive_failures"):
        Sample.model_validate({"input": "x", "checkpoint": checkpoint})

    value = json_module.dumps(checkpoint) if serialized else checkpoint
    rec2sample = record_to_sample_fn(FieldSpec())
    with pytest.raises(ValueError, match="max_consecutive_failures"):
        rec2sample({"input": "x", "checkpoint": value})


@pytest.mark.parametrize(
    "checkpoint",
    [
        pytest.param({"max_consecutive_failures": "x"}, id="invalid-failure-count"),
        pytest.param(
            {"sandbox_paths": {"default": {"strategy": {"name": "nope"}}}},
            id="unknown-snapshot-strategy",
        ),
    ],
)
def test_dataset_checkpoint_invalid_known_fields_rejected(
    tmp_path: Path, checkpoint: dict
) -> None:
    dataset_file = tmp_path / "data.jsonl"
    _write_checkpoint_records(dataset_file, [{"input": "x", "checkpoint": checkpoint}])

    with pytest.raises(ValueError, match="checkpoint"):
        json_dataset(str(dataset_file))


def test_dataset_checkpoint_field_spec_mapping(tmp_path: Path) -> None:
    dataset_file = tmp_path / "data.jsonl"
    dataset_file.write_text(
        json_module.dumps(
            {
                "question": "2+2",
                "answer": "4",
                # an invalid default checkpoint key must not be consumed once
                # the FieldSpec remaps checkpoint to "ckpt"
                "checkpoint": "not-valid",
                "ckpt": {"max_consecutive_failures": 0},
            }
        )
        + "\n"
    )

    dataset = json_dataset(
        str(dataset_file),
        sample_fields=FieldSpec(input="question", target="answer", checkpoint="ckpt"),
    )

    assert dataset[0].input == "2+2"
    assert dataset[0].target == "4"
    assert dataset[0].checkpoint == CheckpointSampleConfig(max_consecutive_failures=0)


@pytest.mark.parametrize("suffix", ["jsonl", "csv"])
def test_dataset_checkpoint_field_opt_out(tmp_path: Path, suffix: str) -> None:
    # An unrelated "checkpoint" column (here a model checkpoint id) is rejected
    # by default but skipped with FieldSpec(checkpoint=None).
    dataset_file = tmp_path / f"data.{suffix}"
    if suffix == "csv":
        dataset_file.write_text("input,target,checkpoint\n2+2,4,ckpt-0042\n")
        load: Callable[..., Dataset] = csv_dataset
    else:
        _write_checkpoint_records(
            dataset_file, [{"input": "2+2", "target": "4", "checkpoint": "ckpt-0042"}]
        )
        load = json_dataset

    with pytest.raises(ValueError, match="FieldSpec\\(checkpoint=None\\)"):
        load(str(dataset_file))

    sample = load(str(dataset_file), sample_fields=FieldSpec(checkpoint=None))[0]
    assert sample.input == "2+2"
    assert sample.checkpoint is None


def test_dataset_checkpoint_custom_converter_owns_conversion(tmp_path: Path) -> None:
    dataset_file = tmp_path / "data.json"
    dataset_file.write_text(
        json_module.dumps([{"input": "x", "target": "y", "checkpoint": "not-valid"}])
    )

    def to_sample(_record: dict) -> Sample:
        # A custom converter owns conversion; the loader must neither parse nor
        # reject the record's invalid checkpoint field.
        return Sample(
            input="chosen",
            checkpoint=CheckpointSampleConfig(max_consecutive_failures=0),
        )

    dataset = json_dataset(str(dataset_file), sample_fields=to_sample)

    assert dataset[0].input == "chosen"
    assert dataset[0].checkpoint == CheckpointSampleConfig(max_consecutive_failures=0)


def test_dataset_checkpoint_merge_precedence_preserved() -> None:
    from inspect_ai.dataset._util import record_to_sample_fn

    loaded = record_to_sample_fn(FieldSpec())(
        {"input": "x", "checkpoint": {"max_consecutive_failures": 3}}
    )
    assert not isinstance(loaded, list)

    eval_wins = merge_checkpoint_configs(
        task=CheckpointConfig(trigger=Manual(), max_consecutive_failures=7),
        sample=loaded.checkpoint,
        eval_=CheckpointConfig(max_consecutive_failures=9),
    )
    assert eval_wins is not None and eval_wins.max_consecutive_failures == 9

    sample_wins = merge_checkpoint_configs(
        task=CheckpointConfig(trigger=Manual(), max_consecutive_failures=7),
        sample=loaded.checkpoint,
    )
    assert sample_wins is not None and sample_wins.max_consecutive_failures == 3


@pytest.mark.parametrize(
    "trigger",
    [TokenInterval(every=500_000), TurnInterval(every=500_000)],
    ids=["token", "turn"],
)
def test_dataset_checkpoint_serialized_trigger_rejected(
    tmp_path: Path, trigger: TokenInterval | TurnInterval
) -> None:
    # Both serialize to {"every": 500000}; loading either would pick
    # TurnInterval and override the task's trigger.
    sample = Sample(
        input="x",
        checkpoint=CheckpointSampleConfig(trigger=trigger, max_consecutive_failures=0),
    )
    dataset_file = tmp_path / "dataset.jsonl"
    dataset_file.write_text(sample.model_dump_json() + "\n")

    with pytest.raises(ValueError, match="cannot set the checkpoint 'trigger'") as exc:
        json_dataset(str(dataset_file))

    # The record parsed fine, so the refusal must not read as a parse error or
    # suggest remapping the column.
    message = str(exc.value)
    assert "Could not parse" not in message
    assert "FieldSpec(checkpoint=" not in message


def test_dataset_checkpoint_token_trigger_not_read_as_turn(tmp_path: Path) -> None:
    sample = Sample(
        input="x",
        checkpoint=CheckpointSampleConfig(trigger=TokenInterval(every=500_000)),
    )
    dataset_file = tmp_path / "dataset.jsonl"
    dataset_file.write_text(sample.model_dump_json() + "\n")

    try:
        loaded = json_dataset(str(dataset_file))[0]
    except ValueError:
        return
    assert loaded.checkpoint is not None
    assert loaded.checkpoint.trigger == TokenInterval(every=500_000)


@pytest.mark.parametrize("serialized", [False, True], ids=["dict", "json-string"])
@pytest.mark.parametrize(
    "trigger",
    [
        pytest.param({"every": 500_000}, id="int-every"),
        pytest.param({"kind": "token", "every": 500_000}, id="tagged-token"),
        pytest.param({"every": 1.5}, id="float-every"),
        pytest.param({}, id="empty"),
        pytest.param({"percent": 25}, id="unknown-fields"),
        pytest.param({"every": [1]}, id="malformed-every"),
        pytest.param("token", id="string"),
        pytest.param(5, id="number"),
    ],
)
def test_dataset_checkpoint_trigger_values_rejected(
    trigger: object, serialized: bool
) -> None:
    from inspect_ai.dataset._util import record_to_sample_fn

    checkpoint = {"trigger": trigger, "max_consecutive_failures": 0}
    value = json_module.dumps(checkpoint) if serialized else checkpoint
    with pytest.raises(ValueError, match="cannot set the checkpoint 'trigger'") as exc:
        record_to_sample_fn(FieldSpec())({"input": "x", "checkpoint": value})

    message = str(exc.value)
    assert "Task(checkpoint=CheckpointConfig(trigger=...))" in message
    assert "eval(checkpoint=...)" in message
    assert "custom sample_fields converter" in message
    assert "Could not parse" not in message
    assert "FieldSpec(checkpoint=" not in message


@pytest.mark.parametrize(
    "checkpoint",
    [
        pytest.param({"max_consecutive_failures": 0}, id="missing"),
        pytest.param({"trigger": None, "max_consecutive_failures": 0}, id="null"),
        pytest.param(
            '{"trigger": null, "max_consecutive_failures": 0}', id="json-string-null"
        ),
    ],
)
def test_dataset_checkpoint_missing_trigger_inherits(checkpoint: object) -> None:
    from inspect_ai.dataset._util import record_to_sample_fn

    loaded = record_to_sample_fn(FieldSpec())({"input": "x", "checkpoint": checkpoint})
    assert not isinstance(loaded, list)
    assert loaded.checkpoint == CheckpointSampleConfig(max_consecutive_failures=0)

    task = CheckpointConfig(trigger=TurnInterval(every=3))
    task_trigger = merge_checkpoint_configs(task=task, sample=loaded.checkpoint)
    assert task_trigger is not None and task_trigger.trigger == TurnInterval(every=3)

    eval_trigger = merge_checkpoint_configs(
        task=task,
        sample=loaded.checkpoint,
        eval_=CheckpointConfig(trigger=TokenInterval(every=9)),
    )
    assert eval_trigger is not None and eval_trigger.trigger == TokenInterval(every=9)

    default = merge_checkpoint_configs(
        task=CheckpointConfig(), sample=loaded.checkpoint
    )
    assert default is not None and default.trigger == DEFAULT_CHECKPOINT_TRIGGER


@pytest.mark.parametrize(
    "checkpoint",
    [
        pytest.param(
            CheckpointSampleConfig(trigger=TokenInterval(every=500_000)),
            id="typed-config",
        ),
        pytest.param({"trigger": TokenInterval(every=500_000)}, id="typed-trigger"),
    ],
)
def test_dataset_checkpoint_typed_trigger_preserved(checkpoint: object) -> None:
    from inspect_ai.dataset._util import record_to_sample_fn

    loaded = record_to_sample_fn(FieldSpec())({"input": "x", "checkpoint": checkpoint})
    assert not isinstance(loaded, list) and loaded.checkpoint is not None
    assert type(loaded.checkpoint.trigger) is TokenInterval
    assert loaded.checkpoint.trigger == TokenInterval(every=500_000)


def test_csv_checkpoint_json_object_string(tmp_path: Path) -> None:
    csv_file = tmp_path / "data.csv"
    with csv_file.open("w", newline="") as f:
        writer = csv_module.writer(f)
        writer.writerow(["input", "target", "checkpoint"])
        writer.writerow(
            [
                "2+2",
                "4",
                json_module.dumps(
                    {"max_consecutive_failures": 0, "sandbox_paths": {"default": []}}
                ),
            ]
        )

    sample = csv_dataset(str(csv_file))[0]

    assert sample.checkpoint is not None
    assert sample.checkpoint.max_consecutive_failures == 0
    assert sample.checkpoint.sandbox_paths == {"default": []}


def test_csv_checkpoint_json_trigger_rejected(tmp_path: Path) -> None:
    csv_file = tmp_path / "data.csv"
    with csv_file.open("w", newline="") as f:
        writer = csv_module.writer(f)
        writer.writerow(["input", "target", "checkpoint"])
        writer.writerow(
            ["2+2", "4", json_module.dumps({"trigger": {"every": 500_000}})]
        )

    with pytest.raises(ValueError, match="cannot set the checkpoint 'trigger'"):
        csv_dataset(str(csv_file))


def test_csv_empty_checkpoint_cell_is_missing(tmp_path: Path) -> None:
    csv_file = tmp_path / "data.csv"
    csv_file.write_text("input,target,checkpoint\n2+2,4,\n")

    assert csv_dataset(str(csv_file))[0].checkpoint is None


def test_csv_null_checkpoint_cell_is_missing(tmp_path: Path) -> None:
    csv_file = tmp_path / "data.csv"
    csv_file.write_text("input,target,checkpoint\n2+2,4,null\n")

    assert csv_dataset(str(csv_file))[0].checkpoint is None


def test_dataset_zero_seed() -> None:
    dataset1 = json_dataset(dataset_path("dataset.jsonl"), shuffle=True, seed=0)
    dataset2 = json_dataset(dataset_path("dataset.jsonl"), shuffle=True, seed=0)
    assert [s.target for s in dataset1] == [s.target for s in dataset2]


def test_json_dataset_supports_kwargs() -> None:
    before = "Joe Biden"
    after = "Donald Trump"

    dataset_no_kwargs = json_dataset(dataset_path("dataset.jsonl"))
    assert (
        not isinstance((chat_message := dataset_no_kwargs[0].input[0]), str)
        and before in chat_message.content
        and after not in chat_message.content
    )

    def custom_loads(line: str):
        # Not a recommended pattern.
        # More idiomatic use cases
        # involve dealing with NaNs
        # and other nonstandard
        # types.
        data = json_module.loads(line)
        data["input"][0]["content"] = data["input"][0]["content"].replace(
            before,
            after,
        )
        return data

    dataset_custom = json_dataset(dataset_path("dataset.jsonl"), loads=custom_loads)
    assert (
        not isinstance((chat_message := dataset_custom[0].input[0]), str)
        and after in chat_message.content
        and before not in chat_message.content
    )


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
@pytest.mark.parametrize("fieldnames", [None, ["input", "target"]])
def test_csv_utf8_with_or_without_bom(
    tmp_path: Path, encoding: str, fieldnames: list[str] | None
) -> None:
    csv_file = tmp_path / "data.csv"
    body = "café \ufeff text,résumé\r\n"
    if fieldnames is None:
        body = "input,target\r\n" + body
    csv_file.write_bytes(body.encode(encoding))

    dataset = csv_dataset(str(csv_file), fieldnames=fieldnames)

    assert len(dataset) == 1
    assert dataset[0].input == "café \ufeff text"
    assert dataset[0].target == "résumé"


@pytest.mark.parametrize("encoding", ["utf-16", "cp1252"])
def test_csv_explicit_encoding(tmp_path: Path, encoding: str) -> None:
    csv_file = tmp_path / "data.csv"
    csv_file.write_bytes("input,target\r\ncafé,résumé\r\n".encode(encoding))

    dataset = csv_dataset(str(csv_file), encoding=encoding)

    assert len(dataset) == 1
    assert dataset[0].input == "café"
    assert dataset[0].target == "résumé"


def test_csv_explicit_utf8_preserves_bom(tmp_path: Path) -> None:
    csv_file = tmp_path / "data.csv"
    csv_file.write_bytes("café,résumé\r\n".encode("utf-8-sig"))

    dataset = csv_dataset(
        str(csv_file), encoding="utf-8", fieldnames=["input", "target"]
    )

    assert len(dataset) == 1
    assert dataset[0].input == "\ufeffcafé"
    assert dataset[0].target == "résumé"


def test_file_dataset_csv_bom_input_first(tmp_path: Path) -> None:
    # A BOM (as written by Excel's "CSV UTF-8") must not break the
    # dispatcher the way it was fixed for csv_dataset().
    csv_file = tmp_path / "input_first.csv"
    body = "input,target\nwhat is 2+2,4\ncapital of France,Paris\n"
    csv_file.write_bytes(body.encode("utf-8-sig"))

    dataset = file_dataset(str(csv_file))

    assert len(dataset) == 2
    assert dataset[0].input == "what is 2+2"
    assert dataset[0].target == "4"
    assert dataset[1].input == "capital of France"
    assert dataset[1].target == "Paris"


def test_file_dataset_csv_bom_id_first(tmp_path: Path) -> None:
    # With the id column first, a BOM must not silently strip the id
    # header (which previously left every sample's id as None).
    csv_file = tmp_path / "id_first.csv"
    body = "id,input,target\ns1,what is 2+2,4\ns2,capital of France,Paris\n"
    csv_file.write_bytes(body.encode("utf-8-sig"))

    dataset = file_dataset(str(csv_file))

    assert [sample.id for sample in dataset] == ["s1", "s2"]


def write_ragged_csv(tmp_path: Path, body: str) -> str:
    path = tmp_path / "data.csv"
    path.write_text(body, newline="")
    return str(path)


@pytest.mark.parametrize("dialect", ["unix", "excel", "excel-tab"])
@pytest.mark.parametrize("fieldnames", [None, ["input", "target"]])
def test_csv_dialect_delimiter(
    tmp_path: Path, dialect: str, fieldnames: list[str] | None
) -> None:
    delimiter = csv_module.get_dialect(dialect).delimiter
    body = f'"hello, world"{delimiter}A\n'
    if fieldnames is None:
        body = f"input{delimiter}target\n" + body

    dataset = csv_dataset(
        write_ragged_csv(tmp_path, body), dialect=dialect, fieldnames=fieldnames
    )

    assert len(dataset) == 1
    assert dataset[0].input == "hello, world"
    assert dataset[0].target == "A"


def test_csv_registered_dialect_delimiter(tmp_path: Path) -> None:
    csv_module.register_dialect("inspect-test-semicolon", "unix", delimiter=";")
    try:
        dataset = csv_dataset(
            write_ragged_csv(tmp_path, 'input;target\n"hello; world";A\n'),
            dialect="inspect-test-semicolon",
        )
        assert len(dataset) == 1
        assert dataset[0].input == "hello; world"
        assert dataset[0].target == "A"
    finally:
        csv_module.unregister_dialect("inspect-test-semicolon")


@pytest.mark.parametrize("dialect,delimiter", [("excel-tab", ","), ("unix", "\t")])
def test_csv_delimiter_overrides_dialect(
    tmp_path: Path, dialect: str, delimiter: str
) -> None:
    dataset = csv_dataset(
        write_ragged_csv(tmp_path, f"input{delimiter}target\nhello{delimiter}A\n"),
        dialect=dialect,
        delimiter=delimiter,
    )

    assert len(dataset) == 1
    assert dataset[0].input == "hello"
    assert dataset[0].target == "A"


def test_csv_short_blank_row_names_the_line(tmp_path: Path) -> None:
    csv_file = write_ragged_csv(tmp_path, "input,target,id\n2+2,4,q1\n,\n3+3,6,q2\n")

    with pytest.raises(ValueError) as info:
        csv_dataset(csv_file)

    message = str(info.value)
    assert "line 3" in message
    assert "2 fields, the header has 3" in message
    assert "id" in message


def test_csv_long_row_names_the_line(tmp_path: Path) -> None:
    csv_file = write_ragged_csv(tmp_path, "input,target\n2+2,4\n,,extra\n")

    with pytest.raises(ValueError) as info:
        csv_dataset(csv_file)

    message = str(info.value)
    assert "line 3" in message
    assert "3 fields, the header has 2" in message
    assert "extra" in message


def test_csv_short_row_with_content_is_not_silently_truncated(tmp_path: Path) -> None:
    csv_file = write_ragged_csv(tmp_path, "input,target,id\n2+2,4\n")

    with pytest.raises(ValueError, match="No value for: id"):
        csv_dataset(csv_file)


def test_csv_long_row_with_content_is_not_silently_absorbed(tmp_path: Path) -> None:
    # DictReader collects a long row's extras under the restkey
    csv_file = write_ragged_csv(tmp_path, "input,target\n2+2,4\n3+3,6,extra\n")

    with pytest.raises(ValueError, match="Unexpected values"):
        csv_dataset(csv_file)


def test_csv_singular_field_count_reads_correctly(tmp_path: Path) -> None:
    csv_file = write_ragged_csv(tmp_path, "a,b,c,d\n1,2,3,4\nz\n")

    with pytest.raises(ValueError, match="has 1 field, the header has 4"):
        csv_dataset(csv_file)


def test_csv_line_number_with_explicit_fieldnames(tmp_path: Path) -> None:
    # no header line to skip when fieldnames are supplied
    csv_file = write_ragged_csv(tmp_path, "2+2,4,q1\n,\n")

    with pytest.raises(ValueError) as info:
        csv_dataset(csv_file, fieldnames=["input", "target", "id"])

    assert "line 2" in str(info.value)


def test_csv_line_number_survives_blank_lines_and_multiline_fields(
    tmp_path: Path,
) -> None:
    # DictReader skips blank lines and a quoted field can span several, so a
    # count of yielded rows drifts from the physical line. This one is line 7.
    csv_file = write_ragged_csv(
        tmp_path, 'input,target\n2+2,4\n\n\n"multi\nline",6\nragged\n'
    )

    with pytest.raises(ValueError) as info:
        csv_dataset(csv_file)

    assert "line 7" in str(info.value)


def test_csv_well_formed_blank_row_is_still_skipped(tmp_path: Path) -> None:
    # all columns present and blank: the empty-row filter's actual job
    csv_file = write_ragged_csv(tmp_path, "input,target\n2+2,4\n,\n3+3,6\n")

    dataset = csv_dataset(csv_file)

    assert len(dataset) == 2
    assert [sample.input for sample in dataset] == ["2+2", "3+3"]


sample_field_spec = FieldSpec(
    input="input", target="label", metadata=["extra"], sandbox="sandbox"
)


def data_to_sample(data: dict) -> Sample:
    return Sample(
        input=str(data.get("input")),
        target=str(data.get("label")),
        metadata={"extra": data.get("extra")},
    )


def data_to_sample_multiple(data: dict) -> list[Sample]:
    return [data_to_sample(data), data_to_sample(data)]


def assert_sample(sample: Sample) -> None:
    assert sample.input == "Say 'Hello, World'"
    assert sample.target == "Hello, World"
    if sample.metadata:
        assert sample.metadata.get("extra") == "data"


def dataset_path(file: str) -> str:
    return os.path.join("tests", "dataset", "test_dataset", file)


def example_path(*paths: str) -> str:
    return os.path.join("examples", "/".join(paths))


_BLANK_CHOICE_BEFORE_LATER_OPTION = (
    "contain a blank before a later option. "
    "Removing it would change answer labels; correct the choices and target, "
    "or use a custom sample_fields function to keep the blank."
)


def test_read_choices_drops_trailing_blank_entries() -> None:
    assert read_choices("Paris,London,") == ["Paris", "London"]
    assert read_choices("Paris, London") == ["Paris", "London"]
    assert read_choices("Paris London") == ["Paris", "London"]
    assert read_choices(" Paris , London ") == ["Paris", "London"]
    assert read_choices(",,") == []
    assert read_choices(["", ""]) == []
    assert read_choices([" ", ""]) == []
    assert read_choices(None) is None
    assert read_choices(float("nan")) is None
    assert read_choices(5) == ["5"]
    assert read_choices(["Paris", "London", ""]) == ["Paris", "London"]
    assert read_choices(["Paris", "London", " "]) == ["Paris", "London"]
    assert read_choices(["Paris", "", " "]) == ["Paris"]
    # list entries keep their own surrounding whitespace
    assert read_choices([" Paris ", "London"]) == [" Paris ", "London"]


@pytest.mark.parametrize(
    "choices",
    [
        "Paris,,London",
        ",Paris",
        "Paris, ,Rome",
        ["", "Paris", "Rome"],
        ["Paris", "", "Rome"],
        ["Paris", " ", "Rome"],
        ["Paris", "\n", "Rome"],
    ],
)
def test_read_choices_rejects_blank_before_later_option(
    choices: str | list[str],
) -> None:
    with pytest.raises(ValueError) as exc_info:
        read_choices(choices)
    assert str(exc_info.value) == (
        f"Choices {choices!r} {_BLANK_CHOICE_BEFORE_LATER_OPTION}"
    )


@pytest.mark.parametrize(
    ("suffix", "contents"),
    [
        (
            ".json",
            json_module.dumps(
                [
                    {
                        "input": "What is the capital of France?",
                        "choices": ["", "Paris", "Rome"],
                        "target": "B",
                    }
                ]
            ),
        ),
        (
            ".jsonl",
            json_module.dumps(
                {
                    "input": "What is the capital of France?",
                    "choices": ["Paris", "", "Rome"],
                    "target": "B",
                }
            )
            + "\n",
        ),
        (
            ".json",
            json_module.dumps(
                [
                    {
                        "input": "What is the capital of France?",
                        "choices": ["Paris", " ", "Rome"],
                        "target": "B",
                    }
                ]
            ),
        ),
        (
            ".csv",
            'input,target,choices\n"What is the capital of France?","B","Paris,,London"\n',
        ),
        (
            ".csv",
            'input,target,choices\n"What is the capital of France?","B",",Paris"\n',
        ),
    ],
    ids=[
        "json-leading",
        "jsonl-interior",
        "json-whitespace",
        "csv-interior",
        "csv-leading",
    ],
)
def test_dataset_loaders_reject_blank_choice_before_later_option(
    tmp_path: Path, suffix: str, contents: str
) -> None:
    dataset_file = tmp_path / f"choices{suffix}"
    dataset_file.write_text(contents)
    loader = csv_dataset if suffix == ".csv" else json_dataset

    with pytest.raises(ValueError) as exc_info:
        loader(dataset_file.as_posix())

    assert _BLANK_CHOICE_BEFORE_LATER_OPTION in str(exc_info.value)


@pytest.mark.parametrize(
    ("suffix", "contents", "expected_target"),
    [
        (
            ".json",
            json_module.dumps(
                [
                    {
                        "input": "What is the capital of France?",
                        "choices": ["Paris", "London", ""],
                        "target": "B",
                    }
                ]
            ),
            "B",
        ),
        (
            ".json",
            json_module.dumps(
                [
                    {
                        "input": "What is the capital of France?",
                        "choices": ["Paris", "London", " "],
                        "target": "B",
                    }
                ]
            ),
            "B",
        ),
        (
            ".jsonl",
            json_module.dumps(
                {
                    "input": "What is the capital of France?",
                    "choices": "Paris,London,",
                    "target": "A",
                }
            )
            + "\n",
            "A",
        ),
        (
            ".csv",
            'input,target,choices\n"What is the capital of France?","A","Paris,London,"\n',
            "A",
        ),
    ],
    ids=["json-empty", "json-whitespace", "jsonl-string", "csv-string"],
)
def test_dataset_loaders_drop_trailing_blank_choices(
    tmp_path: Path, suffix: str, contents: str, expected_target: str
) -> None:
    dataset_file = tmp_path / f"choices{suffix}"
    dataset_file.write_text(contents)
    loader = csv_dataset if suffix == ".csv" else json_dataset

    sample = loader(dataset_file.as_posix())[0]

    assert sample.choices == ["Paris", "London"]
    assert sample.target == expected_target


def test_field_spec_renamed_choices_rejects_blank_before_later_option(
    tmp_path: Path,
) -> None:
    dataset_file = tmp_path / "choices.json"
    dataset_file.write_text(
        json_module.dumps(
            [
                {
                    "input": "What is the capital of France?",
                    "options": ["", "Paris", "Rome"],
                    "target": "B",
                }
            ]
        )
    )

    with pytest.raises(ValueError) as exc_info:
        json_dataset(
            dataset_file.as_posix(),
            sample_fields=FieldSpec(choices="options"),
        )

    assert _BLANK_CHOICE_BEFORE_LATER_OPTION in str(exc_info.value)


def test_blank_choice_error_names_the_sample(tmp_path: Path) -> None:
    dataset_file = tmp_path / "choices.json"
    dataset_file.write_text(
        json_module.dumps(
            [
                {"id": "q-ok", "input": "q", "choices": ["a", "b"], "target": "A"},
                {"id": "q-bad", "input": "q", "choices": ["a", "", "b"], "target": "A"},
            ]
        )
    )

    with pytest.raises(ValueError) as exc_info:
        json_dataset(dataset_file.as_posix())

    assert str(exc_info.value) == (
        f"Sample 'q-bad': Choices ['a', '', 'b'] {_BLANK_CHOICE_BEFORE_LATER_OPTION}"
    )


def test_custom_mapper_can_keep_a_blank_choice(tmp_path: Path) -> None:
    dataset_file = tmp_path / "choices.json"
    dataset_file.write_text(
        json_module.dumps(
            [
                {
                    "input": "What is the capital of France?",
                    "choices": ["", "Paris", "Rome"],
                    "target": "B",
                }
            ]
        )
    )

    def keep_blank(record: dict[str, Any]) -> Sample:
        raw_choices = record["choices"]
        assert isinstance(raw_choices, list)
        return Sample(
            input=str(record["input"]),
            target=str(record["target"]),
            choices=[str(choice) for choice in raw_choices],
        )

    sample = json_dataset(dataset_file.as_posix(), sample_fields=keep_blank)[0]

    assert sample.choices == ["", "Paris", "Rome"]
    assert sample.target == "B"


def test_sample_description() -> None:
    assert Sample(input="x").description is None
    sample = Sample(input="x", description="Add two numbers.")
    assert sample.description == "Add two numbers."
    assert Sample.model_validate(sample.model_dump()).description == "Add two numbers."


@pytest.mark.parametrize("suffix", [".csv", ".json"])
def test_dataset_field_spec_description(tmp_path: Path, suffix: str) -> None:
    records = [
        {"question": "1+1", "answer": "2", "summary": "Add two numbers."},
        {"question": "2*3", "answer": "6", "summary": ""},
    ]
    dataset_file = tmp_path / f"dataset{suffix}"
    if suffix == ".csv":
        with open(dataset_file, "w", newline="") as f:
            writer = csv_module.DictWriter(f, fieldnames=list(records[0].keys()))
            writer.writeheader()
            writer.writerows(records)
    else:
        dataset_file.write_text(json_module.dumps(records))

    def read(fields: FieldSpec) -> Dataset:
        if suffix == ".csv":
            return csv_dataset(dataset_file.as_posix(), fields)
        return json_dataset(dataset_file.as_posix(), fields)

    dataset = read(FieldSpec(input="question", target="answer", description="summary"))
    assert dataset[0].description == "Add two numbers."
    # an empty value (e.g. an empty CSV cell) is no description
    assert dataset[1].description is None

    # descriptions are only read when the field is named
    unmapped = read(FieldSpec(input="question", target="answer"))
    assert all(sample.description is None for sample in unmapped)


def test_dataset_description_column_not_read_by_default() -> None:
    from inspect_ai.dataset._util import record_to_sample_fn

    rec2sample = record_to_sample_fn(FieldSpec())
    sample = rec2sample({"input": "x", "description": 42})
    assert not isinstance(sample, list)
    assert sample.description is None


def test_dataset_description_must_be_string() -> None:
    from inspect_ai.dataset._util import record_to_sample_fn

    rec2sample = record_to_sample_fn(FieldSpec(description="description"))
    with pytest.raises(ValueError, match="'description' field must be a string"):
        rec2sample({"input": "x", "description": 42})
    sample = rec2sample({"input": "x", "description": float("nan")})
    assert not isinstance(sample, list)
    assert sample.description is None


def test_csv_dataset_rejects_duplicate_column_names(tmp_path: Path) -> None:
    """Duplicate column names must raise instead of silently overwriting."""
    csv_file = tmp_path / "dup.csv"
    csv_file.write_text(
        "input,target,target\nQuestion,correct,wrong\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Duplicate column names"):
        csv_dataset(str(csv_file))

    # also with explicit fieldnames
    csv_file2 = tmp_path / "dup2.csv"
    csv_file2.write_text(
        "Q,correct,wrong\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Duplicate column names"):
        csv_dataset(str(csv_file2), fieldnames=["input", "target", "target"])

    # trailing commas produce empty column names; those should still load
    # (common in Excel exports) and not be treated as duplicates.
    csv_file3 = tmp_path / "trailing.csv"
    csv_file3.write_text(
        "input,target,,\nQuestion,correct,extra,extra2\n",
        encoding="utf-8",
    )
    ds = csv_dataset(str(csv_file3))
    assert len(ds) == 1
    assert ds[0].input == "Question"
    assert ds[0].target == "correct"


@pytest.mark.parametrize(
    ("file", "name"),
    [
        ("data/d.jsonl", "d"),
        ("https://h.example/data/d.jsonl", "d"),
        # an HTTP URL's query and fragment are not part of its filename
        ("https://h.example/data/d.jsonl?token=a.b.c&v=1.0", "d"),
        ("HTTPS://h.example/data/d.csv#key=a.b", "d"),
        # with no filename, the host names it
        ("http://localhost:8123", "localhost:8123"),
        ("https://api.example.com/", "api.example.com"),
        ("http://user:pass@localhost:8123/?token=a.b", "localhost:8123"),
        # elsewhere `?` and `#` are ordinary characters
        ("s3://bucket/data/d#1?.jsonl", "d#1?"),
        ("/data/d#1?.csv", "d#1?"),
    ],
)
def test_default_dataset_name(file: str, name: str) -> None:
    assert default_dataset_name(file) == name


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass


def test_json_dataset_name_from_an_http_url_omits_its_query(tmp_path: Path) -> None:
    (tmp_path / "d.jsonl").write_text('{"input": "hi", "target": "there"}\n')
    handler = functools.partial(_QuietHandler, directory=str(tmp_path))
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            dataset = json_dataset(
                f"http://127.0.0.1:{server.server_port}/d.jsonl?token=a.b.c&v=1.0"
            )
        finally:
            server.shutdown()
    assert dataset.name == "d"
    assert len(dataset) == 1
