import json
import re
from io import TextIOWrapper
from typing import Any
from urllib.parse import urlparse

import jsonlines

from inspect_ai._util.asyncfiles import is_s3_filename
from inspect_ai._util.file import absolute_file_path, file

from .._dataset import (
    Dataset,
    DatasetReader,
    FieldSpec,
    MemoryDataset,
    RecordToSample,
)
from .._util import (
    data_to_samples,
    record_to_sample_fn,
    resolve_shuffle,
    shuffle_choices_if_requested,
)
from .util import (
    check_sample_input_media,
    dataset_dir,
    default_dataset_name,
    resolve_sample_files,
)

# s3fs treats a trailing `?versionId=<id>` as a version selector rather than
# part of the object key, so it must not hide (or supply) the extension.
_S3_VERSION_SELECTOR = re.compile(r"\?versionId=[^/?#]+$")


def _reader_extension_path(json_file: str) -> str:
    """Return the part of `json_file` whose extension selects the reader.

    A query string or a fragment is URL syntax, so it is stripped before the
    extension is read. That is only true for `http(s)`: in a local path or in
    an object-store key, `#` and `?` are ordinary characters, and treating them
    as URL delimiters hides a `.jsonl` extension that is really there. The one
    exception is the trailing `?versionId=` selector s3fs recognizes on an
    `s3://` address, which is stripped so the object key selects the reader.

    Args:
        json_file: Path or URL of the dataset.

    Returns:
        The string to read the extension from.
    """
    if json_file.lower().startswith(("http://", "https://")):
        return urlparse(json_file).path
    if json_file.lower().startswith("s3://"):
        return _S3_VERSION_SELECTOR.sub("", json_file)
    return json_file


def json_dataset(
    json_file: str,
    sample_fields: FieldSpec | RecordToSample | None = None,
    auto_id: bool = False,
    shuffle: bool | int = False,
    seed: int | None = None,
    shuffle_choices: bool | int | None = None,
    limit: int | None = None,
    encoding: str = "utf-8",
    name: str | None = None,
    fs_options: dict[str, Any] | None = None,
    **reader_kwargs: Any,
) -> Dataset:
    r"""Read dataset from a JSON file.

    Read a dataset from a JSON file containing an array of objects, or
    from a JSON Lines file containing one object per line. These objects may
    already be formatted as `Sample` instances, or may require some mapping using
    the `sample_fields` argument.

    Args:
      json_file: Path to JSON file. Can be a local filesystem path or
        a path to an S3 bucket (e.g. "s3://my-bucket"). Use `fs_options`
        to pass arguments through to the `S3FileSystem` constructor.
      sample_fields: Method of mapping underlying
        fields in the data source to `Sample` objects. Pass `None` if the data is already
        stored in `Sample` form (i.e. object with "input" and "target" fields); Pass a
        `FieldSpec` to specify mapping fields by name; Pass a `RecordToSample` to
        handle mapping with a custom function that returns one or more samples.
      auto_id: Assign an auto-incrementing ID for each sample.
      shuffle: Randomly shuffle the dataset order. An int (including 0) is used as the seed, so `shuffle=0` shuffles.
      seed: Seed used for random shuffle. Only valid with a boolean `shuffle`.
      shuffle_choices: Whether to shuffle the choices. If an int is passed, this will be used as the seed when shuffling.
      limit: Limit the number of records to read.
      encoding: Text encoding for file (defaults to "utf-8").
      name: Optional name for dataset (for logging). If not specified,
        defaults to the stem of the filename.
      fs_options: Optional. Additional arguments to pass through
        to the filesystem provider (e.g. `S3FileSystem`). Use `{"anon": True }`
        if you are accessing a public S3 bucket with no credentials.
      **reader_kwargs: Optional JSON reader options.

    Returns:
        Dataset read from JSON file.
    """
    resolved_shuffle = resolve_shuffle(shuffle, seed)

    # resolve data_to_sample function
    data_to_sample = record_to_sample_fn(sample_fields)

    # pick the right reader for the file extension
    dataset_reader = (
        jsonlines_dataset_reader
        if _reader_extension_path(json_file).lower().endswith(".jsonl")
        else json_dataset_reader
    )

    # use readahead cache by default for s3
    if fs_options is None and is_s3_filename(json_file):
        fs_options = dict(default_fill_cache=True, default_cache_type="readahead")

    # read and convert samples
    with file(json_file, "r", encoding=encoding, fs_options=fs_options or {}) as f:
        name = name if name else default_dataset_name(json_file)
        dataset = MemoryDataset(
            samples=data_to_samples(
                dataset_reader(f, **reader_kwargs), data_to_sample, auto_id
            ),
            name=name,
            location=absolute_file_path(json_file),
        )

        # resolve relative file paths
        resolve_sample_files(dataset)

        # input read from data (not built by a record_to_sample function) may
        # only reference media in the dataset's directory
        if not callable(sample_fields):
            check_sample_input_media(
                dataset, dataset_dir(dataset.location) if dataset.location else None
            )

        # shuffle if requested
        if resolved_shuffle.enabled:
            dataset.shuffle(seed=resolved_shuffle.seed)

        shuffle_choices_if_requested(dataset, shuffle_choices)

        # limit if requested
        if limit is not None:
            return dataset[0:limit]

    return dataset


def jsonlines_dataset_reader(file: TextIOWrapper, **kwargs: Any) -> DatasetReader:
    jsonlines_reader = jsonlines.Reader(file, **kwargs)
    return jsonlines_reader.iter(type=dict, skip_empty=True)


def json_dataset_reader(file: TextIOWrapper, **kwargs: Any) -> DatasetReader:
    data = json.load(file, **kwargs)
    if isinstance(data, list):
        return iter(data)

    if isinstance(data, dict):
        return iter([data])

    raise ValueError(f"Could not read json into a supported type, found: {type(data)=}")
