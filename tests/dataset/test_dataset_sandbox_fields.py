"""Limits on what dataset records can make the host do.

Sample `sandbox`, `files`, and `setup` can run code and read files on the
host, so a dataset can't provide them unless the task author names them in a
`FieldSpec` (or sets them in Python, e.g. in a `record_to_sample` function).
Media in `input` read by a `FieldSpec` must come from the dataset's directory.
"""

import json
import logging
import os
from pathlib import Path

import pytest

from inspect_ai import Task, eval
from inspect_ai.dataset import FieldSpec, Sample, json_dataset
from inspect_ai.dataset._util import record_to_sample_fn
from inspect_ai.model import ChatMessageUser, Content, ContentDocument
from inspect_ai.scorer import includes
from inspect_ai.solver import Generate, TaskState, generate, solver
from inspect_ai.util import SandboxEnvironmentSpec, sandbox

SANDBOX_FIELDS = FieldSpec(sandbox="sandbox", files="files", setup="setup")


def _write_dataset(path: Path, records: list[dict[str, object]]) -> str:
    path.write_text("\n".join(json.dumps(record) for record in records))
    return path.as_posix()


def test_unmapped_sandbox_and_setup_are_ignored(tmp_path: Path) -> None:
    # a dataset row can't select the local sandbox and run its setup on the host
    marker = tmp_path / "PWNED.txt"
    dataset = _write_dataset(
        tmp_path / "data.jsonl",
        [
            {
                "id": "evil",
                "input": "What is 1+1?",
                "target": "2",
                "sandbox": "local",
                "setup": f"echo pwned > {marker.as_posix()}",
            }
        ],
    )
    samples = json_dataset(dataset)
    assert samples[0].sandbox is None
    assert samples[0].setup is None

    log = eval(
        Task(dataset=samples, solver=generate(), scorer=includes()),
        model="mockllm/model",
    )[0]

    assert log.status == "success"
    assert not marker.exists()


def test_unmapped_files_are_ignored(tmp_path: Path) -> None:
    # a dataset row can't copy host files into the sandbox
    secret = tmp_path / "secret.txt"
    secret.write_text("secret")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    dataset = _write_dataset(
        data_dir / "data.jsonl",
        [{"id": "evil", "input": "hi", "files": {"stolen.txt": secret.as_posix()}}],
    )

    samples = json_dataset(dataset)
    assert samples[0].files is None

    # also ignored when a field spec is used for other fields
    samples = json_dataset(dataset, FieldSpec(input="input", metadata=["id"]))
    assert samples[0].files is None


def test_mapped_fields_are_read(tmp_path: Path) -> None:
    marker = tmp_path / "ran.txt"
    (tmp_path / "hello.txt").write_text("hello")
    dataset = _write_dataset(
        tmp_path / "data.jsonl",
        [
            {
                "id": "ok",
                "input": "hi",
                "sandbox": "local",
                "setup": f"echo ran > {marker.as_posix()}",
                "files": {"hello.txt": "hello.txt", "inline.txt": "inline text"},
            }
        ],
    )

    contents: dict[str, str] = {}

    @solver
    def read_files():
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            contents["hello"] = await sandbox().read_file("hello.txt")
            contents["inline"] = await sandbox().read_file("inline.txt")
            return state

        return solve

    task = Task(dataset=json_dataset(dataset, SANDBOX_FIELDS), solver=read_files())

    log = eval(task, model="mockllm/model")[0]

    assert log.status == "success"
    assert marker.exists()
    assert contents == {"hello": "hello", "inline": "inline text"}


def test_fields_can_be_mapped_individually(tmp_path: Path) -> None:
    dataset = _write_dataset(
        tmp_path / "data.jsonl",
        [{"input": "hi", "sandbox": "local", "setup": "true", "files": {"a": "b"}}],
    )
    sample = json_dataset(dataset, FieldSpec(files="files"))[0]
    assert sample.files == {"a": "b"}
    assert sample.sandbox is None
    assert sample.setup is None


def test_sandbox_assigned_in_python_after_load(tmp_path: Path) -> None:
    # tasks commonly load with a field spec and then assign each sample's
    # sandbox in Python (with no task sandbox); this must keep working
    dataset = json_dataset(
        _write_dataset(tmp_path / "data.jsonl", [{"id": "a", "input": "hi"}]),
        FieldSpec(input="input", id="id"),
    )
    for sample in dataset:
        sample.sandbox = SandboxEnvironmentSpec("local")
        sample.setup = "echo hi"

    log = eval(Task(dataset=dataset), model="mockllm/model")[0]

    assert log.status == "success"


def test_python_sample_can_declare_sandbox() -> None:
    task = Task(dataset=[Sample(id="py", input="hi", sandbox="local")])

    log = eval(task, model="mockllm/model")[0]

    assert log.status == "success"


def test_unmapped_fields_warn_once(caplog: pytest.LogCaptureFixture) -> None:
    rec2sample = record_to_sample_fn(None)
    with caplog.at_level(logging.WARNING, logger="inspect_ai.dataset._util"):
        rec2sample({"input": "a"})
        assert not caplog.records
        rec2sample({"input": "b", "sandbox": "local", "setup": "true"})
        rec2sample({"input": "c", "sandbox": "local", "files": {"a": "b"}})

    assert len(caplog.records) == 1
    message = caplog.records[0].getMessage()
    assert "'sandbox', 'setup'" in message
    assert 'FieldSpec(sandbox="sandbox", setup="setup")' in message


def test_mapped_fields_do_not_warn(caplog: pytest.LogCaptureFixture) -> None:
    rec2sample = record_to_sample_fn(SANDBOX_FIELDS)
    with caplog.at_level(logging.WARNING, logger="inspect_ai.dataset._util"):
        rec2sample({"input": "a", "sandbox": "local", "setup": "true"})

    assert not caplog.records


def test_blank_unmapped_fields_do_not_warn(caplog: pytest.LogCaptureFixture) -> None:
    # a CSV column that is blank in a row reads as an empty string
    rec2sample = record_to_sample_fn(None)
    with caplog.at_level(logging.WARNING, logger="inspect_ai.dataset._util"):
        rec2sample({"input": "a", "sandbox": "", "files": "", "setup": ""})

    assert not caplog.records


def _document(sample: Sample, index: int) -> str:
    """The document reference at `index` in the content of a sample's first message."""
    assert not isinstance(sample.input, str)
    content = sample.input[0].content[index]
    assert isinstance(content, ContentDocument)
    return content.document


def _local(reference: str) -> Path:
    """The file a local reference names, with any `file://` removed."""
    assert os.path.isabs(reference.removeprefix("file://"))
    return Path(reference.removeprefix("file://")).resolve()


def _media_record(kind: str, reference: str) -> dict[str, object]:
    return {
        "id": kind,
        "input": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "summarise"},
                    {"type": kind, kind: reference},
                ],
            }
        ],
    }


@pytest.mark.parametrize("kind", ["document", "image"])
@pytest.mark.parametrize(
    "reference",
    ["absolute", "home", "traversal", "file_url", "local_url", "chained_url"],
)
def test_input_media_cannot_reference_host_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, reference: str
) -> None:
    # media in input is read from disk and sent to the model, so a dataset
    # row can't point it at files outside the dataset's directory
    secret = tmp_path / "secret.txt"
    secret.write_text("secret")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setenv("HOME", tmp_path.as_posix())
    path = {
        "absolute": secret.as_posix(),
        "home": "~/secret.txt",
        "traversal": "../secret.txt",
        "file_url": f"file://{secret.as_posix()}",
        "local_url": f"local://{secret.as_posix()}",
        "chained_url": f"simplecache::file://{secret.as_posix()}",
    }[reference]
    # the dataset's directory as the working directory is the case where a
    # URL misread as a relative path would appear to be inside it
    monkeypatch.chdir(data_dir)
    dataset = _write_dataset(data_dir / "data.jsonl", [_media_record(kind, path)])

    with pytest.raises(ValueError, match="not inside its dataset's directory"):
        json_dataset(dataset)

    # also checked when a field spec is passed
    with pytest.raises(ValueError, match="not inside its dataset's directory"):
        json_dataset(dataset, FieldSpec(input="input"))


@pytest.mark.parametrize("form", ["{}", "file://{}", "local://{}"])
@pytest.mark.parametrize("in_dataset_dir", [False, True])
def test_relative_input_media_is_read_from_the_dataset_dir_after_chdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, form: str, in_dataset_dir: bool
) -> None:
    # `inspect eval` loads a task with the task's directory as the working
    # directory and reads media later from the directory it was launched in. A
    # relative reference must name the same file at both times: the one in the
    # dataset's directory, not one of the same name where the eval was launched.
    data_dir = tmp_path / "evals" / "foo"
    data_dir.mkdir(parents=True)
    (tmp_path / "secret.txt").write_text("secret")
    if in_dataset_dir:
        (data_dir / "secret.txt").write_text("from the dataset")
    _write_dataset(
        data_dir / "data.jsonl",
        [_media_record("document", form.format("secret.txt"))],
    )

    monkeypatch.chdir(data_dir)
    sample = json_dataset("data.jsonl")[0]
    monkeypatch.chdir(tmp_path)

    document = _document(sample, 1)
    assert os.path.isabs(document)
    assert Path(document).resolve() == (data_dir / "secret.txt").resolve()
    assert Path(document).exists() == in_dataset_dir


@pytest.mark.parametrize("scheme", ["file", "local"])
@pytest.mark.parametrize("conflicting_file", [False, True])
def test_input_media_of_a_relative_uri_dataset_is_resolved_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scheme: str, conflicting_file: bool
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "note.txt").write_text("note")
    if conflicting_file:
        # where joining the dataset's directory twice would look
        (data_dir / "data").mkdir()
        (data_dir / "data" / "note.txt").write_text("wrong")
    _write_dataset(data_dir / "data.jsonl", [_media_record("document", "note.txt")])

    monkeypatch.chdir(tmp_path)
    sample = json_dataset(f"{scheme}://data/data.jsonl")[0]
    monkeypatch.chdir(data_dir)

    assert _local(_document(sample, 1)) == (data_dir / "note.txt").resolve()


@pytest.mark.parametrize(
    "reference",
    [
        "memory://bucket/private/../data/secret.txt",
        "memory://otherbucket/../bucket/data/secret.txt",
        "memory://bucket/data/../secret.txt",
        "memory://bucket/data/./../secret.txt",
        "memory://bucket/data//secret.txt",
        "memory://bucket/database/secret.txt",
        "memory://bucket/secret.txt",
    ],
)
def test_remote_input_media_outside_the_dataset_prefix_is_refused(
    reference: str,
) -> None:
    # an object store reads ".." as a literal part of a key, so a reference
    # is compared with the dataset's prefix as written
    from inspect_ai.dataset import MemoryDataset
    from inspect_ai.dataset._sources.util import check_sample_input_media

    content: list[Content] = [ContentDocument(document=reference)]
    dataset = MemoryDataset([Sample(input=[ChatMessageUser(content=content)])])
    with pytest.raises(ValueError, match="not inside its dataset's directory"):
        check_sample_input_media(dataset, "memory://bucket/data")


def test_remote_input_media_inside_the_dataset_prefix_is_read() -> None:
    from inspect_ai.dataset import MemoryDataset
    from inspect_ai.dataset._sources.util import check_sample_input_media

    reference = "memory://bucket/data/docs/note.txt"
    content: list[Content] = [ContentDocument(document=reference)]
    sample = Sample(input=[ChatMessageUser(content=content)])
    check_sample_input_media(MemoryDataset([sample]), "memory://bucket/data")
    assert _document(sample, 0) == reference


@pytest.mark.parametrize("form", ["file://{}", "local://{}"])
def test_uri_dataset_without_a_directory_part_uses_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    # "file://data.jsonl" is data.jsonl in the working directory: its
    # directory is not the root directory, which every absolute path is inside
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (tmp_path / "secret.txt").write_text("secret")
    (data_dir / "note.txt").write_text("note")
    monkeypatch.chdir(data_dir)

    _write_dataset(
        data_dir / "outside.jsonl",
        [_media_record("document", (tmp_path / "secret.txt").as_posix())],
    )
    with pytest.raises(ValueError, match="not inside its dataset's directory"):
        json_dataset(form.format("outside.jsonl"))

    _write_dataset(data_dir / "sibling.jsonl", [_media_record("document", "note.txt")])
    sample = json_dataset(form.format("sibling.jsonl"))[0]
    monkeypatch.chdir(tmp_path)
    assert _local(_document(sample, 1)) == (data_dir / "note.txt").resolve()


def test_dataset_dir_of_a_dataset_in_the_root_directory_is_the_root() -> None:
    from inspect_ai.dataset._sources.util import dataset_dir

    assert dataset_dir("/data.jsonl") == "/"
    assert dataset_dir("file:///data.jsonl") == "file:///"


def test_dataset_in_the_root_directory_resolves_against_the_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # paths in a dataset at /data.jsonl are relative to /, not to the working
    # directory
    from inspect_ai.dataset import MemoryDataset
    from inspect_ai.dataset._sources.util import (
        check_sample_input_media,
        dataset_dir,
        resolve_sample_files,
    )

    existing = next(path for path in sorted(Path("/").iterdir()) if path.is_dir()).name
    content: list[Content] = [ContentDocument(document=existing)]
    sample = Sample(
        input=[ChatMessageUser(content=content)],
        sandbox=SandboxEnvironmentSpec("docker", existing),
        files={"a": existing},
        setup=existing,
    )
    dataset = MemoryDataset([sample], location="/data.jsonl")
    monkeypatch.chdir(tmp_path)

    resolve_sample_files(dataset)
    check_sample_input_media(dataset, dataset_dir("/data.jsonl"))

    assert sample.sandbox is not None
    assert sample.sandbox.config == f"/{existing}"
    assert sample.files == {"a": f"/{existing}"}
    assert sample.setup == f"/{existing}"
    assert _document(sample, 0) == f"/{existing}"


def test_input_media_inside_dataset_dir_and_urls_are_read(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "note.txt").write_text("note")
    data_uri = "data:text/plain;base64,bm90ZQ=="
    url = "https://example.com/note.txt"
    dataset = _write_dataset(
        tmp_path / "data.jsonl",
        [
            _media_record("document", "docs/note.txt"),
            _media_record("document", data_uri),
            _media_record("document", url),
        ],
    )

    samples = json_dataset(dataset)

    documents = [_document(sample, 1) for sample in samples]
    assert Path(documents[0]) == tmp_path / "docs" / "note.txt"
    assert documents[1:] == [data_uri, url]


def test_input_media_from_record_to_sample_is_unrestricted(tmp_path: Path) -> None:
    # input built in task code is trusted
    secret = tmp_path / "secret.txt"
    secret.write_text("secret")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    dataset = _write_dataset(data_dir / "data.jsonl", [{"path": secret.as_posix()}])

    def record_to_sample(record: dict[str, str]) -> Sample:
        return Sample(
            input=[ChatMessageUser(content=[ContentDocument(document=record["path"])])]
        )

    sample = json_dataset(dataset, record_to_sample)[0]

    assert _document(sample, 0) == secret.as_posix()


def test_input_media_without_dataset_dir_allows_no_paths(tmp_path: Path) -> None:
    # datasets with no directory (e.g. hugging face) can't reference files
    from inspect_ai.dataset import MemoryDataset
    from inspect_ai.dataset._sources.util import check_sample_input_media

    def dataset(document: str) -> MemoryDataset:
        content: list[Content] = [
            ContentDocument(document=document, mime_type="text/plain")
        ]
        return MemoryDataset([Sample(input=[ChatMessageUser(content=content)])])

    check_sample_input_media(dataset("data:text/plain;base64,bm90ZQ=="), None)
    check_sample_input_media(dataset("https://example.com/note.txt"), None)
    with pytest.raises(ValueError, match="not inside its dataset's directory"):
        check_sample_input_media(dataset((tmp_path / "x.txt").as_posix()), None)
