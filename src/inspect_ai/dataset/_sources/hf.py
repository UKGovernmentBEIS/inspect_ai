# mypy: disable-error-code="unused-ignore"

import contextlib
import importlib
import importlib.util
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

from inspect_ai._util.appdirs import inspect_cache_dir
from inspect_ai._util.error import pip_dependency_error
from inspect_ai._util.file import safe_filename
from inspect_ai._util.hash import mm3_hash
from inspect_ai._util.version import verify_required_version

from .._dataset import (
    Dataset,
    FieldSpec,
    MemoryDataset,
    RecordToSample,
)
from .._util import (
    as_sample_list,
    data_to_samples,
    record_to_sample_fn,
    resolve_shuffle,
    shuffle_choices_if_requested,
)
from .util import check_sample_input_media

logger = logging.getLogger(__name__)

# Retry policy for transient Hugging Face failures. The HF rate-limit
# window is 5 minutes, so cap individual sleeps there.
_HF_RATE_LIMIT_WINDOW_SECS = 5 * 60
_INITIAL_WAIT_SECS = 60
_MAX_TRIES_DEFAULT = 3
_MAX_TRIES_CI = 5
_TRANSIENT_HTTP_STATUSES = {429, 502}

# `datasets` re-raises a Hub timeout as this ConnectionError; some versions
# discard the original cause, so the message is all that identifies it.
_HF_UNREACHABLE_PATTERN = re.compile(
    r"Couldn't reach '.+' on the Hub \(LocalEntryNotFoundError\)"
)
# Values the Hugging Face libraries treat as true for boolean env variables.
_HF_ENV_TRUE_VALUES = {"1", "ON", "YES", "TRUE"}


def _should_retry_hf_error(err: BaseException) -> bool:
    """Return True if `err` is a transient HF failure worth retrying."""
    if _has_httpx_timeout(err):
        return True

    try:
        from huggingface_hub.errors import HfHubHTTPError, LocalEntryNotFoundError

        if isinstance(err, LocalEntryNotFoundError):
            return True
        if isinstance(err, HfHubHTTPError):
            return err.response.status_code in _TRANSIENT_HTTP_STATUSES
    except ImportError:
        pass

    try:
        from datasets.exceptions import DatasetGenerationError  # type: ignore

        if isinstance(err, DatasetGenerationError):
            return True
    except ImportError:
        pass

    if isinstance(err, FileNotFoundError):
        msg = str(err)
        return (
            "An error happened while trying to locate the file on the Hub" in msg
            or "on the Hugging Face Hub either" in msg
        )

    if isinstance(err, ValueError):
        return "Couldn't find cache for" in str(err)

    try:
        from requests.exceptions import ReadTimeout

        if isinstance(err, ReadTimeout):
            return "huggingface.co" in str(err)
    except ImportError:
        pass

    if isinstance(err, ConnectionError):
        return (
            _HF_UNREACHABLE_PATTERN.fullmatch(str(err)) is not None
            and not _hf_offline()
        )

    return False


def _has_httpx_timeout(err: BaseException) -> bool:
    """Whether `err`, or an exception in its cause chain, is an HTTPX timeout.

    Hub 1.x raises `httpx` timeouts and later releases raise `httpx2` timeouts;
    either may be wrapped by another exception on the way out of `datasets`.
    Any timeout is retried (not only those for huggingface.co) because
    `HF_ENDPOINT` can point at a mirror.
    """
    timeout_types: list[type[BaseException]] = []
    for module_name in ("httpx", "httpx2"):
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        timeout_types.append(module.TimeoutException)
    if not timeout_types:
        return False

    seen: set[int] = set()
    current: BaseException | None = err
    while current is not None and id(current) not in seen:
        if isinstance(current, tuple(timeout_types)):
            return True
        seen.add(id(current))
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    return False


def _hf_offline() -> bool:
    """Whether `datasets` is in offline mode, resolved as the library does.

    `HF_DATASETS_OFFLINE` overrides the Hub-wide flag whenever it is set. For
    the Hub-wide flag, a non-empty `HF_HUB_OFFLINE` (even `0`) takes precedence
    over `TRANSFORMERS_OFFLINE`.
    """

    def is_true(value: str | None) -> bool:
        return (value or "").upper() in _HF_ENV_TRUE_VALUES

    datasets_flag = os.getenv("HF_DATASETS_OFFLINE")
    if datasets_flag is not None:
        return is_true(datasets_flag)
    return is_true(os.getenv("HF_HUB_OFFLINE") or os.getenv("TRANSFORMERS_OFFLINE"))


def _hf_max_tries() -> int:
    return _MAX_TRIES_CI if os.getenv("CI") else _MAX_TRIES_DEFAULT


_T = TypeVar("_T")


def _call_with_hf_retry(fn: Callable[[], _T]) -> _T:
    import tenacity.nap
    from tenacity import (
        RetryCallState,
        Retrying,
        retry_if_exception,
        stop_after_attempt,
        wait_random_exponential,
    )

    def log_before_sleep(rs: RetryCallState) -> None:
        if rs.outcome is None:
            return
        ex = rs.outcome.exception()
        if ex is None:
            return
        logger.warning(
            "Hugging Face request failed with %s (attempt %d); retrying in %.1fs",
            type(ex).__name__,
            rs.attempt_number,
            rs.upcoming_sleep,
        )

    retrier = Retrying(
        sleep=tenacity.nap.sleep,
        retry=retry_if_exception(_should_retry_hf_error),
        wait=wait_random_exponential(
            multiplier=_INITIAL_WAIT_SECS, max=_HF_RATE_LIMIT_WINDOW_SECS
        ),
        stop=stop_after_attempt(_hf_max_tries()),
        before_sleep=log_before_sleep,
        reraise=True,
    )
    return retrier(fn)


@contextlib.contextmanager
def _cache_lock(cache_dir: str) -> Iterator[None]:
    """Lock held while a cache entry is read or replaced.

    `load_from_disk()` opens an entry's files one by one, so a replacement in
    between would mix files from two versions. The lock is held only while
    the files are opened or the entry is renamed: opened files stay readable
    after the entry is replaced. If the lock file can't be created (e.g. a
    read-only cache), the entry is used without it.
    """
    from filelock import FileLock

    lock = FileLock(f"{cache_dir}.lock")
    try:
        lock.acquire()
        locked = True
    except OSError as ex:
        logger.warning("Using dataset cache %s without a lock: %s", cache_dir, ex)
        locked = False
    try:
        yield
    finally:
        if locked:
            lock.release()


def _save_to_cache(dataset: Any, cache_dir: str) -> None:
    """Save a dataset to its cache directory once it is complete.

    `save_to_disk()` writes data in place and metadata last, so an unfinished
    save in the cache directory could be read as a shorter dataset. Save to a
    temporary sibling and rename it into place instead.
    """
    os.makedirs(os.path.dirname(cache_dir), exist_ok=True)
    staging = tempfile.mkdtemp(prefix=".inspect_tmp_", dir=os.path.dirname(cache_dir))
    replaced = os.path.join(staging, "replaced")
    try:
        complete = os.path.join(staging, "dataset")
        dataset.save_to_disk(complete)
        with _cache_lock(cache_dir):
            try:
                if os.path.exists(cache_dir):
                    os.rename(cache_dir, replaced)
                os.rename(complete, cache_dir)
            except OSError as ex:
                # e.g. (Windows) another process has the entry open. The
                # dataset is already loaded, so only caching is lost.
                logger.warning("Could not update dataset cache %s: %s", cache_dir, ex)
            finally:
                # put the previous entry back if its replacement didn't make it
                if os.path.exists(replaced) and not os.path.exists(cache_dir):
                    with contextlib.suppress(OSError):
                        os.rename(replaced, cache_dir)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _is_hub_dataset(path: str) -> bool:
    """Whether `load_dataset()` looks for this path on the Hugging Face Hub.

    It first looks for a file format ("json", "csv"), then for a local directory
    (or a script, before datasets 4).
    """
    is_format = path.isidentifier() and importlib.util.find_spec(
        f"datasets.packaged_modules.{path}"
    )
    return not (is_format or os.path.isdir(path) or path.endswith(".py"))


def hf_dataset(
    path: str,
    split: str,
    name: str | None = None,
    data_dir: str | None = None,
    revision: str | None = None,
    sample_fields: FieldSpec | RecordToSample | None = None,
    auto_id: bool = False,
    shuffle: bool | int = False,
    seed: int | None = None,
    shuffle_choices: bool | int | None = None,
    limit: int | None = None,
    trust: bool = False,
    cached: bool = True,
    retry: bool = True,
    **kwargs: Any,
) -> Dataset:
    """Datasets read using the Hugging Face `datasets` package.

    The `hf_dataset` function supports reading datasets using the Hugging Face
    `datasets` package, including remote datasets on Hugging Face Hub.

    Args:
      path: Path or name of the dataset. Depending on path, the dataset
        builder that is used comes from a generic dataset script (JSON, CSV,
        Parquet, text etc.) or from the dataset script (a python file) inside
        the dataset directory.
      split: Which split of the data to load.
      name: Name of the dataset configuration.
      data_dir: data_dir of the dataset configuration
        to read data from.
      revision: Specific revision to load (e.g. "main", a branch
        name, or a specific commit SHA). When using `revision` the `cached` option
        is ignored and datasets are revalidated on Hugging Face before loading.
      sample_fields: Method of mapping underlying
        fields in the data source to Sample objects. Pass `None` if the data is already
        stored in `Sample` form (i.e. has "input" and "target" columns.); Pass a
        `FieldSpec` to specify mapping fields by name; Pass a `RecordToSample` to
          handle mapping with a custom function that returns one or more samples.
      auto_id: Assign an auto-incrementing ID for each sample.
      shuffle: Randomly shuffle the dataset order. An int (including 0) is used as the seed, so `shuffle=0` shuffles.
      seed: Seed used for random shuffle. Only valid with a boolean `shuffle`.
      shuffle_choices: Whether to shuffle the choices. If an int is passed, this will be used as the seed when shuffling.
      limit: Limit the number of records to read.
      trust: Whether or not to allow for datasets defined on the Hub
        using a dataset script. This option should only be set to True for
        repositories you trust and in which you have read the code, as it
        will execute code present on the Hub on your local machine.
      cached: By default, datasets are read once from HuggingFace
        Hub and then cached for future reads. Pass `cached=False` to force
        re-reading the dataset from Hugging Face. Ignored when the `revision`
        option is specified. Inspect only caches datasets from the Hub. For a
        format such as "json" or a local directory, `datasets` checks the files
        for changes on each load.
      retry: Retry transient Hugging Face errors (rate limits, timeouts,
        Hub-unreachable cache misses) with exponential backoff. Pass
        `False` to disable.
      **kwargs (dict[str, Any]): Additional arguments to pass through to the
          `load_dataset` function of the `datasets` package.

    Returns:
        Dataset read from Hugging Face
    """
    resolved_shuffle = resolve_shuffle(shuffle, seed)

    # ensure we have the datasets package (>= v2.16, which supports trust_remote_code)
    FEATURE = "Hugging Face Datasets"
    PACKAGE = "datasets"
    VERSION = "2.16.0"
    try:
        import datasets  # type: ignore
    except ImportError:
        raise pip_dependency_error(FEATURE, [PACKAGE])
    verify_required_version(FEATURE, PACKAGE, VERSION)

    # resolve data_to_sample function
    data_to_sample = record_to_sample_fn(sample_fields)

    # generate a unique cache dir for this dataset (revision must be part of
    # the key so that loading a pinned revision does not poison the cache for
    # later default-revision loads, and vice versa)
    dataset_hash = mm3_hash(f"{path}{name}{data_dir}{split}{revision}{kwargs}")
    datasets_cache_dir = inspect_cache_dir("hf_datasets")
    dataset_cache_dir = os.path.join(
        datasets_cache_dir, f"{safe_filename(path)}-{dataset_hash}"
    )
    # The arguments identify a Hub dataset, but not a local file: it can be
    # edited, or be another file in another directory. `datasets` checks for that.
    use_cache = _is_hub_dataset(path)
    dataset: Any = None
    if use_cache and cached and revision is None:
        try:
            with _cache_lock(dataset_cache_dir):
                if os.path.exists(dataset_cache_dir):
                    dataset = datasets.load_from_disk(dataset_cache_dir)
        except FileNotFoundError as ex:
            # left by a save that never finished
            logger.warning(
                "Reloading %s: could not read dataset cache entry (%s)", path, ex
            )
    if dataset is None:

        def _load() -> Any:
            print(f"Loading dataset {path} from Hugging Face...")
            return datasets.load_dataset(  # type: ignore
                path=path,
                name=name,
                data_dir=data_dir,
                split=split,
                revision=revision,
                trust_remote_code=trust,
                **kwargs,
            )

        dataset = _call_with_hf_retry(_load) if retry else _load()
        if use_cache:
            _save_to_cache(dataset, dataset_cache_dir)

    # Assigning auto ids once shuffling is involved needs care: an id must
    # track its *record* (mirroring csv/json), not the record's shuffled
    # position (#4459). For the common case (sample_fields is None or a
    # FieldSpec, a 1:1 record->sample mapping) we tag each row with its
    # original index before shuffling and recover the id afterwards, keeping
    # HF's lazy shuffle(seed).select(limit) ordering (and materializing only
    # `limit` rows) intact. A custom RecordToSample may emit multiple samples
    # per record, so there an id depends on every preceding record's sample
    # count and can only be assigned against the full unshuffled order --
    # forcing us to materialize the split and replay the shuffle in memory.
    custom_mapping = sample_fields is not None and not isinstance(
        sample_fields, FieldSpec
    )
    materialize_for_ids = auto_id and resolved_shuffle.enabled and custom_mapping

    if materialize_for_ids:
        # Assign auto ids over the unshuffled records, then reorder whole
        # record groups by the same permutation `datasets.Dataset.shuffle`
        # would apply -- it depends only on dataset length and seed -- so the
        # row order (and which records a limit selects) for a given seed is
        # identical to the lazy path below.
        groups = [
            as_sample_list(data_to_sample(record)) for record in dataset.to_list()
        ]
        next_id = 1
        for group in groups:
            for group_sample in group:
                group_sample.id = next_id
                next_id += 1
        permutation = datasets.Dataset.from_dict(
            {"index": list(range(len(groups)))}
        ).shuffle(seed=resolved_shuffle.seed)["index"]
        groups = [groups[index] for index in permutation]
        if limit is not None:
            groups = groups[:limit]
        samples = [group_sample for group in groups for group_sample in group]
    else:
        index_col = "__inspect_auto_id_index__"
        recover_ids = auto_id and resolved_shuffle.enabled  # implies a 1:1 mapping here
        if recover_ids:
            dataset = dataset.add_column(index_col, list(range(len(dataset))))
        if resolved_shuffle.enabled:
            # by default the shuffle indices are written into the cache entry,
            # which another process may be replacing
            dataset = dataset.shuffle(seed=resolved_shuffle.seed, keep_in_memory=True)
        if limit is not None:
            dataset = dataset.select(range(min(limit, len(dataset))))
        records = dataset.to_list()
        if recover_ids:
            # pop the tag so it can't leak into sample metadata
            indices = [record.pop(index_col) for record in records]
            samples = data_to_samples(records, data_to_sample, False)
            for sample, index in zip(samples, indices):
                sample.id = index + 1
        else:
            samples = data_to_samples(records, data_to_sample, auto_id)

    memory_dataset = MemoryDataset(
        samples=samples,
        name=Path(path).stem if Path(path).exists() else path,
        location=path,
        shuffled=resolved_shuffle.enabled,
    )

    # input read from data (not built by a record_to_sample function) may not
    # reference media files on the host
    if not callable(sample_fields):
        check_sample_input_media(memory_dataset, None)

    shuffle_choices_if_requested(memory_dataset, shuffle_choices)

    return memory_dataset
