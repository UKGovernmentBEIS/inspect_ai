import json
import os
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from test_helpers.utils import skip_if_no_package

from inspect_ai.dataset._sources.hf import (
    _call_with_hf_retry,
    _should_retry_hf_error,
)


@pytest.fixture(autouse=True)
def _clear_hf_offline_env(monkeypatch):
    for name in ("HF_HUB_OFFLINE", "HF_DATASETS_OFFLINE", "TRANSFORMERS_OFFLINE"):
        monkeypatch.delenv(name, raising=False)


def _make_hf_http_error(status_code: int):
    from huggingface_hub.errors import HfHubHTTPError

    response = SimpleNamespace(headers={}, request=None, status_code=status_code)
    return HfHubHTTPError("err", response=response)  # type: ignore[arg-type]


@skip_if_no_package("huggingface_hub")
def test_retry_hf_429():
    assert _should_retry_hf_error(_make_hf_http_error(429)) is True


@skip_if_no_package("huggingface_hub")
def test_retry_hf_502():
    assert _should_retry_hf_error(_make_hf_http_error(502)) is True


@skip_if_no_package("huggingface_hub")
def test_no_retry_hf_401():
    assert _should_retry_hf_error(_make_hf_http_error(401)) is False


@skip_if_no_package("huggingface_hub")
def test_no_retry_hf_404():
    assert _should_retry_hf_error(_make_hf_http_error(404)) is False


@skip_if_no_package("huggingface_hub")
def test_retry_local_entry_not_found():
    from huggingface_hub.errors import LocalEntryNotFoundError

    assert _should_retry_hf_error(LocalEntryNotFoundError("missing")) is True


@skip_if_no_package("datasets")
def test_retry_dataset_generation_error():
    from datasets.exceptions import DatasetGenerationError  # type: ignore

    assert _should_retry_hf_error(DatasetGenerationError("oops")) is True


def test_retry_filenotfound_hub_unreachable():
    err = FileNotFoundError(
        "An error happened while trying to locate the file on the Hub "
        "and we cannot find the requested files in the local cache."
    )
    assert _should_retry_hf_error(err) is True


def test_retry_filenotfound_hub_either():
    err = FileNotFoundError("file is not present on the Hugging Face Hub either")
    assert _should_retry_hf_error(err) is True


def test_no_retry_filenotfound_unrelated():
    assert _should_retry_hf_error(FileNotFoundError("/tmp/foo not found")) is False


def test_retry_valueerror_cache_message():
    assert _should_retry_hf_error(ValueError("Couldn't find cache for foo")) is True


def test_no_retry_valueerror_unrelated():
    assert _should_retry_hf_error(ValueError("bad arg")) is False


@skip_if_no_package("requests")
def test_retry_readtimeout_huggingface():
    from requests.exceptions import ReadTimeout

    assert _should_retry_hf_error(ReadTimeout("timed out: huggingface.co")) is True


@skip_if_no_package("requests")
def test_no_retry_readtimeout_other_host():
    from requests.exceptions import ReadTimeout

    assert _should_retry_hf_error(ReadTimeout("timed out: example.com")) is False


def test_no_retry_unrelated_exception():
    assert _should_retry_hf_error(RuntimeError("boom")) is False


@pytest.mark.parametrize("module", ["httpx", "httpx2"])
@pytest.mark.parametrize(
    "timeout", ["ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout"]
)
def test_retry_httpx_timeouts(module, timeout):
    pytest.importorskip(module)
    mod = __import__(module)
    err = getattr(mod, timeout)(
        "timed out",
        request=mod.Request("GET", "https://huggingface.co/api/datasets/org/ds"),
    )
    assert _should_retry_hf_error(err) is True


def test_retry_httpx_timeout_in_cause_chain():
    httpx = pytest.importorskip("httpx")
    timeout = httpx.ReadTimeout("timed out")
    try:
        try:
            raise timeout
        except httpx.ReadTimeout as ex:
            raise OSError("download failed") from ex
    except OSError as err:
        assert _should_retry_hf_error(err) is True


@skip_if_no_package("httpx")
def test_no_retry_httpx_non_timeout_error():
    import httpx

    assert _should_retry_hf_error(httpx.ConnectError("refused")) is False


def test_retry_hub_unreachable_wrapper_without_cause():
    err = ConnectionError(
        "Couldn't reach 'lhoestq/demo1' on the Hub (LocalEntryNotFoundError)"
    )
    assert err.__cause__ is None
    assert _should_retry_hf_error(err) is True


@pytest.mark.parametrize(
    "env,expected_retry",
    [
        ({"HF_HUB_OFFLINE": "1"}, False),
        ({"HF_DATASETS_OFFLINE": "true"}, False),
        ({"TRANSFORMERS_OFFLINE": "YES"}, False),
        ({"HF_HUB_OFFLINE": "on"}, False),
        ({"HF_HUB_OFFLINE": "0"}, True),
        ({"HF_DATASETS_OFFLINE": "false"}, True),
        # HF_DATASETS_OFFLINE overrides the Hub-wide flag when it is set
        ({"HF_HUB_OFFLINE": "1", "HF_DATASETS_OFFLINE": "0"}, True),
        # a non-empty HF_HUB_OFFLINE takes precedence over TRANSFORMERS_OFFLINE
        ({"HF_HUB_OFFLINE": "0", "TRANSFORMERS_OFFLINE": "1"}, True),
        ({"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "0"}, False),
        # an empty HF_HUB_OFFLINE falls through to TRANSFORMERS_OFFLINE
        ({"HF_HUB_OFFLINE": "", "TRANSFORMERS_OFFLINE": "1"}, False),
        ({"HF_HUB_OFFLINE": "", "TRANSFORMERS_OFFLINE": "0"}, True),
    ],
)
def test_hub_unreachable_wrapper_respects_offline_mode(
    monkeypatch, env, expected_retry
):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    err = ConnectionError(
        "Couldn't reach 'lhoestq/demo1' on the Hub (LocalEntryNotFoundError)"
    )
    assert _should_retry_hf_error(err) is expected_retry


def test_retry_httpx_timeout_wrapped_by_filenotfound_or_value_error():
    httpx = pytest.importorskip("httpx")
    for wrapper in (FileNotFoundError, ValueError):
        try:
            try:
                raise httpx.ReadTimeout("timed out")
            except httpx.ReadTimeout as ex:
                raise wrapper("unrelated message") from ex
        except wrapper as err:
            assert _should_retry_hf_error(err) is True


def test_no_retry_unrelated_error_raised_while_handling_timeout_with_from_none():
    httpx = pytest.importorskip("httpx")
    try:
        try:
            raise httpx.ReadTimeout("timed out")
        except httpx.ReadTimeout:
            raise PermissionError("gated dataset") from None
    except PermissionError as err:
        assert _should_retry_hf_error(err) is False


def test_cyclic_exception_chain_terminates():
    first, second = RuntimeError("a"), RuntimeError("b")
    first.__cause__, second.__cause__ = second, first
    assert _should_retry_hf_error(first) is False


@pytest.mark.parametrize(
    "message",
    [
        "Couldn't reach 'lhoestq/demo1' on the Hub (OfflineModeIsEnabled)",
        "Connection refused",
    ],
)
def test_no_retry_unrelated_connection_error(message):
    assert _should_retry_hf_error(ConnectionError(message)) is False


@pytest.fixture
def fast_retry(monkeypatch):
    import tenacity.nap

    monkeypatch.setattr(tenacity.nap, "sleep", lambda _s: None)


@skip_if_no_package("huggingface_hub")
def test_retry_succeeds_after_transient(fast_retry):
    transient = _make_hf_http_error(429)

    fn = MagicMock(side_effect=[transient, "ok"])
    assert _call_with_hf_retry(fn) == "ok"
    assert fn.call_count == 2


@skip_if_no_package("huggingface_hub")
def test_retry_gives_up_after_max_tries(fast_retry, monkeypatch):
    from huggingface_hub.errors import HfHubHTTPError

    # force a known max-tries regardless of CI env
    monkeypatch.setattr("inspect_ai.dataset._sources.hf._hf_max_tries", lambda: 3)

    transient = _make_hf_http_error(429)

    fn = MagicMock(side_effect=transient)
    with pytest.raises(HfHubHTTPError):
        _call_with_hf_retry(fn)
    assert fn.call_count == 3


def test_retry_does_not_retry_non_transient(fast_retry):
    fn = MagicMock(side_effect=RuntimeError("boom"))
    with pytest.raises(RuntimeError):
        _call_with_hf_retry(fn)
    assert fn.call_count == 1


def test_max_tries_uses_ci_env(monkeypatch):
    from inspect_ai.dataset._sources.hf import (
        _MAX_TRIES_CI,
        _MAX_TRIES_DEFAULT,
        _hf_max_tries,
    )

    monkeypatch.delenv("CI", raising=False)
    assert _hf_max_tries() == _MAX_TRIES_DEFAULT

    monkeypatch.setenv("CI", "1")
    assert _hf_max_tries() == _MAX_TRIES_CI


def _install_fake_datasets(monkeypatch, load_dataset):
    # `verify_required_version` queries importlib.metadata, not sys.modules,
    # so it has to be patched separately from the module stub.
    import sys
    import types

    fake = types.ModuleType("datasets")
    fake.load_dataset = load_dataset
    fake.load_from_disk = lambda *_a, **_k: None
    monkeypatch.setitem(sys.modules, "datasets", fake)
    monkeypatch.setattr(
        "inspect_ai.dataset._sources.hf.verify_required_version",
        lambda *_a, **_k: None,
    )


@skip_if_no_package("huggingface_hub")
def test_hf_dataset_retry_false_disables_retry(monkeypatch):
    from huggingface_hub.errors import HfHubHTTPError

    transient = _make_hf_http_error(429)
    call_count = 0

    def fake_load_dataset(*_a, **_k):
        nonlocal call_count
        call_count += 1
        raise transient

    _install_fake_datasets(monkeypatch, fake_load_dataset)

    from inspect_ai.dataset import hf_dataset

    with pytest.raises(HfHubHTTPError):
        hf_dataset(
            path="inspect-ai-test/nonexistent-dataset",
            split="test",
            cached=False,
            retry=False,
        )
    assert call_count == 1


@skip_if_no_package("huggingface_hub")
def test_hf_dataset_default_retries_transient_errors(fast_retry, monkeypatch):
    from huggingface_hub.errors import HfHubHTTPError

    # pin max-tries so CI=true doesn't push it to 5
    monkeypatch.setattr("inspect_ai.dataset._sources.hf._hf_max_tries", lambda: 3)

    transient = _make_hf_http_error(429)
    call_count = 0

    def fake_load_dataset(*_a, **_k):
        nonlocal call_count
        call_count += 1
        raise transient

    _install_fake_datasets(monkeypatch, fake_load_dataset)

    from inspect_ai.dataset import hf_dataset

    with pytest.raises(HfHubHTTPError):
        hf_dataset(
            path="inspect-ai-test/nonexistent-dataset",
            split="test",
            cached=False,
        )
    assert call_count == 3


class _FakeHFDataset:
    """Minimal stand-in for a datasets.Dataset object."""

    def __init__(self, records) -> None:
        self._records = list(records)
        self.saved_to: str | None = None

    def __len__(self):
        return len(self._records)

    def __getitem__(self, column):
        return [record[column] for record in self._records]

    @staticmethod
    def from_dict(mapping):
        columns = list(mapping)
        length = len(mapping[columns[0]])
        return _FakeHFDataset(
            [{column: mapping[column][i] for column in columns} for i in range(length)]
        )

    def add_column(self, name, values):
        return _FakeHFDataset(
            [{**record, name: value} for record, value in zip(self._records, values)]
        )

    def shuffle(self, seed=None, keep_in_memory=False):
        import random

        rng = random.Random(seed)
        shuffled = list(self._records)
        rng.shuffle(shuffled)
        return _FakeHFDataset(shuffled)

    def select(self, indices):
        return _FakeHFDataset([self._records[i] for i in indices])

    def to_list(self):
        return list(self._records)

    def save_to_disk(self, path):
        import os

        os.makedirs(path, exist_ok=True)
        self.saved_to = path


def _install_fake_datasets_full(monkeypatch, tmp_path, load_dataset, load_from_disk):
    import sys
    import types

    fake = types.ModuleType("datasets")
    fake.load_dataset = load_dataset
    fake.load_from_disk = load_from_disk
    # Dataset.from_dict is used to replay the shuffle permutation for custom
    # RecordToSample mappings; like the real datasets library, the fake's
    # shuffle depends only on dataset length and seed.
    fake.Dataset = _FakeHFDataset
    monkeypatch.setitem(sys.modules, "datasets", fake)
    monkeypatch.setattr(
        "inspect_ai.dataset._sources.hf.verify_required_version",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        "inspect_ai.dataset._sources.hf.inspect_cache_dir",
        lambda *_a, **_k: str(tmp_path),
    )


@pytest.mark.parametrize("limit,expected", [(None, 2), (0, 0), (1, 1)])
def test_hf_dataset_limit(limit, expected, tmp_path, monkeypatch) -> None:
    records = [{"input": "a", "target": "1"}, {"input": "b", "target": "2"}]

    def fake_load_dataset(*_a, **_k):
        return _FakeHFDataset(records)

    _install_fake_datasets_full(
        monkeypatch, tmp_path, fake_load_dataset, lambda *_a, **_k: None
    )

    from inspect_ai.dataset import hf_dataset

    dataset = hf_dataset(
        path="org/ds", split="test", limit=limit, cached=False, retry=False
    )

    assert len(dataset) == expected


def test_hf_dataset_limit_exceeds_length(tmp_path, monkeypatch) -> None:
    records = [
        {"input": "a", "target": "1"},
        {"input": "b", "target": "2"},
        {"input": "c", "target": "3"},
    ]

    def fake_load_dataset(*_a, **_k):
        return _FakeHFDataset(records)

    _install_fake_datasets_full(
        monkeypatch, tmp_path, fake_load_dataset, lambda *_a, **_k: None
    )

    from inspect_ai.dataset import hf_dataset

    for limit, expected in [(100, 3), (3, 3), (2, 2), (0, 0)]:
        ds = hf_dataset(
            path="org/ds", split="test", limit=limit, cached=False, retry=False
        )
        assert len(ds) == expected

    shuffled = hf_dataset(
        path="org/ds",
        split="test",
        limit=100,
        shuffle=True,
        seed=0,
        auto_id=True,
        cached=False,
        retry=False,
    )
    assert len(shuffled) == 3


def test_hf_dataset_preserves_checkpoint_default_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inspect_ai.dataset import hf_dataset
    from inspect_ai.util import CheckpointSampleConfig

    records = [
        {
            "input": "a",
            "target": "1",
            "checkpoint": {"max_consecutive_failures": 0, "sandbox_paths": {}},
        }
    ]

    def fake_load_dataset(*_a: object, **_k: object) -> _FakeHFDataset:
        return _FakeHFDataset(records)

    _install_fake_datasets_full(
        monkeypatch, tmp_path, fake_load_dataset, lambda *_a, **_k: None
    )

    dataset = hf_dataset(path="org/ds", split="test", cached=False, retry=False)

    assert dataset[0].checkpoint == CheckpointSampleConfig(
        max_consecutive_failures=0, sandbox_paths={}
    )


def test_hf_dataset_custom_converter_owns_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inspect_ai.dataset import Sample, hf_dataset
    from inspect_ai.util import CheckpointSampleConfig

    records = [
        {"input": "a", "target": "1", "checkpoint": {"max_consecutive_failures": 0}}
    ]

    def fake_load_dataset(*_a: object, **_k: object) -> _FakeHFDataset:
        return _FakeHFDataset(records)

    _install_fake_datasets_full(
        monkeypatch, tmp_path, fake_load_dataset, lambda *_a, **_k: None
    )

    dataset = hf_dataset(
        path="org/ds",
        split="test",
        sample_fields=Sample.model_validate,
        cached=False,
        retry=False,
    )

    assert dataset[0].checkpoint == CheckpointSampleConfig(max_consecutive_failures=0)


def test_hf_dataset_shuffle_sets_shuffled_flag(tmp_path, monkeypatch):
    # Regression: hf_dataset(..., shuffle=True) must report dataset.shuffled
    # as True so the eval log header records the shuffle correctly.
    records = [{"input": "a", "target": "1"}, {"input": "b", "target": "2"}]

    def fake_load_dataset(*_a, **_k):
        return _FakeHFDataset(records)

    _install_fake_datasets_full(
        monkeypatch, tmp_path, fake_load_dataset, lambda *_a, **_k: None
    )

    from inspect_ai.dataset import hf_dataset

    ds = hf_dataset(path="org/ds", split="test", shuffle=True, cached=False)
    assert ds.shuffled is True

    ds_unshuffled = hf_dataset(path="org/ds", split="test", shuffle=False, cached=False)
    assert ds_unshuffled.shuffled is False


@pytest.mark.parametrize("seed", [0, 7])
def test_hf_dataset_shuffle_int_is_seed(seed, tmp_path, monkeypatch):
    records = [{"input": f"Q{i}", "target": f"A{i}"} for i in range(6)]

    def fake_load_dataset(*_a, **_k):
        return _FakeHFDataset(records)

    _install_fake_datasets_full(
        monkeypatch, tmp_path, fake_load_dataset, lambda *_a, **_k: None
    )

    from inspect_ai.dataset import hf_dataset

    ds_int = hf_dataset(path="org/ds", split="test", shuffle=seed, cached=False)
    ds_seed = hf_dataset(
        path="org/ds", split="test", shuffle=True, seed=seed, cached=False
    )

    assert [s.input for s in ds_int] == [s.input for s in ds_seed]
    assert [s.input for s in ds_int] != [r["input"] for r in records]
    assert ds_int.shuffled is True


@pytest.mark.parametrize("shuffle,seed", [(0, 0), (7, 3)])
def test_hf_dataset_shuffle_int_with_seed_raises(shuffle, seed, tmp_path, monkeypatch):
    records = [{"input": "a", "target": "1"}, {"input": "b", "target": "2"}]

    def fake_load_dataset(*_a, **_k):
        return _FakeHFDataset(records)

    _install_fake_datasets_full(
        monkeypatch, tmp_path, fake_load_dataset, lambda *_a, **_k: None
    )

    from inspect_ai.dataset import hf_dataset

    with pytest.raises(ValueError, match="seed"):
        hf_dataset(
            path="org/ds", split="test", shuffle=shuffle, seed=seed, cached=False
        )


def test_hf_dataset_auto_id_stable_with_int_shuffle(tmp_path, monkeypatch):
    # an int shuffle must take the same auto_id recovery path as shuffle=True
    records = [{"input": f"Q{i}", "target": f"A{i}"} for i in range(6)]

    def fake_load_dataset(*_a, **_k):
        return _FakeHFDataset(records)

    _install_fake_datasets_full(
        monkeypatch, tmp_path, fake_load_dataset, lambda *_a, **_k: None
    )

    from inspect_ai.dataset import hf_dataset

    ds = hf_dataset(path="org/ds", split="test", auto_id=True, shuffle=0, cached=False)

    assert {s.input: s.id for s in ds} == {f"Q{i}": i + 1 for i in range(6)}
    assert [s.input for s in ds] != [r["input"] for r in records]


def test_hf_dataset_auto_id_custom_mapping_int_shuffle(tmp_path, monkeypatch):
    # an int shuffle must take the same materialize path as shuffle=True
    from inspect_ai.dataset import Sample, hf_dataset

    records = [{"input": f"Q{i}", "target": f"A{i}"} for i in range(6)]

    def fake_load_dataset(*_a, **_k):
        return _FakeHFDataset(records)

    _install_fake_datasets_full(
        monkeypatch, tmp_path, fake_load_dataset, lambda *_a, **_k: None
    )

    def to_sample(record):
        return Sample(input=record["input"], target=record["target"])

    ds_int = hf_dataset(
        path="org/ds",
        split="test",
        sample_fields=to_sample,
        auto_id=True,
        shuffle=0,
        cached=False,
    )
    ds_seed = hf_dataset(
        path="org/ds",
        split="test",
        sample_fields=to_sample,
        auto_id=True,
        shuffle=True,
        seed=0,
        cached=False,
    )

    assert [s.input for s in ds_int] == [s.input for s in ds_seed]
    assert [s.input for s in ds_int] != [r["input"] for r in records]
    assert {s.input: s.id for s in ds_int} == {f"Q{i}": i + 1 for i in range(6)}


def test_hf_dataset_auto_id_stable_across_shuffle_seeds(tmp_path, monkeypatch):
    # Regression (#4459): with auto_id + shuffle the id must attach to the
    # record, not the shuffled position, so a given record keeps the same
    # sample.id across seeds (as csv/json already do). Previously the HF path
    # shuffled before assigning ids, so the same record got a different id per
    # seed.
    records = [{"input": f"Q{i}", "target": f"A{i}"} for i in range(6)]

    def fake_load_dataset(*_a, **_k):
        return _FakeHFDataset(records)

    _install_fake_datasets_full(
        monkeypatch, tmp_path, fake_load_dataset, lambda *_a, **_k: None
    )

    from inspect_ai.dataset import hf_dataset

    def ids_by_input(seed):
        ds = hf_dataset(
            path="org/ds",
            split="test",
            auto_id=True,
            shuffle=True,
            seed=seed,
            cached=False,
        )
        return {s.input: s.id for s in ds}

    seed1, seed2 = ids_by_input(1), ids_by_input(2)
    assert seed1 == seed2
    # ids are the 1..N assigned to the original (unshuffled) record order
    assert seed1 == {f"Q{i}": i + 1 for i in range(6)}


def test_hf_dataset_auto_id_limit_uses_unshuffled_ids(tmp_path, monkeypatch):
    # Regression (#4459): a shuffled+limited slice keeps original-order ids so
    # they stay stable across seeds instead of being renumbered 1..limit.
    records = [{"input": f"Q{i}", "target": f"A{i}"} for i in range(6)]

    def fake_load_dataset(*_a, **_k):
        return _FakeHFDataset(records)

    _install_fake_datasets_full(
        monkeypatch, tmp_path, fake_load_dataset, lambda *_a, **_k: None
    )

    from inspect_ai.dataset import hf_dataset

    ds = hf_dataset(
        path="org/ds",
        split="test",
        auto_id=True,
        shuffle=True,
        seed=1,
        limit=3,
        cached=False,
    )
    assert len(ds) == 3
    # every id is the record's original-order id (Q{i} -> i + 1), never a
    # post-limit 1..3 renumbering
    assert all(s.id == int(s.input[1:]) + 1 for s in ds)


def test_hf_dataset_auto_id_shuffle_does_not_leak_index_column(tmp_path, monkeypatch):
    # The index tag used to recover stable ids across a shuffle must be popped
    # from each record so it never surfaces in sample metadata.
    records = [{"input": f"Q{i}", "target": f"A{i}"} for i in range(6)]

    def fake_load_dataset(*_a, **_k):
        return _FakeHFDataset(records)

    _install_fake_datasets_full(
        monkeypatch, tmp_path, fake_load_dataset, lambda *_a, **_k: None
    )

    from inspect_ai.dataset import hf_dataset

    ds = hf_dataset(
        path="org/ds",
        split="test",
        auto_id=True,
        shuffle=True,
        seed=1,
        cached=False,
    )
    assert all("__inspect_auto_id_index__" not in (s.metadata or {}) for s in ds)


def test_hf_dataset_auto_id_custom_mapping_stable_ids_and_order(tmp_path, monkeypatch):
    # Regression (#4459): the custom-RecordToSample fallback materializes the
    # split to assign ids over the unshuffled order, then reorders record
    # groups by replaying the shuffle permutation (which depends only on
    # dataset length and seed — approach from #4777). Ids must be stable
    # across seeds AND row order for a given seed must match the lazy
    # FieldSpec path, so switching to a custom mapping never changes which
    # records a seed samples.
    from inspect_ai.dataset import Sample, hf_dataset

    records = [{"input": f"Q{i}", "target": f"A{i}"} for i in range(6)]

    def fake_load_dataset(*_a, **_k):
        return _FakeHFDataset(records)

    _install_fake_datasets_full(
        monkeypatch, tmp_path, fake_load_dataset, lambda *_a, **_k: None
    )

    def to_sample(record):
        return Sample(input=record["input"], target=record["target"])

    def load(seed, sample_fields):
        return hf_dataset(
            path="org/ds",
            split="test",
            sample_fields=sample_fields,
            auto_id=True,
            shuffle=True,
            seed=seed,
            cached=False,
        )

    custom = load(1, to_sample)
    # ids attach to records (original-order numbering), stable across seeds
    assert {s.input: s.id for s in custom} == {f"Q{i}": i + 1 for i in range(6)}
    assert {s.input: s.id for s in load(2, to_sample)} == {
        f"Q{i}": i + 1 for i in range(6)
    }
    # row order for a given seed matches the lazy FieldSpec path
    assert [s.input for s in custom] == [s.input for s in load(1, None)]


def test_hf_dataset_auto_id_multi_sample_mapping_ids_and_limit(tmp_path, monkeypatch):
    # A RecordToSample emitting several samples per record assigns ids in
    # unshuffled global order (each id depends on every preceding record's
    # sample count), and `limit` selects records (groups), not samples —
    # matching what shuffle(seed).select(range(limit)) has always done.
    from inspect_ai.dataset import Sample, hf_dataset

    records = [{"input": f"Q{i}", "target": f"A{i}"} for i in range(4)]

    def to_samples(record):
        n = int(record["input"][1:])
        return [
            Sample(input=f"{record['input']}.{part}", target=record["target"])
            for part in range(n % 2 + 1)  # Q0/Q2 -> 1 sample, Q1/Q3 -> 2
        ]

    def fake_load_dataset(*_a, **_k):
        return _FakeHFDataset(records)

    _install_fake_datasets_full(
        monkeypatch, tmp_path, fake_load_dataset, lambda *_a, **_k: None
    )

    def load(seed, limit=None):
        return hf_dataset(
            path="org/ds",
            split="test",
            sample_fields=to_samples,
            auto_id=True,
            shuffle=True,
            seed=seed,
            limit=limit,
            cached=False,
        )

    # unshuffled global order is Q0.0=1, Q1.0=2, Q1.1=3, Q2.0=4, Q3.0=5, Q3.1=6
    expected_ids = {"Q0.0": 1, "Q1.0": 2, "Q1.1": 3, "Q2.0": 4, "Q3.0": 5, "Q3.1": 6}
    assert {s.input: s.id for s in load(1)} == expected_ids
    assert {s.input: s.id for s in load(2)} == expected_ids

    # limit=2 keeps the first two shuffled *records* with their sample groups
    # intact and their stable ids
    limited = load(1, limit=2)
    full = load(1)
    limited_records = [s.input.split(".")[0] for s in limited]
    assert limited_records == [s.input.split(".")[0] for s in full[0 : len(limited)]]
    assert all(s.id == expected_ids[s.input] for s in limited)


def test_hf_dataset_cache_key_includes_revision(tmp_path, monkeypatch) -> None:
    # Regression: loading with revision="X" must not poison the cache for a
    # subsequent default (revision=None) load of the same dataset.
    def fake_load_dataset(*_a, revision=None, **_k):
        target = revision or "default"
        ds = _FakeHFDataset([{"input": "q", "target": target}])
        # record which revision is cached in the saved directory
        orig_save = ds.save_to_disk

        def save(path):
            orig_save(path)
            Path(path, "target").write_text(target)

        ds.save_to_disk = save
        return ds

    def fake_load_from_disk(path):
        # return whatever was last saved at this path
        target = Path(path, "target").read_text()
        return _FakeHFDataset([{"input": "q", "target": target}])

    _install_fake_datasets_full(
        monkeypatch, tmp_path, fake_load_dataset, fake_load_from_disk
    )

    from inspect_ai.dataset import hf_dataset

    # first load pins a specific revision
    ds_pinned = hf_dataset(path="org/ds", split="test", revision="abc123")
    assert ds_pinned[0].target == "abc123"

    # second load asks for the default branch; must NOT serve the pinned
    # revision from cache
    ds_default = hf_dataset(path="org/ds", split="test")
    assert ds_default[0].target == "default", (
        "default-revision load returned data cached from revision='abc123'"
    )


def test_hf_dataset_cache_hit_does_not_invoke_retry(tmp_path, monkeypatch):
    # Regression guard: cache-hit must skip the retry wrapper, otherwise a
    # corrupted local cache would stall behind the 5-minute backoff window.
    import sys
    import types

    from inspect_ai._util.file import safe_filename
    from inspect_ai._util.hash import mm3_hash

    monkeypatch.setattr(
        "inspect_ai.dataset._sources.hf.inspect_cache_dir",
        lambda *_a, **_k: str(tmp_path),
    )

    path = "test/cache-hit-dataset"
    split = "test"
    # must match the hash formula in hf_dataset
    dataset_hash = mm3_hash(f"{path}{None}{None}{split}{None}{{}}")
    cache_dir = tmp_path / f"{safe_filename(path)}-{dataset_hash}"
    cache_dir.mkdir()

    fake_dataset = SimpleNamespace(
        to_list=lambda: [{"input": "x", "target": "y"}],
    )

    def must_not_call_load_dataset(*_a, **_k):
        pytest.fail("datasets.load_dataset must not be called on cache hit")

    fake = types.ModuleType("datasets")
    fake.load_dataset = must_not_call_load_dataset
    fake.load_from_disk = lambda *_a, **_k: fake_dataset
    monkeypatch.setitem(sys.modules, "datasets", fake)
    monkeypatch.setattr(
        "inspect_ai.dataset._sources.hf.verify_required_version",
        lambda *_a, **_k: None,
    )

    def must_not_call_retry(_fn):
        pytest.fail("_call_with_hf_retry must not wrap the cache-hit branch")

    monkeypatch.setattr(
        "inspect_ai.dataset._sources.hf._call_with_hf_retry", must_not_call_retry
    )

    from inspect_ai.dataset import hf_dataset

    result = hf_dataset(path=path, split=split)
    assert len(result) == 1


def test_hf_dataset_stops_retrying_timeout_at_attempt_limit(
    fast_retry, tmp_path, monkeypatch
):
    httpx = pytest.importorskip("httpx")
    monkeypatch.setattr("inspect_ai.dataset._sources.hf._hf_max_tries", lambda: 3)
    calls = 0

    def fake_load_dataset(*_a, **_k):
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("timed out")

    _install_fake_datasets_full(
        monkeypatch, tmp_path, fake_load_dataset, lambda *_a, **_k: None
    )

    from inspect_ai.dataset import hf_dataset

    with pytest.raises(httpx.ReadTimeout):
        hf_dataset(path="org/ds", split="test", cached=False)
    assert calls == 3


@pytest.mark.parametrize("retry,expected_calls", [(True, 2), (False, 1)])
def test_hf_dataset_retries_httpx_timeout(
    retry, expected_calls, fast_retry, tmp_path, monkeypatch
):
    httpx = pytest.importorskip("httpx")
    calls = 0

    def fake_load_dataset(*_a, **_k):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("timed out")
        return _FakeHFDataset([{"input": "a", "target": "1"}])

    _install_fake_datasets_full(
        monkeypatch, tmp_path, fake_load_dataset, lambda *_a, **_k: None
    )

    from inspect_ai.dataset import hf_dataset

    if retry:
        assert len(hf_dataset(path="org/ds", split="test", cached=False)) == 1
    else:
        with pytest.raises(httpx.ReadTimeout):
            hf_dataset(path="org/ds", split="test", cached=False, retry=False)
    assert calls == expected_calls


class _ArrowHFDataset(_FakeHFDataset):
    """Fake that saves as `datasets` does: an Arrow stream in place, metadata last."""

    on_partial_save: Callable[[], None] | None = None
    loaded_from: str | None = None

    def shuffle(self, seed=None, keep_in_memory=False):
        if self.loaded_from is not None and not keep_in_memory:
            # like `datasets`, write the shuffle indices next to the loaded data
            (Path(self.loaded_from) / "cache-indices.arrow").write_bytes(b"")
        return super().shuffle(seed)

    def save_to_disk(self, path: str) -> None:
        import pyarrow as pa

        os.makedirs(path, exist_ok=True)
        table = pa.Table.from_pylist(self._records)
        with pa.OSFile(os.path.join(path, "data.arrow"), "wb") as sink:
            with pa.ipc.new_stream(sink, table.schema) as writer:
                for i, batch in enumerate(table.to_batches(max_chunksize=2)):
                    writer.write_batch(batch)
                    if i == 0 and _ArrowHFDataset.on_partial_save is not None:
                        sink.flush()
                        _ArrowHFDataset.on_partial_save()
        (Path(path) / "state.json").write_text("{}")

    @staticmethod
    def load_from_disk(path: str) -> "_ArrowHFDataset":
        import pyarrow as pa

        if not (Path(path) / "state.json").exists():
            raise FileNotFoundError(f"Directory {path} is not a `Dataset` directory")
        with pa.OSFile(os.path.join(path, "data.arrow"), "rb") as source:
            dataset = _ArrowHFDataset(pa.ipc.open_stream(source).read_all().to_pylist())
        dataset.loaded_from = path
        return dataset


_CACHED_ROWS = 6


def _entries(cache_dir: Path) -> list[Path]:
    """Cache entries and leftover staging directories, without lock files."""
    return [p for p in cache_dir.iterdir() if p.suffix != ".lock"]


@pytest.fixture
def load_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., int]:
    """Load through hf_dataset() and its on-disk cache; returns the row count."""
    from inspect_ai.dataset import hf_dataset

    records = [{"input": str(i), "target": "t"} for i in range(_CACHED_ROWS)]
    _install_fake_datasets_full(
        monkeypatch,
        tmp_path,
        lambda *_a, **_k: _ArrowHFDataset(records),
        _ArrowHFDataset.load_from_disk,
    )
    monkeypatch.setattr(_ArrowHFDataset, "on_partial_save", None)

    def load(**kwargs: Any) -> int:
        return len(hf_dataset("org/ds", split="test", retry=False, **kwargs))

    return load


def _interrupt() -> None:
    raise KeyboardInterrupt


def test_hf_dataset_interrupted_first_save_is_not_cached(
    load_cached: Callable[..., int], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_ArrowHFDataset, "on_partial_save", _interrupt)
    with pytest.raises(KeyboardInterrupt):
        load_cached()
    monkeypatch.setattr(_ArrowHFDataset, "on_partial_save", None)

    assert _entries(tmp_path) == []
    assert load_cached() == _CACHED_ROWS


def test_hf_dataset_interrupted_refresh_keeps_complete_entry(
    load_cached: Callable[..., int], monkeypatch: pytest.MonkeyPatch
) -> None:
    load_cached()
    monkeypatch.setattr(_ArrowHFDataset, "on_partial_save", _interrupt)
    with pytest.raises(KeyboardInterrupt):
        load_cached(cached=False)
    monkeypatch.setattr(_ArrowHFDataset, "on_partial_save", None)

    assert load_cached() == _CACHED_ROWS


def test_hf_dataset_load_during_refresh_reads_complete_entry(
    load_cached: Callable[..., int], monkeypatch: pytest.MonkeyPatch
) -> None:
    load_cached()
    during: list[int] = []
    monkeypatch.setattr(
        _ArrowHFDataset, "on_partial_save", lambda: during.append(load_cached())
    )
    load_cached(cached=False)

    assert during == [_CACHED_ROWS]


def test_hf_dataset_failed_replace_restores_previous_entry(
    load_cached: Callable[..., int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    load_cached()
    (entry,) = _entries(tmp_path)
    rename = os.rename

    def fail_publish(src: str, dst: str) -> None:
        if os.path.basename(src) == "dataset":
            raise PermissionError("in use")
        rename(src, dst)

    monkeypatch.setattr(os, "rename", fail_publish)
    assert load_cached(cached=False) == _CACHED_ROWS
    assert "Could not update dataset cache" in caplog.text
    assert _entries(tmp_path) == [entry]
    assert (entry / "state.json").exists()


def test_hf_dataset_incomplete_entry_is_reloaded_with_warning(
    load_cached: Callable[..., int], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    load_cached()
    (entry,) = _entries(tmp_path)
    (entry / "state.json").unlink()

    assert load_cached() == _CACHED_ROWS
    assert "could not read dataset cache entry" in caplog.text
    assert (entry / "state.json").exists()


def test_hf_dataset_shuffled_cache_hit_leaves_entry_unchanged(
    load_cached: Callable[..., int], tmp_path: Path
) -> None:
    load_cached()
    (entry,) = _entries(tmp_path)
    before = sorted(p.name for p in entry.iterdir())

    assert load_cached(shuffle=1) == _CACHED_ROWS
    assert sorted(p.name for p in entry.iterdir()) == before


def test_hf_dataset_creates_missing_cache_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inspect_ai.dataset import hf_dataset

    cache_dir = tmp_path / "missing" / "hf_datasets"
    records = [{"input": str(i), "target": "t"} for i in range(_CACHED_ROWS)]
    _install_fake_datasets_full(
        monkeypatch,
        cache_dir,
        lambda *_a, **_k: _ArrowHFDataset(records),
        _ArrowHFDataset.load_from_disk,
    )

    dataset = hf_dataset("org/ds", split="test", cached=False, retry=False)
    assert len(dataset) == _CACHED_ROWS
    assert len(_entries(cache_dir)) == 1


def test_hf_dataset_cache_lock_unavailable_reads_entry_with_warning(
    load_cached: Callable[..., int],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import filelock

    load_cached()

    def read_only(*_a: Any, **_k: Any) -> None:
        raise PermissionError(13, "Permission denied")

    # chmod would not stop a CI job running as root
    monkeypatch.setattr(filelock.FileLock, "acquire", read_only)
    assert load_cached() == _CACHED_ROWS
    assert "without a lock" in caplog.text


class _ShardedHFDataset(_FakeHFDataset):
    """Fake that, like `datasets`, saves several shards and opens them one by one."""

    SHARDS = 3
    after_first_shard: Callable[[], None] | None = None

    def save_to_disk(self, path: str) -> None:
        os.makedirs(path, exist_ok=True)
        n, files, start = len(self._records), [], 0
        for k in range(self.SHARDS):
            size = n // self.SHARDS + (1 if k < n % self.SHARDS else 0)
            files.append(f"data-{k:05d}-of-{self.SHARDS:05d}.json")
            shard = self._records[start : start + size]
            Path(path, files[-1]).write_text(json.dumps(shard))
            start += size
        Path(path, "state.json").write_text(json.dumps({"_data_files": files}))

    @staticmethod
    def load_from_disk(path: str) -> "_ShardedHFDataset":
        state = json.loads(Path(path, "state.json").read_text())
        records: list[dict[str, Any]] = []
        for i, filename in enumerate(state["_data_files"]):
            records.extend(json.loads(Path(path, filename).read_text()))
            if i == 0 and _ShardedHFDataset.after_first_shard is not None:
                _ShardedHFDataset.after_first_shard()
        return _ShardedHFDataset(records)


def test_hf_dataset_refresh_while_opening_shards_does_not_mix_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inspect_ai.dataset import hf_dataset

    source: dict[str, Any] = {"tag": "old", "rows": 6}

    def load_dataset(*_a: Any, **_k: Any) -> _ShardedHFDataset:
        rows = range(source["rows"])
        return _ShardedHFDataset([{"input": f"{source['tag']}{i}"} for i in rows])

    _install_fake_datasets_full(
        monkeypatch, tmp_path, load_dataset, _ShardedHFDataset.load_from_disk
    )

    def load(**kwargs: Any) -> list[str]:
        dataset = hf_dataset("org/ds", split="test", retry=False, **kwargs)
        return [str(sample.input) for sample in dataset]

    old = load()
    source.update(tag="new", rows=10)
    errors: list[BaseException] = []

    def refresh() -> None:
        try:
            load(cached=False)
        except BaseException as ex:
            errors.append(ex)

    writer = threading.Thread(target=refresh)

    def refresh_between_shards() -> None:
        writer.start()
        # the refresh would publish within this time if nothing held it back
        writer.join(timeout=1)

    monkeypatch.setattr(_ShardedHFDataset, "after_first_shard", refresh_between_shards)
    during = load()
    monkeypatch.setattr(_ShardedHFDataset, "after_first_shard", None)
    writer.join()

    assert errors == []
    assert during == old
    assert load() == [f"new{i}" for i in range(10)]


def _write_questions(path: Path, *questions: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [json.dumps({"input": question, "target": "a"}) for question in questions]
    path.write_text("\n".join(rows), encoding="utf-8")


@pytest.fixture
def real_datasets(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Any:
    """The real `datasets` package, offline, with empty caches."""
    datasets = pytest.importorskip("datasets")
    # a short path, as `datasets` nests deeply and Windows limits the length
    caches = tmp_path_factory.mktemp("hf")
    monkeypatch.setattr(datasets.config, "HF_DATASETS_CACHE", caches / "hub")
    for flag in ("HF_HUB_OFFLINE", "HF_DATASETS_OFFLINE"):  # name varies by version
        monkeypatch.setattr(datasets.config, flag, True, raising=False)
    monkeypatch.setattr(
        "inspect_ai.dataset._sources.hf.inspect_cache_dir",
        lambda *_a, **_k: str(caches / "inspect"),
    )
    return datasets


@pytest.mark.parametrize(
    "source",
    [
        {"path": "json", "data_files": "questions.jsonl"},
        {"path": "json", "data_files": {"train": ["questions.jsonl"]}},
        {"path": "json", "data_files": "*.jsonl"},
        {"path": "json", "data_dir": "."},
        {"path": "json"},
        {"path": "../data"},
    ],
    ids=["file", "mapping", "glob", "data_dir", "format", "folder"],
)
def test_hf_dataset_reads_current_local_files(
    source: dict[str, Any],
    real_datasets: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from inspect_ai.dataset import hf_dataset

    def load() -> list[Any]:
        return [sample.input for sample in hf_dataset(split="train", **source)]

    # the same relative path names a different file in each project
    capitals = tmp_path / "capitals" / "data" / "questions.jsonl"
    sums = tmp_path / "sums" / "data" / "questions.jsonl"
    for questions in (capitals, sums):
        _write_questions(questions, str(questions))
        monkeypatch.chdir(questions.parent)
        assert load() == [str(questions)]

    # an edit is picked up
    _write_questions(sums, "edited", "added")
    os.utime(sums, (0, 0))
    assert load() == ["edited", "added"]


@pytest.mark.parametrize(
    ("source", "cached"),
    [
        ({"path": "org/ds"}, True),
        ({"path": "org/ds", "data_files": "train.json"}, True),
        ({"path": "gsm8k", "data_dir": "main"}, True),
        ({"path": "a_file"}, True),  # shares its name with a local file
        ({"path": "."}, False),
        ({"path": "script.py"}, False),
        ({"path": "json"}, False),
        ({"path": "json", "data_files": "a.json"}, False),
        ({"path": "csv", "data_files": "https://example.com/a.csv"}, False),
    ],
)
def test_hf_dataset_caches_only_hub_datasets(
    source: dict[str, Any],
    cached: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local data isn't saved, or read from an entry an older version saved for it."""
    from inspect_ai.dataset import hf_dataset

    project = tmp_path / "project"
    project.mkdir()
    (project / "a_file").touch()
    monkeypatch.chdir(project)

    current = [{"input": "current", "target": "a"}]
    saved = [{"input": "saved", "target": "a"}]
    _install_fake_datasets_full(
        monkeypatch,
        tmp_path / "cache",
        lambda *_a, **_k: _FakeHFDataset(current),
        lambda *_a, **_k: _FakeHFDataset(saved),
    )
    monkeypatch.setattr(
        "importlib.util.find_spec",
        lambda name: (
            name.removeprefix("datasets.packaged_modules.") in ("json", "csv") or None
        ),
    )

    def load() -> list[Any]:
        return [s.input for s in hf_dataset(split="train", retry=False, **source)]

    assert load() == ["current"]
    entries = [path for path in tmp_path.glob("cache/*") if path.is_dir()]
    assert len(entries) == (1 if cached else 0)

    # an older version saved local data as well
    with monkeypatch.context() as older:
        older.setattr(
            "inspect_ai.dataset._sources.hf._is_hub_dataset", lambda _path: True
        )
        load()
    assert load() == (["saved"] if cached else ["current"])
