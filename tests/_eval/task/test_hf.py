import json
import os
import re
import subprocess
import sys

import pytest
from pydantic import ValidationError

from inspect_ai._eval.task.hf import (
    HFFieldSpec,
    HFScorer,
    HFSolver,
    HFTask,
    _record_to_sample_hf,
    _sanitize_choices,
    _sanitize_target,
    parse_task_spec,
)
from inspect_ai.model import ChatMessageUser


@pytest.mark.parametrize(
    "task_spec,expected_repo_id,expected_name",
    [
        ("org/repo", "org/repo", None),
        ("org/repo/task1", "org/repo", "task1"),
        ("user/repo/name", "user/repo", "name"),
    ],
)
def test_parse_task_spec(task_spec, expected_repo_id, expected_name):
    repo_id, name = parse_task_spec(task_spec)
    assert repo_id == expected_repo_id
    assert name == expected_name


def test_parse_task_spec_invalid():
    with pytest.raises(ValueError, match="Expected 2 or 3 components"):
        parse_task_spec("invalid")


@pytest.mark.parametrize(
    "record,target,is_choices,expected",
    [
        ({"answer": "B"}, "answer", False, "B"),
        ({"label": 0}, "label", True, "A"),
        ({"label": 1}, "label", True, "B"),
        ({"label": 25}, "label", True, "Z"),
        ({"label": 2}, "label", False, "2"),
        ({"value": "test"}, "literal:test", False, "test"),
        ({"value": "ignore"}, "literal:custom", False, "custom"),
        ({"value": "ignore"}, "literal:12:30", False, "12:30"),
        (
            {"value": "ignore"},
            "literal:https://example.com/a:b",
            False,
            "https://example.com/a:b",
        ),
    ],
)
def test_sanitize_target(record, target, is_choices, expected):
    result = _sanitize_target(record, target, is_choices)
    assert result == expected


@pytest.mark.parametrize(
    "record,choices,expected",
    [
        ({"a": "A", "b": "B"}, None, None),
        ({"choices": ["A", "B", "C"]}, "choices", ["A", "B", "C"]),
        ({"a": "A", "b": "B"}, ["a", "b"], ["A", "B"]),
        ({"x": "X", "y": "Y", "z": "Z"}, ["x", "z"], ["X", "Z"]),
    ],
)
def test_sanitize_choices(record, choices, expected):
    result = _sanitize_choices(record, choices)
    assert result == expected


def test_record_to_sample_hf_basic():
    record = {"question": "What is 2+2?", "answer": "4"}
    field_spec = HFFieldSpec(input="question", target="answer")
    sample = _record_to_sample_hf(record, field_spec)

    assert sample.input == "What is 2+2?"
    assert sample.target == "4"


def test_record_to_sample_hf_with_choices():
    record = {"q": "Pick one", "options": ["A", "B", "C"], "correct": 0}
    field_spec = HFFieldSpec(input="q", target="correct", choices="options")
    sample = _record_to_sample_hf(record, field_spec)

    assert sample.input == "Pick one"
    assert sample.target == "A"
    assert sample.choices == ["A", "B", "C"]


def test_record_to_sample_hf_with_metadata():
    record = {"input": "test", "target": "yes", "meta1": "val1", "meta2": "val2"}
    field_spec = HFFieldSpec(
        input="input", target="target", metadata=["meta1", "meta2"]
    )
    sample = _record_to_sample_hf(record, field_spec)

    assert sample.input == "test"
    assert sample.target == "yes"
    assert sample.metadata == {"meta1": "val1", "meta2": "val2"}


def test_record_to_sample_hf_with_description():
    record = {"input": "test", "target": "yes", "goal": "Say yes."}
    field_spec = HFFieldSpec(input="input", target="target", description="goal")
    assert _record_to_sample_hf(record, field_spec).description == "Say yes."

    unmapped = HFFieldSpec(input="input", target="target")
    assert _record_to_sample_hf(record, unmapped).description is None


def test_record_to_sample_hf_with_literal_target():
    record = {"input": "test"}
    field_spec = HFFieldSpec(input="input", target="literal:fixed_answer")
    sample = _record_to_sample_hf(record, field_spec)

    assert sample.input == "test"
    assert sample.target == "fixed_answer"


# --- HFSolver validation tests ---


@pytest.mark.parametrize(
    "solver_name",
    [
        "prompt_template",
        "system_message",
        "user_message",
        "chain_of_thought",
        "use_tools",
        "generate",
        "self_critique",
        "multiple_choice",
    ],
)
def test_hf_solver_valid_names(solver_name):
    solver = HFSolver(name=solver_name)
    assert solver.name == solver_name
    assert solver.args == {}


def test_hf_solver_with_args():
    solver = HFSolver(name="prompt_template", args={"template": "Hello {input}"})
    assert solver.name == "prompt_template"
    assert solver.args == {"template": "Hello {input}"}


def test_hf_solver_invalid_name():
    with pytest.raises(ValidationError, match="Input should be"):
        HFSolver(name="invalid_solver")


# --- HFScorer validation tests ---


@pytest.mark.parametrize(
    "scorer_name",
    [
        "includes",
        "match",
        "pattern",
        "answer",
        "exact",
        "f1",
        "model_graded_qa",
        "model_graded_fact",
        "choice",
    ],
)
def test_hf_scorer_valid_names(scorer_name):
    scorer = HFScorer(name=scorer_name)
    assert scorer.name == scorer_name
    assert scorer.args == {}


def test_hf_scorer_with_args():
    scorer = HFScorer(name="model_graded_qa", args={"template": "custom"})
    assert scorer.name == "model_graded_qa"
    assert scorer.args == {"template": "custom"}


def test_hf_scorer_invalid_name():
    with pytest.raises(ValidationError, match="Input should be"):
        HFScorer(name="invalid_scorer")


# --- HFTask validation tests ---


def _valid_task_config():
    """Helper to create a minimal valid task configuration."""
    return {
        "field_spec": {"input": "question", "target": "answer"},
        "solvers": [{"name": "generate"}],
        "scorers": [{"name": "match"}],
    }


def test_hf_task_valid_minimal():
    config = _valid_task_config()
    task = HFTask.model_validate(config)
    assert task.config == "default"
    assert task.split == "test"
    assert task.epochs == 1
    assert len(task.solvers) == 1
    assert len(task.scorers) == 1


def test_hf_task_valid_full():
    config = {
        "id": "my_task",
        "config": "custom_config",
        "split": "train",
        "field_spec": {"input": "q", "target": "a", "choices": "opts"},
        "epochs": 3,
        "epoch_reducer": "mode",
        "solvers": [
            {"name": "system_message", "args": {"system_message": "Be helpful"}},
            {"name": "generate"},
        ],
        "scorers": [{"name": "choice"}],
    }
    task = HFTask.model_validate(config)
    assert task.id == "my_task"
    assert task.config == "custom_config"
    assert task.split == "train"
    assert task.epochs == 3
    assert task.epoch_reducer == "mode"
    assert len(task.solvers) == 2
    assert len(task.scorers) == 1


def test_hf_task_missing_solvers():
    config = {
        "field_spec": {"input": "question", "target": "answer"},
        "scorers": [{"name": "match"}],
    }
    with pytest.raises(ValidationError, match="solvers"):
        HFTask.model_validate(config)


def test_hf_task_missing_scorers():
    config = {
        "field_spec": {"input": "question", "target": "answer"},
        "solvers": [{"name": "generate"}],
    }
    with pytest.raises(ValidationError, match="scorers"):
        HFTask.model_validate(config)


def test_hf_task_empty_solvers():
    config = {
        "field_spec": {"input": "question", "target": "answer"},
        "solvers": [],
        "scorers": [{"name": "match"}],
    }
    with pytest.raises(ValidationError, match="at least 1"):
        HFTask.model_validate(config)


def test_hf_task_empty_scorers():
    config = {
        "field_spec": {"input": "question", "target": "answer"},
        "solvers": [{"name": "generate"}],
        "scorers": [],
    }
    with pytest.raises(ValidationError, match="at least 1"):
        HFTask.model_validate(config)


def test_hf_task_invalid_solver_name():
    config = {
        "field_spec": {"input": "question", "target": "answer"},
        "solvers": [{"name": "not_a_real_solver"}],
        "scorers": [{"name": "match"}],
    }
    with pytest.raises(ValidationError, match="Input should be"):
        HFTask.model_validate(config)


def test_hf_task_invalid_scorer_name():
    config = {
        "field_spec": {"input": "question", "target": "answer"},
        "solvers": [{"name": "generate"}],
        "scorers": [{"name": "not_a_real_scorer"}],
    }
    with pytest.raises(ValidationError, match="Input should be"):
        HFTask.model_validate(config)


def test_hf_task_rejects_extra_fields():
    config = _valid_task_config()
    config["unknown_field"] = "value"
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        HFTask.model_validate(config)


# --- epoch_reducer validation tests ---


@pytest.mark.parametrize(
    "epoch_reducer",
    [
        "max",
        "mode",
        "median",
        "mean",
        "pass_at_1",
        "pass_at_5",
        "pass_at_100",
        "at_least_1",
        "at_least_2",
        "at_least_10",
    ],
)
def test_hf_task_valid_epoch_reducer(epoch_reducer):
    config = _valid_task_config()
    config["epoch_reducer"] = epoch_reducer
    task = HFTask.model_validate(config)
    assert task.epoch_reducer == epoch_reducer


@pytest.mark.parametrize(
    "epoch_reducer",
    [
        "invalid",
        "pass_at",
        "pass_at_",
        "at_least",
        "at_least_",
        "majority",
        "average",
        "pass_at_abc",
        "at_least_xyz",
    ],
)
def test_hf_task_invalid_epoch_reducer(epoch_reducer):
    config = _valid_task_config()
    config["epoch_reducer"] = epoch_reducer
    with pytest.raises(ValidationError, match="epoch_reducer"):
        HFTask.model_validate(config)


def test_hf_task_epoch_reducer_none_is_valid():
    config = _valid_task_config()
    # epoch_reducer not specified (None) should be valid
    task = HFTask.model_validate(config)
    assert task.epoch_reducer is None


# --- epochs validation tests ---


def test_hf_task_epochs_minimum():
    config = _valid_task_config()
    config["epochs"] = 0
    with pytest.raises(ValidationError, match="greater than or equal to 1"):
        HFTask.model_validate(config)


def test_hf_task_epochs_negative():
    config = _valid_task_config()
    config["epochs"] = -1
    with pytest.raises(ValidationError, match="greater than or equal to 1"):
        HFTask.model_validate(config)


# --- eval.yaml loading tests ---


def test_eval_yaml_read_as_utf8_under_non_utf8_locale(tmp_path):
    # eval.yaml is UTF-8 by spec. Under a non-UTF-8 default encoding the
    # pre-fix read crashed (C locale) or silently corrupted (cp1252) on
    # any non-ASCII task config. U+0181 ("Ɓ") encodes to C6 81: that
    # hard-fails under the C locale (ascii) and cp1252 (0x81 undefined);
    # on DBCS code pages such as cp936 it silently decodes to the wrong
    # character, caught by the value assertion below.
    yaml_path = tmp_path / "eval.yaml"
    yaml_path.write_text(
        "tasks:\n"
        "  - id: t\n"
        "    field_spec: {input: question, target: answer}\n"
        "    solvers: [{name: system_message, args: {system_message: 'You are Ɓ'}}]\n"
        "    scorers: [{name: match}]\n",
        encoding="utf-8",
    )

    # Run the read in a subprocess with UTF-8 mode and C-locale coercion
    # disabled so the default open() encoding is genuinely not UTF-8
    # (ASCII under LC_ALL=C on POSIX, the ANSI code page on Windows).
    env = dict(os.environ)
    env["PYTHONUTF8"] = "0"
    env["PYTHONCOERCECLOCALE"] = "0"
    env["LC_ALL"] = "C"
    env.pop("LANG", None)
    code = (
        "import json, sys; "
        "from inspect_ai._eval.task.hf import _load_eval_yaml; "
        "print(json.dumps(_load_eval_yaml(sys.argv[1])))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code, str(yaml_path)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["tasks"][0]["solvers"][0]["args"]["system_message"] == "You are Ɓ"


def _hf_task_samples(monkeypatch, record, field_spec):
    """The dataset of an `hf/` task whose Hub dataset holds `record`."""
    from inspect_ai._eval.task import hf
    from inspect_ai.dataset import MemoryDataset

    def fake_hf_dataset(path, sample_fields, **kwargs):
        return MemoryDataset([sample_fields(record)], name=path)

    monkeypatch.setattr(hf, "hf_dataset", fake_hf_dataset)
    hf_task = HFTask.model_validate({**_valid_task_config(), "field_spec": field_spec})
    return hf._hf_task_dataset("org/repo", "main", hf_task)


@pytest.mark.parametrize(
    "image",
    [
        "/etc/passwd",
        "~/.aws/credentials",
        "../secret.png",
        "file:///etc/passwd",
        "local:///etc/passwd",
    ],
)
def test_hf_task_refuses_input_image_that_names_a_host_file(monkeypatch, image):
    record = {"question": "What is this?", "answer": "A", "image": image}
    field_spec = {"input": "question", "input_image": "image", "target": "answer"}
    with pytest.raises(ValueError, match="not inside its dataset's directory"):
        _hf_task_samples(monkeypatch, record, field_spec)


def test_hf_task_refuses_host_files_in_input_messages(monkeypatch):
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "summarise"},
                {"type": "document", "document": "/etc/passwd"},
            ],
        }
    ]
    record = {"question": messages, "answer": "A"}
    with pytest.raises(ValueError, match="not inside its dataset's directory"):
        _hf_task_samples(monkeypatch, record, {"input": "question", "target": "answer"})


@pytest.mark.parametrize(
    "image", ["data:image/png;base64,iVBORw0KGgo=", "https://example.com/a.png"]
)
def test_hf_task_allows_input_image_data_uris_and_urls(monkeypatch, image):
    record = {"question": "What is this?", "answer": "A", "image": image}
    field_spec = {"input": "question", "input_image": "image", "target": "answer"}
    dataset = _hf_task_samples(monkeypatch, record, field_spec)
    assert dataset[0].input[0].content[1].image == image


# --- eval.yaml solver and scorer arguments ---


def _hf_tasks(monkeypatch, tmp_path, solvers, scorers, records=None):
    """The tasks `task_create_from_hf()` builds from an eval.yaml with these."""
    from inspect_ai._eval.task import hf

    _hf_spec(monkeypatch, tmp_path, solvers, scorers, records)
    return hf.task_create_from_hf("hf/org/repo")


def _hf_spec(monkeypatch, tmp_path, solvers, scorers, records=None):
    """Serve `hf/org/repo` from an eval.yaml with these and an in-memory dataset."""
    import huggingface_hub
    import yaml

    from inspect_ai._eval.task import hf
    from inspect_ai.dataset import MemoryDataset

    yaml_path = tmp_path / "eval.yaml"
    yaml_path.write_text(
        yaml.safe_dump(
            {
                "tasks": [
                    {
                        "id": "t",
                        "field_spec": {"input": "question", "target": "answer"},
                        "solvers": solvers,
                        "scorers": scorers,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    records = records or [{"question": "What is 1+1?", "answer": "2"}]
    monkeypatch.setattr(
        huggingface_hub, "hf_hub_download", lambda **kwargs: str(yaml_path)
    )
    monkeypatch.setattr(
        hf,
        "hf_dataset",
        lambda path, sample_fields, **kwargs: MemoryDataset(
            [sample_fields(r) for r in records], name=path
        ),
    )


def test_hf_task_valid_spec_runs_its_solvers_and_scorers(monkeypatch, tmp_path):
    from inspect_ai import eval
    from inspect_ai.model import ModelOutput, get_model

    tasks = _hf_tasks(
        monkeypatch,
        tmp_path,
        solvers=[
            {"name": "prompt_template", "args": {"template": "Q: {prompt}"}},
            {"name": "generate", "args": {"max_tokens": 10, "temperature": 0.5}},
        ],
        scorers=[{"name": "match", "args": {"location": "any"}}],
    )
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            ModelOutput.from_content("mockllm/model", "The answer is 2, as expected")
        ],
    )
    log = eval(tasks, model=model)[0]
    assert log.status == "success"
    assert log.samples[0].input == "What is 1+1?"
    assert log.samples[0].messages[0].text == "Q: What is 1+1?"
    assert log.samples[0].scores["match"].value == "C"
    [event] = [e for e in log.samples[0].events if e.event == "model"]
    assert event.config.max_tokens == 10
    assert event.config.temperature == 0.5


@pytest.mark.parametrize(
    "kind,entry,match",
    [
        (
            "solver",
            {"name": "prompt_template", "args": {"template": "x", "extra": "y"}},
            "Task 'hf/org/repo' solver 'prompt_template' argument 'extra' is not supported",
        ),
        (
            "scorer",
            {
                "name": "model_graded_fact",
                "args": {
                    "model": {
                        "model": "openai/gpt-4o",
                        "config": {},
                        "base_url": "http://localhost",
                        "model_args": {},
                    }
                },
            },
            "scorer 'model_graded_fact' argument 'model' is not a valid value",
        ),
        (
            "solver",
            {"name": "prompt_template"},
            "Task 'hf/org/repo' solver 'prompt_template' argument 'template' is required",
        ),
        (
            "scorer",
            {"name": "pattern", "args": {"ignore_case": True}},
            "Task 'hf/org/repo' scorer 'pattern' argument 'pattern' is required",
        ),
        (
            "scorer",
            {
                "name": "model_graded_qa",
                "args": {
                    "template": {
                        "model": "openai/gpt-4o",
                        "config": {},
                        "base_url": "http://localhost",
                        "model_args": {},
                    }
                },
            },
            "scorer 'model_graded_qa' argument 'template' is not a valid value",
        ),
        (
            "solver",
            {
                "name": "multiple_choice",
                "args": {
                    "template": {"type": "solver", "name": "generate", "params": {}}
                },
            },
            "solver 'multiple_choice' argument 'template' is not a valid value",
        ),
        (
            "solver",
            {"name": "generate", "args": {"extra_headers": {"x": "y"}}},
            "solver 'generate' argument 'extra_headers' is not supported",
        ),
        (
            "solver",
            {"name": "generate", "args": {"extra_body": {"x": "y"}}},
            "solver 'generate' argument 'extra_body' is not supported",
        ),
        (
            "solver",
            {"name": "generate", "args": {"fallback_models": ["openai/gpt-4o"]}},
            "solver 'generate' argument 'fallback_models' is not supported",
        ),
        (
            "scorer",
            {
                "name": "model_graded_qa",
                "args": {"model_role": {"name": "grader", "required": True}},
            },
            "scorer 'model_graded_qa' argument 'model_role' is not supported",
        ),
        (
            "solver",
            {"name": "generate", "args": {"max_tokens": "10"}},
            "solver 'generate' argument 'max_tokens' is not a valid value",
        ),
        (
            "solver",
            {"name": "prompt_template", "args": {1: "x"}},
            "Task 'hf/org/repo' solver 'prompt_template' has an argument name that "
            "is not a string",
        ),
    ],
)
def test_hf_task_refuses_unsupported_args(monkeypatch, tmp_path, kind, entry, match):
    from inspect_ai._util.error import PrerequisiteError

    solvers = [entry] if kind == "solver" else [{"name": "generate"}]
    scorers = [entry] if kind == "scorer" else [{"name": "match"}]
    with pytest.raises(PrerequisiteError, match=match):
        _hf_tasks(monkeypatch, tmp_path, solvers, scorers)


@pytest.mark.parametrize(
    "value,kind",
    [
        (
            {
                "model": "openai/gpt-4o",
                "config": {},
                "base_url": None,
                "model_args": {},
            },
            "a model",
        ),
        ({"type": "solver", "name": "generate", "params": {}}, "a solver"),
    ],
)
def test_hf_task_builds_no_registry_object_from_args(
    monkeypatch, tmp_path, value, kind
):
    # an argument whose schema admits a dict still cannot build a model or
    # a registry object
    from inspect_ai._eval.task import hf
    from inspect_ai._util.error import PrerequisiteError

    monkeypatch.setitem(hf.HF_SOLVER_ARGS, "use_tools", {"tool_choice": dict})
    with pytest.raises(
        PrerequisiteError,
        match=f"solver 'use_tools' argument 'tool_choice': {kind}.*cannot be created",
    ):
        _hf_tasks(
            monkeypatch,
            tmp_path,
            [{"name": "use_tools", "args": {"tool_choice": value}}],
            [{"name": "match"}],
        )


def test_hf_task_uses_path_like_templates_as_text(monkeypatch, tmp_path):
    from inspect_ai.solver import TaskState

    template_file = tmp_path / "template.txt"
    template_file.write_text("file content {prompt}", encoding="utf-8")
    tasks = _hf_tasks(
        monkeypatch,
        tmp_path,
        [{"name": "prompt_template", "args": {"template": str(template_file)}}],
        [{"name": "match"}],
    )

    solver = tasks[0].solver
    state = TaskState(
        model="mockllm/model",
        sample_id=1,
        epoch=1,
        input="question",
        messages=[ChatMessageUser(content="question")],
    )

    async def no_generate(state, **kwargs):
        return state

    import anyio

    state = anyio.run(solver, state, no_generate)
    assert state.user_prompt.text == str(template_file)

    # outside eval.yaml the same factory still reads the file
    from inspect_ai.solver import prompt_template

    state = anyio.run(prompt_template(str(template_file)), state, no_generate)
    assert state.user_prompt.text == f"file content {template_file}"


@pytest.mark.parametrize(
    "names,schemas", [("solver", "HF_SOLVER_ARGS"), ("scorer", "HF_SCORER_ARGS")]
)
def test_hf_every_allowed_name_has_an_argument_schema(names, schemas):
    from typing import get_args

    from inspect_ai._eval.task import hf

    model = HFSolver if names == "solver" else HFScorer
    allowed = set(get_args(model.model_fields["name"].annotation))
    assert allowed == set(getattr(hf, schemas))


def test_eval_yaml_refuses_oversized_file(tmp_path, monkeypatch):
    from inspect_ai._eval.task import hf
    from inspect_ai._util.error import PrerequisiteError

    monkeypatch.setattr(hf, "MAX_EVAL_YAML_BYTES", 100)
    yaml_path = tmp_path / "eval.yaml"
    yaml_path.write_text("tasks: []\n" + "#" * 1000, encoding="utf-8")

    # the file is read only up to the limit plus one byte, and never parsed
    reads = []
    real_open = open

    class Reader:
        def __init__(self, path, mode):
            self.file = real_open(path, mode)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.file.close()

        def read(self, size=-1):
            reads.append(size)
            return self.file.read(size)

    def no_parse(*args, **kwargs):
        raise AssertionError("parsed")

    monkeypatch.setattr(hf, "open", Reader, raising=False)
    monkeypatch.setattr(hf.yaml, "load", no_parse)
    with pytest.raises(PrerequisiteError, match="larger than the 100 byte limit"):
        hf._load_eval_yaml(yaml_path)
    assert reads == [101]


def test_eval_yaml_refuses_aliases(tmp_path):
    from inspect_ai._eval.task.hf import _load_eval_yaml
    from inspect_ai._util.error import PrerequisiteError

    yaml_path = tmp_path / "eval.yaml"
    yaml_path.write_text("a: &x [1, 2]\nb: *x\n", encoding="utf-8")
    with pytest.raises(PrerequisiteError, match="aliases are not supported"):
        _load_eval_yaml(yaml_path)


@pytest.mark.parametrize(
    "solver_args,scorer_args,match",
    [
        ({"x": 1}, {}, "solver 'generate' argument 'x' is not supported"),
        ({}, {"x": 1}, "scorer 'match' argument 'x' is not supported"),
        (
            {"temperature": float("inf")},
            {},
            "solver 'generate' argument 'temperature' is not a valid value: "
            "Input should be a finite number",
        ),
        (
            {"top_p": float("nan")},
            {},
            "solver 'generate' argument 'top_p' is not a valid value: "
            "Input should be a finite number",
        ),
    ],
)
def test_hf_task_refuses_args_before_loading_the_dataset(
    monkeypatch, tmp_path, solver_args, scorer_args, match
):
    from inspect_ai._eval.task import hf
    from inspect_ai._util.error import PrerequisiteError

    _hf_spec(
        monkeypatch,
        tmp_path,
        [{"name": "generate", "args": solver_args}],
        [{"name": "match", "args": scorer_args}],
    )

    def no_dataset(*args, **kwargs):
        raise AssertionError("dataset loaded")

    monkeypatch.setattr(hf, "hf_dataset", no_dataset)
    with pytest.raises(PrerequisiteError, match=match):
        hf.task_create_from_hf("hf/org/repo")


def test_hf_task_refuses_an_argument_name_too_long_to_print():
    # an integer key past Python's int-to-str digit limit is refused without
    # being formatted
    from inspect_ai._eval.task.hf import _hf_create
    from inspect_ai._util.error import PrerequisiteError

    with pytest.raises(PrerequisiteError, match="argument name that is not a string"):
        _hf_create("hf/org/repo", "solver", "generate", {10**5000: 1})


@pytest.fixture
def same_name_registrations():
    """Local `generate`, `match` and `model_graded_qa` that fail if built.

    They are registered under bare names, with the built-ins under
    `inspect_ai/` names.
    Sets the layout itself, so it holds whether or not the ambient install
    registered the built-ins with the package prefix. Restores what it
    changed directly: `monkeypatch` undoes after `protect_registrations`
    checks the registry.
    """
    import inspect_ai.scorer
    import inspect_ai.solver
    from inspect_ai._util.registry import (
        REGISTRY_INFO,
        _registry,
        registry_info,
        registry_key,
    )
    from inspect_ai.scorer import accuracy, scorer
    from inspect_ai.solver import solver

    built_ins = [
        ("solver", inspect_ai.solver.generate),
        ("scorer", inspect_ai.scorer.match),
        ("scorer", inspect_ai.scorer.model_graded_qa),
    ]
    saved_registry = dict(_registry)
    saved_info = [(factory, registry_info(factory)) for _, factory in built_ins]
    touched: list[str] = []
    for kind, factory in built_ins:
        info = registry_info(factory)
        bare = info.name.removeprefix("inspect_ai/")
        qualified = f"inspect_ai/{bare}"
        _registry[registry_key(kind, qualified)] = factory
        setattr(factory, REGISTRY_INFO, info.model_copy(update={"name": qualified}))
        touched += [registry_key(kind, qualified), registry_key(kind, bare)]

    @solver(name="generate")
    def local_generate():
        raise AssertionError("local solver built")

    @scorer(metrics=[accuracy()], name="match")
    def local_match():
        raise AssertionError("local scorer built")

    @scorer(metrics=[accuracy()], name="model_graded_qa")
    def local_model_graded_qa(**kwargs):
        raise AssertionError("local scorer built")

    try:
        yield
    finally:
        for factory, info in saved_info:
            setattr(factory, REGISTRY_INFO, info)
        for key in touched:
            if key in saved_registry:
                _registry[key] = saved_registry[key]
            else:
                _registry.pop(key, None)


@pytest.mark.usefixtures("same_name_registrations")
def test_hf_task_uses_built_in_factories(monkeypatch, tmp_path):
    from inspect_ai._util.registry import registry_info

    task = _hf_tasks(
        monkeypatch, tmp_path, [{"name": "generate"}], [{"name": "match"}]
    )[0]
    # the local registrations raise if built
    assert registry_info(task.scorer[0]).name == "inspect_ai/match"


def _grader(text):
    from inspect_ai.model import ModelOutput, get_model

    return get_model(
        "mockllm/model",
        custom_outputs=[ModelOutput.from_content("mockllm/model", text)] * 2,
    )


@pytest.fixture
def hf_grader_spec(monkeypatch, tmp_path):
    """`hf/org/repo` with a spec that names a grader `model`."""
    from inspect_ai._util import logger

    # warn_once() state is per process
    monkeypatch.setattr(logger, "_warned", [])
    _hf_spec(
        monkeypatch,
        tmp_path,
        [{"name": "generate"}],
        [{"name": "model_graded_qa", "args": {"model": "openai/gpt-4o"}}],
    )


@pytest.mark.usefixtures("hf_grader_spec")
def test_hf_task_grader_model_gives_way_to_the_grader_role(caplog):
    from inspect_ai import eval

    log = eval(
        "hf/org/repo",
        model="mockllm/model",
        model_roles={"grader": _grader("GRADE: C")},
        display="none",
    )[0]
    assert log.status == "success"
    assert log.samples[0].scores["model_graded_qa"].value == "C"
    assert log.eval.scorers[0].options == {
        "model_role": {"name": "grader", "required": True}
    }
    assert "argument 'model' in eval.yaml is ignored" in caplog.text


@pytest.mark.usefixtures("hf_grader_spec")
def test_hf_task_built_before_the_grader_role_is_bound_uses_it():
    # a task built with no grader bound, then run where the eval binds one
    from inspect_ai import eval
    from inspect_ai._eval.task import hf

    tasks = hf.task_create_from_hf("hf/org/repo")
    log = eval(
        tasks,
        model="mockllm/model",
        model_roles={"grader": _grader("GRADE: C")},
        display="none",
    )[0]
    assert log.status == "success"
    assert log.samples[0].scores["model_graded_qa"].value == "C"


@pytest.mark.usefixtures("hf_grader_spec")
def test_hf_task_grader_model_without_a_grader_role_fails_at_scoring():
    # a task built where a grader is bound, then added to a run without one
    from inspect_ai import Task, enqueue_task, eval
    from inspect_ai._eval.task import hf
    from inspect_ai.dataset import Sample
    from inspect_ai.solver import solver

    @solver
    def enqueue_hub_task():
        async def solve(state, generate):
            enqueue_task(hf.task_create_from_hf("hf/org/repo"))
            return state

        return solve

    parent = Task(
        dataset=[Sample(input="hi")],
        solver=enqueue_hub_task(),
        model_roles={"grader": _grader("GRADE: C")},
        name="parent",
    )
    logs = eval(parent, model="mockllm/model", display="none")
    hub = next(log for log in logs if log.eval.task == "hf/org/repo")
    assert hub.status == "error"
    assert "Model role 'grader' is required" in hub.error.message
    # the sample was generated before scoring failed
    [sample] = hub.samples
    assert [e.event for e in sample.events if e.event == "model"] == ["model"]
    assert sample.output.completion
    assert "Model role 'grader' is required" in sample.error.message
    assert not sample.scores


@pytest.mark.usefixtures("same_name_registrations")
@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_hf_scorer_rescoring_keeps_eval_yaml_rules(monkeypatch, tmp_path, log_format):
    from inspect_ai import eval, score
    from inspect_ai._eval.score import resolve_scorers
    from inspect_ai.event import ModelEvent
    from inspect_ai.log import read_eval_log

    monkeypatch.chdir(tmp_path)
    (tmp_path / "grade.txt").write_text("file template", encoding="utf-8")
    _hf_spec(
        monkeypatch,
        tmp_path,
        [{"name": "generate"}],
        [{"name": "model_graded_qa", "args": {"template": "grade.txt"}}],
    )
    log = eval(
        "hf/org/repo", model="mockllm/model", score=False, log_format=log_format
    )[0]
    log = read_eval_log(log.location)
    assert log.eval.scorers[0].metadata["inspect_ai/eval_yaml"] is True

    # rebuilt with the built-in factory and the template as text
    rescored = score(
        log,
        resolve_scorers(log),
        model_roles={"grader": _grader("GRADE: C")},
        action="overwrite",
    )
    assert rescored.samples[0].scores["model_graded_qa"].value == "C"
    prompts = [
        e.input[-1].text
        for e in rescored.samples[0].events
        if isinstance(e, ModelEvent)
    ]
    assert "grade.txt" in prompts
    assert not any("file template" in p for p in prompts)


def test_hf_task_refuses_a_replaced_built_in(monkeypatch, tmp_path):
    import re

    from inspect_ai._util.error import PrerequisiteError
    from inspect_ai._util.registry import _registry, registry_info, registry_key
    from inspect_ai.scorer import match

    def replacement(**kwargs):
        raise AssertionError("replacement built")

    name = registry_info(match).name
    monkeypatch.setitem(_registry, registry_key("scorer", name), replacement)
    with pytest.raises(PrerequisiteError, match=re.escape(f"'{name}' is registered")):
        _hf_tasks(monkeypatch, tmp_path, [{"name": "generate"}], [{"name": "match"}])


def test_hf_task_uses_built_ins_registered_under_bare_names(monkeypatch, tmp_path):
    # built-ins register without the package prefix when Inspect cannot
    # detect its own package (e.g. a source tree first on the path)
    import inspect_ai.scorer
    import inspect_ai.solver
    from inspect_ai._util.registry import (
        REGISTRY_INFO,
        _registry,
        registry_info,
        registry_key,
    )

    def not_built_in(**kwargs):
        raise AssertionError("qualified name used")

    for kind, factory in [
        ("solver", inspect_ai.solver.generate),
        ("scorer", inspect_ai.scorer.match),
    ]:
        info = registry_info(factory)
        bare = info.name.removeprefix("inspect_ai/")
        monkeypatch.setitem(_registry, registry_key(kind, bare), factory)
        # nothing usable under the qualified name
        monkeypatch.setitem(
            _registry, registry_key(kind, f"inspect_ai/{bare}"), not_built_in
        )
        monkeypatch.setattr(
            factory, REGISTRY_INFO, info.model_copy(update={"name": bare})
        )

    task = _hf_tasks(
        monkeypatch, tmp_path, [{"name": "generate"}], [{"name": "match"}]
    )[0]
    assert registry_info(task.scorer[0]).name == "match"


@pytest.mark.parametrize("metadata", [{"eval_yaml": True}, {"inspect_ai/eval_yaml": 1}])
def test_rescoring_ignores_other_eval_yaml_metadata(metadata):
    # only the namespaced key with the value `true` selects the Hub rebuild
    from inspect_ai import Task, eval
    from inspect_ai._eval.score import resolve_scorers
    from inspect_ai._util.registry import _registry, registry_info, registry_key
    from inspect_ai.dataset import Sample
    from inspect_ai.scorer import Score, accuracy, scorer

    @scorer(metrics=[accuracy()], name="tagged_scorer", **metadata)
    def tagged_scorer():
        async def score(state, target):
            return Score(value=1)

        return score

    try:
        log = eval(
            Task(dataset=[Sample(input="hi")], scorer=tagged_scorer()),
            model="mockllm/model",
            display="none",
        )[0]
        assert log.eval.scorers[0].metadata == metadata
        rebuilt = resolve_scorers(log)
        assert registry_info(rebuilt[0]).name == "tagged_scorer"
    finally:
        _registry.pop(registry_key("scorer", "tagged_scorer"), None)


@pytest.mark.usefixtures("hf_grader_spec")
@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_hf_scorer_rescoring_keeps_the_required_grader_role(tmp_path, log_format):
    from inspect_ai import eval, score
    from inspect_ai._eval.score import resolve_scorers
    from inspect_ai.log import read_eval_log

    log = eval(
        "hf/org/repo",
        model="mockllm/model",
        score=False,
        display="none",
        log_dir=str(tmp_path / "logs"),
        log_format=log_format,
    )[0]
    log = read_eval_log(log.location)
    scorers = resolve_scorers(log)

    with pytest.raises(Exception, match="Model role 'grader' is required"):
        score(log, scorers, action="overwrite")

    rescored = score(
        log, scorers, model_roles={"grader": _grader("GRADE: C")}, action="overwrite"
    )
    assert rescored.samples[0].scores["model_graded_qa"].value == "C"


@pytest.mark.parametrize(
    "model_role",
    [
        None,
        {"name": "grader", "required": False},
        {"name": "grader", "required": 1},
        {"name": "critic", "required": True},
        {"name": "grader", "required": True, "default": "openai/gpt-4o"},
    ],
)
def test_hf_scorer_rebuild_refuses_another_model_role(model_role):
    from inspect_ai._eval.task.hf import hf_scorer_from_log
    from inspect_ai._util.error import PrerequisiteError

    with pytest.raises(PrerequisiteError, match="argument 'model_role'"):
        hf_scorer_from_log("hf/org/repo", "model_graded_qa", {"model_role": model_role})


def test_hf_spec_errors_keep_hub_names_on_one_line():
    from inspect_ai._eval.task.hf import _hf_create
    from inspect_ai._util.error import PrerequisiteError

    with pytest.raises(PrerequisiteError) as ex:
        _hf_create(
            "hf/org/repo/a\nb\u2028c",
            "solver",
            "generate",
            {"x\x1b[2Jy\u2029z\ud800": 1},
        )
    message = str(ex.value)
    for separator in ["\n", "\x1b", "\u2028", "\u2029"]:
        assert separator not in message
    assert "hf/org/repo/a\\nb\\u2028c" in message
    assert "x\\x1b[2Jy\\u2029z\\ud800" in message


def test_hf_spec_errors_name_the_selected_task(monkeypatch, tmp_path):
    import huggingface_hub
    import yaml

    from inspect_ai._eval.task import hf
    from inspect_ai._util.error import PrerequisiteError

    def spec_task(id, solver_args):
        return {
            "id": id,
            "field_spec": {"input": "question", "target": "answer"},
            "solvers": [{"name": "generate", "args": solver_args}],
            "scorers": [{"name": "match"}],
        }

    yaml_path = tmp_path / "eval.yaml"
    yaml_path.write_text(
        yaml.safe_dump({"tasks": [spec_task("a", {}), spec_task("b", {"x": 1})]}),
        encoding="utf-8",
    )
    downloads = []

    def download(**kwargs):
        downloads.append(kwargs["revision"])
        return str(yaml_path)

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", download)
    # a revision in the task name, a 'revision' task arg, the name winning,
    # an explicit null revision (passed on as None), and none given
    for task_name, kwargs, label in [
        ("hf/org/repo/b@v1", {}, "hf/org/repo/b@v1"),
        ("hf/org/repo/b", {"revision": "v2"}, "hf/org/repo/b@v2"),
        ("hf/org/repo/b@v1", {"revision": "v2"}, "hf/org/repo/b@v1"),
        ("hf/org/repo/b", {"revision": None}, "hf/org/repo/b"),
        ("hf/org/repo/b", {}, "hf/org/repo/b"),
    ]:
        with pytest.raises(PrerequisiteError, match=f"^Task '{label}' solver"):
            hf.task_create_from_hf(task_name, **kwargs)
    assert downloads == ["v1", "v2", "v1", None, "main"]


@pytest.mark.parametrize(
    "kind,entry,match",
    [
        (
            "solver",
            {"name": "prompt_template", "args": ["template", "x"]},
            "Task 'hf/org/repo' solver 'prompt_template' field 'args' is not a mapping",
        ),
        (
            "scorer",
            {"name": "match", "args": None},
            "Task 'hf/org/repo' scorer 'match' field 'args' is not a mapping",
        ),
    ],
)
def test_hf_task_refuses_args_that_are_not_a_mapping(
    monkeypatch, tmp_path, kind, entry, match
):
    from inspect_ai._util.error import PrerequisiteError

    solvers = [entry] if kind == "solver" else [{"name": "generate"}]
    scorers = [entry] if kind == "scorer" else [{"name": "match"}]
    with pytest.raises(PrerequisiteError, match=match):
        _hf_tasks(monkeypatch, tmp_path, solvers, scorers)


@pytest.mark.parametrize(
    "solver,name,argument",
    [
        (
            '{name: prompt_template, args: {template: "a\\ud800b"}}',
            "prompt_template",
            "template",
        ),
        (
            '{name: generate, args: {stop_seqs: ["a", "b\\ud800"]}}',
            "generate",
            "stop_seqs",
        ),
        (
            '{name: prompt_template, args: {template: "{a.\\ud800}"}}',
            "prompt_template",
            "template",
        ),
    ],
)
def test_hf_task_refuses_strings_that_are_not_valid_unicode(
    monkeypatch, tmp_path, solver, name, argument
):
    from inspect_ai._eval.task import hf
    from inspect_ai._util.error import PrerequisiteError

    # a YAML escape decodes to an unpaired surrogate, in a string or a list item
    _hf_spec(monkeypatch, tmp_path, [{"name": "generate"}], [{"name": "match"}])
    (tmp_path / "eval.yaml").write_text(
        "tasks:\n"
        "- field_spec: {input: question, target: answer}\n"
        f"  solvers: [{solver}]\n"
        "  scorers: [{name: match}]\n",
        encoding="utf-8",
    )
    with pytest.raises(
        PrerequisiteError,
        match=f"solver '{name}' argument '{argument}' is not a valid value: "
        "it is not valid Unicode",
    ):
        hf.task_create_from_hf("hf/org/repo")


def test_hf_task_refuses_a_grader_model_that_is_not_valid_unicode(
    monkeypatch, tmp_path
):
    from inspect_ai._eval.task import hf
    from inspect_ai._util.error import PrerequisiteError

    _hf_spec(monkeypatch, tmp_path, [{"name": "generate"}], [{"name": "match"}])
    (tmp_path / "eval.yaml").write_text(
        "tasks:\n"
        "- field_spec: {input: question, target: answer}\n"
        "  solvers: [{name: generate}]\n"
        '  scorers: [{name: model_graded_qa, args: {model: "a\\ud800b"}}]\n',
        encoding="utf-8",
    )
    with pytest.raises(
        PrerequisiteError,
        match="scorer 'model_graded_qa' argument 'model' is not a valid value: "
        "it is not valid Unicode",
    ):
        hf.task_create_from_hf("hf/org/repo")


async def test_hf_task_refused_when_queued_from_a_sample_is_recorded_once(
    monkeypatch, tmp_path
):
    # a sample that queues a refused Hub task records the Hub diagnostic as
    # its error, and the one failure stays below fail_on_error=2
    import huggingface_hub
    import yaml

    from inspect_ai import Task, enqueue_task, eval_async
    from inspect_ai.dataset import Sample
    from inspect_ai.solver import solver
    from inspect_ai.util._display import init_display_type

    yaml_path = tmp_path / "eval.yaml"
    yaml_path.write_text(
        yaml.safe_dump(
            {
                "tasks": [
                    {
                        "field_spec": {"input": "question", "target": "answer"},
                        "solvers": [{"name": "generate", "args": {"x": 1}}],
                        "scorers": [{"name": "match"}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        huggingface_hub, "hf_hub_download", lambda **kwargs: str(yaml_path)
    )

    @solver
    def queue_hub_task():
        async def solve(state, generate):
            if state.sample_id == 1:
                enqueue_task("hf/org/repo")
            return state

        return solve

    init_display_type("none")
    [log] = await eval_async(
        Task(
            dataset=[Sample(id=i, input="x") for i in (1, 2, 3)],
            solver=queue_hub_task(),
        ),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        fail_on_error=2,
    )
    assert log.status == "success"
    assert log.samples is not None
    errors = {sample.id: sample.error for sample in log.samples}
    assert errors[2] is None and errors[3] is None
    assert errors[1] is not None
    assert (
        "Task 'hf/org/repo' solver 'generate' argument 'x' is not supported"
        in errors[1].message
    )


def test_hf_task_passes_an_explicit_null_revision_to_the_dataset(monkeypatch, tmp_path):
    from inspect_ai._eval.task import hf
    from inspect_ai.dataset import MemoryDataset, Sample

    _hf_spec(monkeypatch, tmp_path, [{"name": "generate"}], [{"name": "match"}])
    revisions = []

    def dataset(path, sample_fields, **kwargs):
        revisions.append(kwargs["revision"])
        return MemoryDataset([Sample(input="x", target="y")])

    monkeypatch.setattr(hf, "hf_dataset", dataset)
    hf.task_create_from_hf("hf/org/repo", revision=None)
    hf.task_create_from_hf("hf/org/repo")
    assert revisions == [None, "main"]


_TEMPLATE_STEPS = [
    ("{prompt.__class__}", "{prompt.__class__}"),
    ("{prompt[0]}", "{prompt[0]}"),
    ("{prompt:{width.real}}", "{width.real}"),
]
"""Templates with an attribute step, an index step and a step in a format spec."""

_TEMPLATE_ARGS = [
    ("solver", "prompt_template", "template"),
    ("solver", "system_message", "template"),
    ("solver", "user_message", "template"),
    ("solver", "chain_of_thought", "template"),
    ("solver", "multiple_choice", "template"),
    ("solver", "self_critique", "critique_template"),
    ("solver", "self_critique", "completion_template"),
    ("scorer", "model_graded_qa", "template"),
    ("scorer", "model_graded_fact", "template"),
]
"""Every template argument an `eval.yaml` can pass."""


def _template_entry(name, arg, template):
    if name == "multiple_choice":
        template = "{question} {choices} " + template
    args = {arg: template}
    if name == "self_critique":
        other = (
            "completion_template" if arg == "critique_template" else "critique_template"
        )
        args[other] = "{question}"
    return {"name": name, "args": args}


@pytest.mark.parametrize("template,field", _TEMPLATE_STEPS)
@pytest.mark.parametrize("kind,name,arg", _TEMPLATE_ARGS)
def test_hf_task_refuses_template_fields_with_steps(
    monkeypatch, tmp_path, kind, name, arg, template, field
):
    from inspect_ai._util.error import PrerequisiteError

    entry = _template_entry(name, arg, template)
    solvers = [entry] if kind == "solver" else [{"name": "generate"}]
    scorers = [entry] if kind == "scorer" else [{"name": "match"}]
    with pytest.raises(
        PrerequisiteError,
        match=re.escape(
            f"Task 'hf/org/repo' {kind} '{name}' argument '{arg}' is not a valid "
            f"value: replacement field '{field}' has an attribute or index step"
        ),
    ):
        _hf_tasks(monkeypatch, tmp_path, solvers, scorers)


@pytest.mark.parametrize(
    "field",
    ["{row[name]}", "{a[/b]}", "{a[:smile:]}", "{a\\[0]}", "{row[first  last name]}"],
)
def test_hf_task_refusal_prints_the_field_as_written(
    monkeypatch, tmp_path, capsys, field
):
    import io

    import rich
    from rich.console import Console

    from inspect_ai._cli.eval import _json_prerequisite_errors_to_stderr
    from inspect_ai._util.error import (
        PrerequisiteError,
        SilentException,
        exception_hook,
    )

    with pytest.raises(PrerequisiteError) as ex:
        _hf_tasks(
            monkeypatch,
            tmp_path,
            [{"name": "prompt_template", "args": {"template": f"{field} {{prompt}}"}}],
            [{"name": "match"}],
        )
    expected = f"replacement field '{field}' has an attribute or index step"
    assert expected in str(ex.value)
    assert expected in ex.value.message

    # default, plain and log displays: no highlighting, and no wrapping on a
    # narrow terminal
    def no_highlighting(text):
        raise AssertionError("the message was highlighted")

    output = io.StringIO()
    monkeypatch.setattr(
        rich,
        "_console",
        Console(file=output, width=20, highlighter=no_highlighting),
    )
    exception_hook()(PrerequisiteError, ex.value, None)
    assert expected in output.getvalue()

    # --display none
    monkeypatch.setattr(rich, "_console", Console(file=output, quiet=True))
    capsys.readouterr()
    exception_hook()(PrerequisiteError, ex.value, None)
    assert expected in capsys.readouterr().err

    # --json
    with pytest.raises(SilentException):
        with _json_prerequisite_errors_to_stderr(True):
            raise ex.value
    assert expected in capsys.readouterr().err


def test_prerequisite_error_markup_still_renders(monkeypatch):
    import io

    import rich
    from rich.console import Console

    from inspect_ai._util.error import PrerequisiteError, exception_hook

    output = io.StringIO()
    monkeypatch.setattr(rich, "_console", Console(file=output, width=1000))
    exception_hook()(
        PrerequisiteError, PrerequisiteError("[bold]Install x[/bold]"), None
    )
    assert "Install x" in output.getvalue()
    assert "[bold]" not in output.getvalue()


def test_hf_task_refuses_a_template_that_does_not_parse(monkeypatch, tmp_path):
    from inspect_ai._util.error import PrerequisiteError

    with pytest.raises(
        PrerequisiteError,
        match="solver 'prompt_template' argument 'template' is not a valid value: "
        "it is not a valid template",
    ):
        _hf_tasks(
            monkeypatch,
            tmp_path,
            [{"name": "prompt_template", "args": {"template": "{prompt"}}],
            [{"name": "match"}],
        )


def test_hf_task_formats_templates_with_plain_fields(monkeypatch, tmp_path):
    from inspect_ai import eval
    from inspect_ai.event import ModelEvent
    from inspect_ai.model import ModelOutput, get_model

    tasks = _hf_tasks(
        monkeypatch,
        tmp_path,
        [
            {
                "name": "prompt_template",
                "args": {"template": "P {prompt!r} {prompt:.4} {{x.y}}"},
            },
            {"name": "generate"},
            {
                "name": "self_critique",
                "args": {
                    "critique_template": "C {completion:>5} {question!s:.3}",
                    "completion_template": "R {critique!a} {completion:<{width}}",
                },
            },
        ],
        [
            {
                "name": "model_graded_qa",
                "args": {"template": "G {question:.4} {answer!r} {criterion:^5}"},
            }
        ],
    )
    # sample metadata, used in a nested format spec
    tasks[0].dataset[0].metadata = {"width": 4}
    model = get_model(
        "mockllm/model",
        custom_outputs=[ModelOutput.from_content("mockllm/model", m) for m in "abc"],
    )
    log = eval(tasks, model=model, model_roles={"grader": _grader("GRADE: C")})[0]
    assert log.status == "success"
    [sample] = log.samples
    prompts = [e.input[-1].text for e in sample.events if isinstance(e, ModelEvent)]
    assert prompts == [
        "P 'What is 1+1?' What {x.y}",
        "C     a Wha",
        "R 'b' a   ",
        "G What 'c'   2  ",
    ]
    assert sample.scores["model_graded_qa"].value == "C"


@pytest.mark.parametrize("template", ["{prompt:>{width}}", "{prompt:{width:>3}}"])
def test_hf_task_loads_a_plain_field_in_a_format_spec(template):
    from inspect_ai._eval.task.hf import _hf_create

    _hf_create("hf/org/repo", "solver", "prompt_template", {"template": template})


@pytest.mark.parametrize(
    "template,field",
    [
        ("{prompt:{width:{fill}}}", "{fill}"),
        ("{prompt:" + "{x:" * 10000 + "}" * 10001, "{x}"),
    ],
)
def test_hf_task_refuses_fields_nested_more_than_one_level(template, field):
    from inspect_ai._eval.task.hf import _hf_create
    from inspect_ai._util.error import PrerequisiteError

    with pytest.raises(
        PrerequisiteError,
        match=re.escape(
            "solver 'prompt_template' argument 'template' is not a valid value: "
            f"replacement field '{field}' is nested in format specs more than "
            "one level deep"
        ),
    ):
        _hf_create("hf/org/repo", "solver", "prompt_template", {"template": template})


def test_hf_task_retry_refuses_template_fields_with_steps(monkeypatch, tmp_path):
    from inspect_ai import eval, eval_retry
    from inspect_ai._eval.task import hf
    from inspect_ai._util.error import PrerequisiteError

    _hf_spec(
        monkeypatch,
        tmp_path,
        [{"name": "prompt_template", "args": {"template": "{prompt}"}}],
        [{"name": "match"}],
    )
    log = eval(
        "hf/org/repo",
        model="mockllm/model",
        display="none",
        log_dir=str(tmp_path / "logs"),
    )[0]

    # the spec now has a template with a step; the dataset is never loaded
    _hf_spec(
        monkeypatch,
        tmp_path,
        [{"name": "prompt_template", "args": {"template": "{prompt[0]}"}}],
        [{"name": "match"}],
    )

    def no_dataset(**kwargs):
        raise AssertionError("dataset loaded")

    monkeypatch.setattr(hf, "hf_dataset", no_dataset)
    with pytest.raises(
        PrerequisiteError,
        match=re.escape(
            "solver 'prompt_template' argument 'template' is not a valid value: "
            "replacement field '{prompt[0]}' has an attribute or index step"
        ),
    ):
        eval_retry(log, display="none", log_dir=str(tmp_path / "logs"))


@pytest.mark.parametrize("template,field", _TEMPLATE_STEPS)
def test_hf_scorer_rebuild_refuses_template_fields_with_steps(
    monkeypatch, tmp_path, template, field
):
    from inspect_ai import eval
    from inspect_ai._eval.score import resolve_scorers
    from inspect_ai._eval.task.hf import hf_scorer_from_log
    from inspect_ai._util.error import PrerequisiteError

    _hf_spec(
        monkeypatch,
        tmp_path,
        [{"name": "generate"}],
        [{"name": "model_graded_qa", "args": {"template": "{question}"}}],
    )
    log = eval(
        "hf/org/repo",
        model="mockllm/model",
        score=False,
        display="none",
        log_dir=str(tmp_path / "logs"),
    )[0]
    match = re.escape(f"replacement field '{field}' has an attribute or index step")

    # a log whose recorded template has a step is refused when rescoring
    log.eval.scorers[0].options["template"] = template
    with pytest.raises(PrerequisiteError, match=match):
        resolve_scorers(log)
    with pytest.raises(PrerequisiteError, match=match):
        hf_scorer_from_log("hf/org/repo", "model_graded_qa", {"template": template})
