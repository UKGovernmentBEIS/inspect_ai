"""The zstd module Inspect uses: the standard library's, or its backport.

Python 3.14 added ``compression.zstd`` (PEP 784). On older versions the
official backport, ``backports.zstd``, provides the same API, so Inspect
needs no compiled zstd package that has to publish wheels for each new
Python version.
"""

import sys

if sys.version_info >= (3, 14):
    try:
        from compression import zstd
    except ImportError as ex:
        # compression.zstd is optional: CPython builds it only when the
        # zstd library is present at build time.
        raise ImportError(
            "Inspect needs the compression.zstd module, which this Python was "
            "built without. Use a Python build that includes it (official "
            "python.org, python:3.x Docker and uv-managed builds do)."
        ) from ex
else:
    from backports import zstd

ZstdError = zstd.ZstdError

__all__ = ["ZstdError", "zstd"]
