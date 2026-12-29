"""Meta-test for the ``mock_s3`` fixture's endpoint host.

``ThreadedMotoServer`` binds ``0.0.0.0`` by default and the fixture builds
``AWS_ENDPOINT_URL`` from that bind address. On Windows that breaks fixture
setup for every ``mock_s3`` test with ``WinError 10049`` because Windows
refuses connections to ``0.0.0.0``, so the fixture must bind a connectable
loopback address instead.
"""

import os
from urllib.parse import urlsplit

import boto3


def test_mock_s3_endpoint_is_a_connectable_loopback(mock_s3: None) -> None:
    endpoint = os.environ["AWS_ENDPOINT_URL"]
    host = urlsplit(endpoint).hostname
    assert host in {"127.0.0.1", "localhost", "::1"}, (
        f"mock_s3 endpoint {endpoint} must use a loopback host, not {host!r}"
    )
    buckets = boto3.client("s3").list_buckets()["Buckets"]
    assert "test-bucket" in {bucket["Name"] for bucket in buckets}
