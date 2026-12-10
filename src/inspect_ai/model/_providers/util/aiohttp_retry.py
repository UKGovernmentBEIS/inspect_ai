"""Retry classification shared by the providers on an aiohttp transport."""

import aiohttp


def is_truncated_payload(ex: BaseException) -> bool:
    """Whether `ex` is an aiohttp response body cut off mid-stream.

    A connection reset by the peer or an intermediary truncates the body; that
    is transient, not a request defect. aiohttp raises `ClientPayloadError`
    with the body parser's error as `__cause__`. `PayloadEncodingError` covers
    the chunked (`TransferEncodingError`) and Content-Length
    (`ContentLengthError`) framings of a cut-off body; a payload error with
    any other cause, or none, is not retried.
    """
    return isinstance(ex, aiohttp.ClientPayloadError) and isinstance(
        ex.__cause__, aiohttp.http_exceptions.PayloadEncodingError
    )
