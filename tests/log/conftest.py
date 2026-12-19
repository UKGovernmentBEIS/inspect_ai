import contextlib
import os
import socket
from typing import TYPE_CHECKING, Iterator
from urllib.parse import urlsplit

import boto3
import pytest

from inspect_ai._util.file import filesystem

if TYPE_CHECKING:
    from test_helpers.chunked_corpus import ChunkedCorpus


# Chunked-format corpora (large-samples effort): converted once per
# session; imports are function-local so conftest stays light for runs
# that never request them.


@pytest.fixture(scope="session")
def chunked_corpus(tmp_path_factory: pytest.TempPathFactory) -> "ChunkedCorpus":
    """Chunked conversions of every test `.eval` log (default chunk size).

    Realistic writer-policy corpus: most samples fit a single chunk.
    """
    from test_helpers.chunked_corpus import build_chunked_corpus

    from inspect_ai.log._recorders.chunked.format import DEFAULT_CHUNK_SIZE

    return build_chunked_corpus(
        tmp_path_factory.mktemp("chunked_corpus"), DEFAULT_CHUNK_SIZE
    )


@pytest.fixture(scope="session")
def chunked_corpus_small_chunks(
    tmp_path_factory: pytest.TempPathFactory,
) -> "ChunkedCorpus":
    """Chunked conversions with a tiny chunk size (multi-chunk samples)."""
    from test_helpers.chunked_corpus import (
        CORPUS_SMALL_CHUNK_SIZE,
        build_chunked_corpus,
    )

    return build_chunked_corpus(
        tmp_path_factory.mktemp("chunked_corpus_small"), CORPUS_SMALL_CHUNK_SIZE
    )


def _resolves(host: str) -> bool:
    try:
        socket.getaddrinfo(host, None)
    except OSError:
        return False
    return True


@pytest.fixture
def s3_access_point(
    mock_s3: None, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[str, str]]:
    """An access point ARN and the moto bucket it reaches.

    botocore sends an access point's requests to `<name>-<account>.<endpoint
    host>`, which moto serves as the bucket `<name>-<account>`.
    """
    if not _resolves("ap-123456789012.localhost"):
        pytest.skip("needs *.localhost")
    port = urlsplit(os.environ["AWS_ENDPOINT_URL"]).port
    monkeypatch.setenv("AWS_ENDPOINT_URL", f"http://localhost:{port}")
    s3fs = filesystem("s3://test-bucket").fs
    s3fs.clear_instance_cache()
    s3 = boto3.client("s3")
    with contextlib.suppress(s3.exceptions.BucketAlreadyOwnedByYou):
        s3.create_bucket(
            Bucket="ap-123456789012",
            CreateBucketConfiguration={"LocationConstraint": "us-west-1"},
        )
    yield "arn:aws:s3:us-west-1:123456789012:accesspoint/ap", "ap-123456789012"
    s3fs.clear_instance_cache()
