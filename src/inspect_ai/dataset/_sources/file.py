import os
from typing import Any
from urllib.parse import urlparse

from .._dataset import (
    Dataset,
    FieldSpec,
    RecordToSample,
)
from .csv import csv_dataset
from .json import json_dataset


def file_dataset(
    file: str,
    sample_fields: FieldSpec | RecordToSample | None = None,
    auto_id: bool = False,
    shuffle: bool | int = False,
    seed: int | None = None,
    shuffle_choices: bool | int | None = None,
    limit: int | None = None,
    dialect: str = "unix",
    encoding: str = "utf-8",
    name: str | None = None,
    fs_options: dict[str, Any] = {},
    fieldnames: list[str] | None = None,
) -> Dataset:
    """Dataset read from a JSON or CSV/TSV file.

    The `file_dataset` function supports reading from CSV, TSV, and JSON files
    (and automatically delegates to the appropriate function to do so). Files
    with a `.tsv` or `.tab` extension are read as tab-delimited. For files that
    use another delimiter, call `csv_dataset()` directly and pass `delimiter`.

    Args:
        file (str): Path to JSON or CSV/TSV file. Can be a local filesystem path or
            a path to an S3 bucket (e.g. "s3://my-bucket"). Use `fs_options`
            to pass arguments through to the `S3FileSystem` constructor.
        sample_fields (FieldSpec | RecordToSample): Method of mapping underlying
            fields in the data source to Sample objects. Pass `None` if the data is already
            stored in `Sample` form (i.e. has "input" and "target" columns.); Pass a
            `FieldSpec` to specify mapping fields by name; Pass a `RecordToSample` to
            handle mapping with a custom function that returns one or more samples.
        auto_id (bool): Assign an auto-incrementing ID for each sample.
        shuffle (bool | int): Randomly shuffle the dataset order. An int (including 0) is used as the seed, so `shuffle=0` shuffles.
        seed: (int | None): Seed used for random shuffle. Only valid with a boolean `shuffle`.
        shuffle_choices: (bool | int | None): Whether to shuffle the choices. If an int is passed, this will be used as the seed when shuffling.
        limit (int | None): Limit the number of records to read.
        dialect (str): CSV dialect ("unix" or "excel", defaults to "unix"). Only
            applies to reading CSV/TSV files.
        encoding (str): Text encoding for file (defaults to "utf-8").
        name (str): Optional name for dataset (for logging). If not specified,
            defaults to the stem of the filename
        fs_options (dict[str, Any]): Optional. Additional arguments to pass through
            to the filesystem provider (e.g. `S3FileSystem`). Use `{"anon": True }`
            if you are accessing a public S3 bucket with no credentials.
        fieldnames (list[str] | None): Optional. A list of fieldnames to use for the CSV/TSV.
            If None, the values in the first row of the file will be used as the fieldnames.
            Useful for files without a header. Only applies to reading CSV/TSV files.

    Returns:
        Dataset read from JSON or CSV/TSV file.
    """
    ext = _file_extension(file)

    match ext:
        case ".json" | ".jsonl":
            return json_dataset(
                json_file=file,
                sample_fields=sample_fields,
                auto_id=auto_id,
                shuffle=shuffle,
                seed=seed,
                shuffle_choices=shuffle_choices,
                limit=limit,
                encoding=encoding,
                name=name,
                fs_options=fs_options,
            )
        case ".csv" | ".tsv" | ".tab":
            delimiter = "\t" if ext in (".tsv", ".tab") else None
            return csv_dataset(
                csv_file=file,
                sample_fields=sample_fields,
                auto_id=auto_id,
                shuffle=shuffle,
                seed=seed,
                shuffle_choices=shuffle_choices,
                limit=limit,
                dialect=dialect,
                encoding=encoding,
                name=name,
                fs_options=fs_options,
                fieldnames=fieldnames,
                delimiter=delimiter,
            )
        case _:
            raise ValueError(f"No dataset reader for file with extension {ext}")


def _file_extension(file: str) -> str:
    # ``#`` and ``?`` are valid characters in local directory names and in
    # object-store keys (e.g. ``s3://bucket/run#1/data.json``), so they must
    # not be treated as fragment/query delimiters when they appear before
    # the final path segment. Detect the extension from that segment first.
    final_segment = file.replace("\\", "/").rsplit("/", 1)[-1]
    ext = os.path.splitext(final_segment)[1].lower()
    if ext in (".json", ".jsonl", ".csv", ".tsv", ".tab"):
        return ext
    # Fall back to URL parsing so a genuine query string or fragment after
    # the filename (e.g. a presigned ``https://.../data.csv?signature=...``
    # URL) still resolves to the path extension.
    parsed_file = urlparse(file)
    file_path = parsed_file.path if parsed_file.scheme else file
    return os.path.splitext(file_path)[1].lower()
