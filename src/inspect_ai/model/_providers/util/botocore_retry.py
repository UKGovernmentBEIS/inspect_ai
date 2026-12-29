"""Retry classification shared by the botocore-based providers."""

from botocore.exceptions import (
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)

# botocore transport-layer exceptions: the connection could not be
# established, was dropped (including mid-body), or timed out. These are
# transient (a redialed request typically succeeds) and are not ClientErrors,
# so they must be classified for retry separately. When botocore's own retries
# are off or exhausted, retrying these is left to Inspect's retry loop.
BOTOCORE_TRANSPORT_ERRORS = (
    EndpointConnectionError,
    ConnectionClosedError,
    ConnectTimeoutError,
    ReadTimeoutError,
)
