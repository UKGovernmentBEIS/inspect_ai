"""LFS transparent fallback for directories containing pointer files.

Inspect no longer uses this package. It stays because inspect_scout imports
it; delete it once Scout no longer does.
"""

from .exceptions import LFSError
from .resolver import resolve_lfs_directory, resolve_lfs_directory_verbose

__all__ = ["LFSError", "resolve_lfs_directory", "resolve_lfs_directory_verbose"]
