"""The zstd module Inspect uses: the standard library's, or its backport.

Python 3.14 added ``compression.zstd`` (PEP 784). On older versions the
official backport, ``backports.zstd``, provides the same API, so Inspect
needs no compiled zstd package that has to publish wheels for each new
Python version.
"""

import sys

if sys.version_info >= (3, 14):
    from compression import zstd
else:
    from backports import zstd

ZstdError = zstd.ZstdError

__all__ = ["ZstdError", "zstd"]
