import datetime
import importlib
import io
import json
import logging
import os
import re
import string
import tempfile
import unicodedata
import weakref
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    BinaryIO,
    Callable,
    Iterator,
    Literal,
    NamedTuple,
    TextIO,
    cast,
    overload,
)
from urllib.parse import quote_from_bytes, urlparse
from urllib.request import url2pathname

import fsspec  # type: ignore
from fsspec.core import split_protocol  # type: ignore
from fsspec.implementations.local import make_path_posix  # type: ignore
from pydantic import BaseModel, Field
from shortuuid import uuid

from inspect_ai._util._async import configured_async_backend, current_async_backend
from inspect_ai._util.azure import (
    AZURE_SCHEMES,
    apply_azure_fs_options,
    is_azure_delete_permission_error,
    is_azure_path,
)
from inspect_ai._util.error import (
    PrerequisiteError,
    WriteConflictError,
    pip_dependency_error,
)
from inspect_ai._util.nofollow import Directory, UnsafePathError
from inspect_ai._util.redact import redact_url
from inspect_ai._util.trace import trace_message

if TYPE_CHECKING:
    import aiohttp

# https://filesystem-spec.readthedocs.io/en/latest/_modules/fsspec/spec.html#AbstractFileSystem
# https://filesystem-spec.readthedocs.io/en/latest/api.html#fsspec.generic.GenericFileSystem

HF_FILESYSTEM_REQUIRED_VERSION = "1.6.0"


OpenTextMode = Literal["r", "a", "w"]
OpenBinaryMode = Literal["rb", "ab", "wb"]


@overload
@contextmanager
def file(
    file: str,
    mode: OpenTextMode,
    encoding: str = "utf-8",
    fs_options: dict[str, Any] = {},
) -> Iterator[io.TextIOWrapper]: ...


@overload
@contextmanager
def file(
    file: str,
    mode: OpenBinaryMode,
    encoding: str = "utf-8",
    fs_options: dict[str, Any] = {},
) -> Iterator[BinaryIO]: ...


@contextmanager
def file(
    file: str,
    mode: OpenTextMode | OpenBinaryMode,
    encoding: str = "utf-8",
    fs_options: dict[str, Any] = {},
) -> Iterator[io.TextIOWrapper] | Iterator[BinaryIO]:
    """Open local or remote file stream.

    Open a file stream for reading or writing. Refer to a local file or
    use a URI with a remove filesystem prefix (e.g. 's3://'). The
    `fsspec` package is used to resolve filesystem URLs.

    Args:
        file (str):
          Local file path or remove filesystem URL (e.g. 's3://')
        mode (str): Mode for accessing file ("r", "rb", "w", "wb", etc.).
        encoding: (str): Encoding for text files (defaults to "utf-8")
        fs_options (dict[str, Any]): Optional. Addional arguments to pass through
          to the filesystem provider (e.g. `S3FileSystem`). Use `{"anon": True }`
          if you are accessing a public S3 bucket with no credentials.

    """
    # yield the file and ensure it is closed when we exit the context
    with open_file(file, mode, encoding, fs_options) as f:
        try:
            yield f
        finally:
            f.close()


def open_file(
    file: str,
    mode: OpenTextMode | OpenBinaryMode,
    encoding: str = "utf-8",
    fs_options: dict[str, Any] = {},
) -> fsspec.core.OpenFile:
    # get the default storage options for the scheme then apply passed options
    options = default_fs_options(file)
    options.update(fs_options)

    # s3 has no directories: fsspec's makedirs before each write is a HeadBucket
    # (then a GetBucketLocation, then a CreateBucket, as each one fails)
    if url_protocol(file) == "s3":
        options.setdefault("auto_mkdir", False)

    if (
        local_files_confined()
        and mode in ("r", "rt", "rb")
        and filesystem(file).is_local()
    ):
        return fsspec.core.OpenFile(
            _ConfinedLocalFileSystem(),
            _ConfinedLocalFileSystem._strip_protocol(file),
            mode=mode,
            encoding=encoding,
        )

    # open the file and return the stream
    return fsspec.open(file, mode=mode, encoding=encoding, **options)


# utility to copy a file
def copy_file(
    input_file: str,
    output_file: str,
    buffer_size: int = 1024 * 1024,
) -> None:
    """Copy a file across filesystems."""
    with file(input_file, "rb") as fin, file(output_file, "wb") as fout:
        while True:
            chunk = fin.read(buffer_size)
            if not chunk:
                break
            fout.write(chunk)


def write_text_atomic(path: str | Path, content: str) -> None:
    """Atomically write UTF-8 text to a local filesystem path."""
    write_atomic_text(path, lambda file: file.write(content))


def write_atomic_text(path: str | Path, write: Callable[[TextIO], object]) -> None:
    """Atomically write UTF-8 text with a caller-provided writer.

    See :mod:`inspect_ai._util.atomic_write` for the binary counterpart
    (streaming context manager, one-shot bytes, mode preservation) used by
    the log recorders.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
        text=True,
    )
    tmp_path = Path(tmp_name)
    try:
        with open(fd, "w", encoding="utf-8") as file:
            write(file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


@contextmanager
def acquire_exclusive_lock(path: str, info: dict[str, Any]) -> Iterator[None]:
    """Hold a lock file at a local `path` for the duration of the block.

    The file is created with ``O_CREAT | O_EXCL``, so at most one holder
    exists, and `info` is written into it as JSON to identify the holder. The
    file is removed when the block exits, including on an exception or
    cancellation. A lock left by a process that crashed is never overridden:
    the holder named in it must be checked and the file removed by hand.

    Args:
        path: Local path or ``file://`` URI of the lock file.
        info: JSON-serializable description of the holder (for example its
            pid, host and start time). Informational only; never read back
            to decide anything.

    Raises:
        WriteConflictError: The lock file already exists. The message names
            the file and its contents.
    """
    lock = local_path(path)
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
    except FileExistsError:
        raise WriteConflictError(
            f"Lock file {lock} is held by another process: "
            f"{_lock_holder(lock)}. If that process is no longer running, "
            "delete the lock file and try again."
        ) from None
    try:
        os.write(fd, json.dumps(info).encode("utf-8"))
        yield
    finally:
        _release_exclusive_lock(lock, fd)


def _lock_holder(lock: str) -> str:
    try:
        with open(lock, encoding="utf-8", errors="replace") as f:
            return f.read(1000) or "(empty)"
    except OSError as ex:
        return f"(unreadable: {ex})"


def _release_exclusive_lock(lock: str, fd: int) -> None:
    """Close `fd` and remove `lock` only if it is still the file `fd` created.

    The descriptor stays open until this check: once a file is closed and
    unlinked, Linux can give its inode number to the next file created, so a
    replacement would look like the original.
    """
    created = os.fstat(fd)
    try:
        current = os.stat(lock)
    except FileNotFoundError:
        logger.warning(f"Lock file {lock} was removed while it was held.")
        return
    finally:
        os.close(fd)
    if (current.st_dev, current.st_ino) != (created.st_dev, created.st_ino):
        logger.warning(
            f"Lock file {lock} was replaced while it was held; leaving it in place."
        )
        return
    os.remove(lock)


def basename(file: str) -> str:
    """Get the base name of the file.

    Works for all variations of fsspec providers, posix/windows/etc.

    Args:
       file (str): File name

    Returns:
       Base name for file
    """
    # windows paths aren't natively handled on posix so flip backslashes
    if os.sep == "/":
        file = file.replace("\\", "/")
    normalized_path = make_path_posix(file)
    _, path_without_protocol = split_protocol(normalized_path)
    name: str = path_without_protocol.rstrip("/").split("/")[-1]
    return name


def url_protocol(url: str) -> str | None:
    """The protocol fsspec reads in `url`, or None for a local path.

    fsspec reads ``data:`` as a protocol without slashes, and a one-letter
    scheme (``C://``) as a Windows drive. A chained URL is not split.
    """
    protocol: str | None = split_protocol(url)[0]
    return protocol


def dirname(file: str) -> str:
    base = basename(file)
    return file[: -(len(base) + 1)]


def exists(file: str) -> bool:
    fs = filesystem(file)
    return fs.exists(file)


class FileInfo(BaseModel):
    name: str
    """Name of file."""

    type: str
    """Type of file (file or directory)"""

    size: int
    """File size in bytes."""

    mtime: float | None
    """File modification time (None if the file is a directory on S3)."""

    etag: str | None = Field(default=None)
    """Etag (provided by some remote filesystems)"""


class FileSystem:
    def __init__(self, fs: Any) -> None:
        self.fs = fs

    @property
    def sep(self) -> str:
        return cast(str, self.fs.sep)

    def exists(self, path: str) -> bool:
        return self.fs.exists(path) is True

    def touch(self, path: str) -> None:
        self.fs.touch(path)

    def rm(
        self, path: str, recursive: bool = False, maxdepth: int | None = None
    ) -> None:
        self.fs.rm(path, recursive=recursive, maxdepth=maxdepth)

    def mv(self, lpath: str, rpath: str) -> None:
        self.fs.mv(lpath, rpath)

    def mkdir(self, path: str, exist_ok: bool = False) -> None:
        if self.is_s3():
            # try to avoid calling create_bucket on s3 filesystems (as that requires distinct
            # privileges from being able to write to an existing bucket). we do this by
            # first calling mkdir w/ create_parents=False and then only if that fails
            # with FileNotFound do we attempt to create the bucket by calling mkdirs
            try:
                self.fs.makedir(path, create_parents=False)
            except FileExistsError:
                if exist_ok:
                    pass
                else:
                    raise
            except FileNotFoundError:
                self.fs.makedirs(path, exist_ok=exist_ok)
        else:
            self.fs.makedirs(path, exist_ok=exist_ok)

    def info(self, path: str, **kwargs: dict[str, Any]) -> FileInfo:
        return self._file_info(self.fs.info(path, **kwargs))

    def path_as_uri(self, path: str) -> str:
        return str(self.fs.unstrip_protocol(path))

    def dir_location(self, path: str) -> str:
        """Return the location to address files in a directory, from the path alone.

        Makes no filesystem request, so it works with credentials scoped to a
        prefix. Trailing separators are removed (a root is kept). A local path
        becomes an absolute `file://` URI. A remote URL otherwise keeps the form
        given, since it can carry connection settings (e.g. the account in
        `abfss://container@account.dfs.core.windows.net/logs`).
        """
        if self.is_local():
            return self.path_as_uri(
                _strip_trailing_sep(self.fs._strip_protocol(path), self.sep)
            )
        head, delim, rest = path.rpartition("://")
        trimmed = rest.rstrip(self.sep)
        return f"{head}{delim}{trimmed}" if trimmed else path

    def dir_as_uri(self, path: str) -> str:
        """Return a directory's URI in the form of the names `ls()` returns.

        Makes no filesystem request. Use it to make listed names relative to
        the directory; use `dir_location()` to address files in it.
        """
        return self.path_as_uri(self.fs._strip_protocol(self.dir_location(path)))

    def ls(
        self, path: str, recursive: bool = False, **kwargs: dict[str, Any]
    ) -> list[FileInfo]:
        # prevent caching of listings
        self.fs.invalidate_cache(path)

        # enumerate the files
        if recursive:
            files: list[dict[str, Any]] = []
            for _, _, filenames in self.fs.walk(path=path, detail=True, **kwargs):
                files.extend(filenames.values())
        else:
            files = cast(
                list[dict[str, Any]],
                self.fs.ls(path, detail=True, **kwargs),
            )

        # return FileInfo
        return [self._file_info(file) for file in files]

    def is_local(self) -> bool:
        return isinstance(self.fs, fsspec.implementations.local.LocalFileSystem)

    def is_writeable(self, path: str) -> bool:
        # first, attempt to create a zero-byte blob/file. If this fails outright we are not
        # writeable. Azure gets a constant touch file name b/c some azure credentials can create
        # but not delete (e.g. SAS without 'd' delete permission or managed identity with only
        # Data Writer). The marker file can just be gc'd later.
        _WRITE_TEST_FILENAME = ".inspect_write_test"
        touch_filename = _WRITE_TEST_FILENAME if is_azure_path(path) else uuid()
        path = path.rstrip("/\\")
        touch_file = f"{path}{self.fs.sep}{touch_filename}"
        try:
            self.touch(touch_file)
        except PermissionError:
            return False
        except Exception:
            # azure may throw other error types, treat those as non-writeable
            return False

        # attempt to remove the test file.
        try:
            self.rm(touch_file)
        except Exception as ex:
            # tolerate azure write permission w/o delete permission
            if is_azure_delete_permission_error(ex):
                return True

            # if delete failed for some other reason, report non-writeable
            return False

        # writeable!
        return True

    def is_async(self) -> bool:
        return isinstance(self.fs, fsspec.asyn.AsyncFileSystem)

    def is_s3(self) -> bool:
        # match on the fsspec protocol instead of isinstance(S3FileSystem)
        # so we don't pull in s3fs/aiobotocore at import time
        protocol = self.fs.protocol
        protocols = protocol if isinstance(protocol, tuple) else (protocol,)
        return "s3" in protocols

    def put_file(self, lpath: str, rpath: str) -> None:
        self.fs.put_file(lpath, rpath)

    def get_file(self, rpath: str, lpath: str) -> None:
        self.fs.get_file(rpath, lpath)

    def read_bytes(
        self, path: str, start: int | None = None, end: int | None = None
    ) -> bytes:
        return cast(bytes, self.fs.read_bytes(path, start, end))

    def _file_info(self, info: dict[str, Any]) -> FileInfo:
        # name needs the protocol prepended
        file = info.copy()
        file["name"] = self.fs.unstrip_protocol(file["name"])

        file["mtime"] = self._determine_mtime(file)

        # S3 filesystems provided an ETag
        if "ETag" in file.keys():
            etag: str | None = file["ETag"].strip('"')
        else:
            etag = None

        return FileInfo(
            name=file["name"],
            type=file["type"],
            size=file.get("size") or 0,
            mtime=file["mtime"],
            etag=etag,
        )

    def _determine_mtime(self, file: dict[str, Any]) -> float | None:
        # Prefer provider supplied mtime if present.
        if "mtime" in file:
            normalized = self._normalize_timestamp(file["mtime"])
            if normalized is not None:
                return normalized

        # S3 style dictionaries expose LastModified.
        if "LastModified" in file:
            normalized = self._normalize_timestamp(file["LastModified"])
            if normalized is not None:
                return normalized

        if file.get("type") != "file":
            return None

        # When listings omit an mtime, fall back to filesystem APIs.
        if hasattr(self.fs, "created"):
            try:
                created = self.fs.created(file["name"])
                normalized = self._normalize_timestamp(created)
                if normalized is not None:
                    return normalized
            except Exception:
                pass

        if hasattr(self.fs, "modified"):
            try:
                modified = self.fs.modified(file["name"])
                normalized = self._normalize_timestamp(modified)
                if normalized is not None:
                    return normalized
            except Exception:
                pass

        return None

    def _normalize_timestamp(self, mtime: Any) -> float | None:
        if isinstance(mtime, datetime.datetime):
            return mtime.timestamp() * 1000
        if isinstance(mtime, (int, float)):
            return float(mtime) * 1000
        return None


def filesystem(path: str, fs_options: dict[str, Any] = {}) -> FileSystem:
    """Return the filesystem used to host the specified path.

    Args:
      path (str): Local path or remote URL e.g. s3://).  The
        `fsspec` package is used to resolve filesystem URLs.
      fs_options (dict[str, Any]): Optional. Additional arguments to pass through
        to the filesystem provider (e.g. `S3FileSystem`). Use `{"anon": True }`
        if you are accessing a public S3 bucket with no credentials.

    Returns:
       An tuple with an `fsspec` compatible filesystem and the
       file-systems-specific URL for file.
    """
    # determine options
    options = default_fs_options(path)
    options.update(fs_options)

    # create filesystem
    fs, path = fsspec.core.url_to_fs(path, **options)
    return FileSystem(fs)


def absolute_file_path(file: str) -> str:
    # check for a relative dir, if we find one then resolve to absolute
    fs_scheme = urlparse(file).scheme
    if not fs_scheme and not os.path.isabs(file):
        file = Path(file).resolve().as_posix()
    return strip_trailing_sep(file)


def to_uri(path_or_uri: str) -> str:
    # Check if it's already a URI
    parsed = urlparse(path_or_uri)

    if parsed.scheme:
        # Already has a scheme, return as is
        return path_or_uri

    # It's a file path, convert to URI.
    # Note: Path.as_uri() encodes @ as %40, but @ is valid in URI path
    # components (RFC 3986) and the encoded form breaks round-tripping
    # through filesystem()/local_path().
    path_obj = Path(path_or_uri).absolute()
    return "file://" + quote_from_bytes(bytes(path_obj), safe="/:@")


_WINDOWS_DRIVE_AUTHORITY = re.compile(r"[A-Za-z]:")


def local_path(filename: str) -> str:
    """Convert a file:// URL to a local path, or return as-is.

    Percent-encoded characters are decoded (the inverse of `to_uri`, which
    encodes them), so paths with spaces or literal percent sequences round
    trip. A Windows drive in the authority (`file://D:/logs/...`, the form
    the local filesystem reports on Windows) is kept so the path does not
    resolve against the current drive (#5322). Known limitation (unchanged):
    a UNC-style `file://server/share` URL drops its host component — only
    the path part is returned.
    """
    if filename.startswith("file://"):
        parsed = urlparse(filename)
        # urlparse puts a Windows drive ("D:") in netloc and leaves only
        # "/logs/..." in path; converting the path alone gives "\logs\...",
        # which resolves against the current drive (#5322).
        if _WINDOWS_DRIVE_AUTHORITY.fullmatch(parsed.netloc):
            return url2pathname(parsed.netloc + parsed.path)
        return url2pathname(parsed.path)
    return filename


def default_fs_options(file: str) -> dict[str, Any]:
    scheme = urlparse(file).scheme
    if _refuse_http_redirects.get() and _is_chained_http_url(file):
        raise ValueError(
            f"Chained URLs over HTTP(S) are not supported when HTTP redirects are refused: {file}"
        )
    if (
        scheme == "s3"
        and configured_async_backend() == "trio"
        and current_async_backend() == "trio"
    ):
        raise PrerequisiteError(
            "ERROR: The s3 interface is not supported when running under the trio async backend."
        )
    if scheme == "hf":
        _ensure_hf_filesystem_dependencies()

    options = deepcopy(DEFAULT_FS_OPTIONS.get(scheme, {}))
    # Inject Azure Blob/DataLake credentials only when the path actually uses an
    # Azure scheme—this lets the optional `adlfs` dependency be imported/configured
    # on demand rather than for every filesystem.
    if scheme in AZURE_SCHEMES:
        apply_azure_fs_options(options)
    if scheme in ("http", "https") and _refuse_http_redirects.get():
        options["get_client"] = _redirect_refusing_client
    # disable caching for all filesystems
    options.update(
        dict(
            skip_instance_cache=False,
            use_listings_cache=False,
        )
    )
    return options


class HTTPRedirectError(Exception):
    """An HTTP(S) read got a redirect while redirects were refused."""


_refuse_http_redirects: ContextVar[bool] = ContextVar(
    "_refuse_http_redirects", default=False
)


@contextmanager
def refuse_http_redirects() -> Iterator[None]:
    """Fail HTTP(S) reads that get a redirect, rather than following it.

    Applies to filesystems created in this context. A redirect raises
    `HTTPRedirectError` before any request goes to its target, so the bytes
    read always come from the URL that was asked for. Chained URLs with an
    HTTP(S) link (`simplecache::https://...`) raise `ValueError`, since their
    inner HTTP filesystem would not get this setting.
    """
    token = _refuse_http_redirects.set(True)
    try:
        yield
    finally:
        _refuse_http_redirects.reset(token)


class _LocalFilesScope(NamedTuple):
    dir: str
    only: str | None


_local_files_scope: ContextVar[_LocalFilesScope | None] = ContextVar(
    "_local_files_scope", default=None
)


@contextmanager
def confine_local_files(dir: str, only: str | None = None) -> Iterator[None]:
    """Refuse to use local files outside `dir` in this context.

    Applies to `open_local_file()`, `remove_local_file()`, `open_file()` and
    `file()` in read modes, `AsyncFilesystem` reads, and in-place edits of a
    log's header. Other writes and directory listings are not covered. The
    file is resolved and then opened one path component at a time without
    following links, so a link put in the path after an earlier check cannot
    redirect it. Links that stay inside `dir` keep working. Anything else
    raises `UnsafePathError`. `dir` itself is trusted and may be a link.

    With `only`, the one log file of that name in `dir` can be used, along
    with its shared sample buffer, and nothing else in `dir`.
    """
    token = _local_files_scope.set(_LocalFilesScope(dir, only))
    try:
        yield
    finally:
        _local_files_scope.reset(token)


def local_files_confined() -> bool:
    """Whether `confine_local_files()` is active in this context."""
    return _local_files_scope.get() is not None


def local_file_name(file: str) -> str:
    """The local path that `file` names, for a file that is about to be used.

    Within `confine_local_files()` this is the name access checks see, with
    no further percent-decoding. Otherwise it is `local_path()`.
    """
    if local_files_confined():
        return str(filesystem(file).fs._strip_protocol(file))
    return local_path(file)


def open_local_file(path: str, *, update: bool = False) -> BinaryIO:
    """Open a local file for reading, within `confine_local_files()` if active.

    With `update`, an existing file is opened for reading and writing.
    """
    scope = _local_files_scope.get()
    if scope is None:
        return open(path, "r+b" if update else "rb")
    root = os.path.realpath(scope.dir)
    rel = _confined_rel(root, os.path.realpath(path), path, scope.only)
    with Directory(root) as directory:
        return directory.open_file(rel, update=update)


def replace_confined_file(path: str, data: bytes, fsync: bool) -> None:
    """Atomically replace an existing local file inside `confine_local_files()`."""
    scope = _local_files_scope.get()
    if scope is None:
        raise RuntimeError("confine_local_files() is not active")
    root = os.path.realpath(scope.dir)
    rel = _confined_rel(root, os.path.realpath(path), path, scope.only)
    with Directory(root) as directory:
        directory.replace_file(rel, data, fsync=fsync)


def remove_local_file(path: str) -> None:
    """Remove a local file, within `confine_local_files()` if active.

    A link is removed itself, not its target.
    """
    scope = _local_files_scope.get()
    if scope is None:
        os.remove(path)
        return
    root = os.path.realpath(scope.dir)
    # resolve the directory only: the entry removed can itself be a link
    parent, name = os.path.split(os.path.abspath(path))
    resolved = os.path.join(os.path.realpath(parent), name)
    with Directory(root) as directory:
        directory.remove_file(_confined_rel(root, resolved, path, scope.only))


def _confined_rel(root: str, resolved: str, path: str, only: str | None) -> str:
    try:
        rel = os.path.relpath(resolved, root)
    except ValueError:  # different drives on Windows
        rel = os.pardir
    if rel == os.curdir or rel.split(os.sep)[0] == os.pardir:
        raise UnsafePathError(f"Refusing to use {path}: it is outside {root}.")
    if only is not None:
        buffer = os.path.join(".buffer", os.path.splitext(only)[0], "")
        if os.path.normcase(rel) != os.path.normcase(only) and not os.path.normcase(
            rel
        ).startswith(os.path.normcase(buffer)):
            raise UnsafePathError(f"Refusing to use {path}: only {only} is served.")
    return rel.replace(os.sep, "/")


class _ConfinedLocalFileSystem(fsspec.implementations.local.LocalFileSystem):  # type: ignore[misc]
    """Local filesystem whose reads go through `open_local_file()`."""

    def _open(
        self,
        path: str,
        mode: str = "rb",
        block_size: int | None = None,
        **kwargs: Any,
    ) -> Any:
        if mode == "rb":
            return open_local_file(path)
        return super()._open(path, mode=mode, block_size=block_size, **kwargs)


def _is_chained_http_url(file: str) -> bool:
    """Whether `file` is an fsspec chained URL with an inner HTTP(S) link.

    fsspec splits a URL on `::` and gives the filesystem options only to the
    first link, so an HTTP(S) link after it (`simplecache::https://...`)
    would not get them. A direct HTTP(S) URL with `::` in its host (an IPv6
    address) or path keeps HTTP(S) as its first link and gets the options.
    """
    return any(
        (split_protocol(link)[0] or link) in ("http", "https")
        for link in file.split("::")[1:]
    )


def chained_url_target(file: str) -> str:
    """The URL of the filesystem a chained fsspec URL writes to, or `file`.

    fsspec chains filesystems with `::`, as in `simplecache::s3://bucket/x`
    or `simplecache://::s3://bucket/x`, and the outer layers write through to
    the innermost one. fsspec resolves the chain here, so the path is the one
    a write uses (which comes from the first link when it has one). Options
    in the inner URL that are not part of its path, such as an Azure
    account, are not kept. A URL that fsspec does not resolve to a wrapping
    filesystem is returned as is.
    """
    if "::" not in file:
        return file
    fs, path = fsspec.core.url_to_fs(file)
    if _wrapped_filesystem(fs) is None:
        return file
    while (inner := _wrapped_filesystem(fs)) is not None:
        protocols = [fs.protocol] if isinstance(fs.protocol, str) else fs.protocol
        if "dir" in protocols:
            # a `DirFileSystem` path is relative to its own
            path = fs._join(path)
        fs = inner
    return str(fs.unstrip_protocol(path))


def _wrapped_filesystem(fs: Any) -> Any:
    """The filesystem `fs` writes through to, if it wraps one.

    Caching and `dir` filesystems keep it in `fs`, `AsyncFileSystemWrapper`
    in `sync_fs`.
    """
    for name in ("fs", "sync_fs"):
        inner = getattr(fs, name, None)
        if isinstance(inner, fsspec.AbstractFileSystem):
            return inner
    return None


def http_redirects_refused() -> bool:
    """Whether `refuse_http_redirects()` is active in this context."""
    return _refuse_http_redirects.get()


async def _redirect_refusing_client(**kwargs: Any) -> "aiohttp.ClientSession":
    """Create the aiohttp session for `HTTPFileSystem` (its `get_client` option).

    aiohttp has no session-wide redirect setting, and fsspec chooses
    `allow_redirects` per request, so a trace hook stops every redirect.
    """
    import aiohttp

    async def on_redirect(
        _session: aiohttp.ClientSession,
        _ctx: Any,
        params: aiohttp.TraceRequestRedirectParams,
    ) -> None:
        location = params.response.headers.get("Location")
        params.response.close()
        target = redact_url(location) if location else "an unknown URL"
        raise HTTPRedirectError(
            f"HTTP redirect from {redact_url(str(params.url))} "
            f"to {target} was not followed."
        )

    trace_config = aiohttp.TraceConfig()
    trace_config.on_request_redirect.append(on_redirect)
    trace_configs = [*kwargs.pop("trace_configs", []), trace_config]
    return aiohttp.ClientSession(trace_configs=trace_configs, **kwargs)


def _ensure_hf_filesystem_dependencies() -> None:
    """Import and register Hugging Face Hub support for hf:// fsspec paths."""
    feature = "Hugging Face Storage Buckets"
    package = "huggingface_hub"
    try:
        huggingface_hub = importlib.import_module(package)
        hf_filesystem = getattr(huggingface_hub, "HfFileSystem")
    except (ImportError, AttributeError):
        raise pip_dependency_error(
            feature, [f"{package}>={HF_FILESYSTEM_REQUIRED_VERSION}"]
        ) from None

    installed_version = getattr(huggingface_hub, "__version__", None)
    if installed_version is None:
        try:
            installed_version = package_version(package)
        except PackageNotFoundError:
            installed_version = "0"

    if not _hf_filesystem_version_supported(installed_version):
        raise PrerequisiteError(
            f"ERROR: {feature} requires at least version "
            f"{HF_FILESYSTEM_REQUIRED_VERSION} of package {package} "
            f"(you have version {installed_version} installed).\n\n"
            f'Upgrade with: pip install --upgrade "{package}>={HF_FILESYSTEM_REQUIRED_VERSION}"'
        )

    fsspec.register_implementation("hf", hf_filesystem, clobber=True)


def _hf_filesystem_version_supported(installed_version: str) -> bool:
    required = _hf_release_version(HF_FILESYSTEM_REQUIRED_VERSION)
    installed = _hf_release_version(installed_version)
    if required is None or installed is None:
        return False
    if installed != required:
        return installed > required

    suffix = _hf_version_suffix(installed_version).lower()
    return suffix == "" or suffix.startswith(("post", ".post", "+"))


def _hf_release_version(version: str) -> tuple[int, int, int] | None:
    match = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?", version)
    if match is None:
        return None
    return (
        int(match.group(1)),
        int(match.group(2) or 0),
        int(match.group(3) or 0),
    )


def _hf_version_suffix(version: str) -> str:
    match = re.match(r"^\d+(?:\.\d+){0,2}(.*)$", version)
    return match.group(1) if match is not None else ""


def size_in_mb(file: str) -> float:
    # Open the file using fsspec and retrieve the file's information
    fs, path = fsspec.core.url_to_fs(file, **default_fs_options(file))

    # Use the filesystem's info method to get the size
    file_info = fs.info(path)

    # Extract the size from the file information
    file_size_in_bytes = cast(float, file_info["size"])

    # Get the size in megabytes
    file_size_in_mb = file_size_in_bytes / (1024 * 1024)
    return file_size_in_mb


def safe_filename(s: str, max_length: int = 255) -> str:
    """
    Convert a string into a safe filename by removing or replacing unsafe characters.

    Args:
        s (str): The input string to convert
        max_length (int): Maximum length of the resulting filename (default 255)

    Returns:
        str: A safe filename string

    Examples:
        >>> safe_filename("Hello/World?.txt")
        'Hello_World.txt'
    """
    # normalize unicode characters
    s = unicodedata.normalize("NFKD", s)
    s = s.encode("ASCII", "ignore").decode("ASCII")

    # remove or replace unsafe characters
    # Keep only alphanumeric characters, dots, dashes, and underscores
    safe_chars = string.ascii_letters + string.digits + ".-_"
    s = "".join(c if c in safe_chars else "_" for c in s)

    # remove consecutive underscores
    s = re.sub(r"_+", "_", s)

    # remove leading/trailing periods and underscores
    s = s.strip("._")

    # handle empty string case
    if not s:
        s = "untitled"

    # handle starting with a period (hidden files)
    if s.startswith("."):
        s = "_" + s

    # enforce length limit
    if len(s) > max_length:
        # If we need to truncate, preserve the file extension if present
        name, ext = os.path.splitext(s)
        ext_len = len(ext)
        if ext_len > 0:
            max_name_length = max_length - ext_len
            s = name[:max_name_length] + ext
        else:
            s = s[:max_length]

    return s


# clean underscores, slashes, colons, and + from the file name component so we can
# reliably parse components out later without worrying about underscores
def clean_filename_component(component: str) -> str:
    return (
        component.replace("_", "-")
        .replace("/", "-")
        .replace(":", "-")
        .replace("+", "-")
    )


def strip_trailing_sep(path: str) -> str:
    """Remove trailing separators from a path, preserving the root.

    Matches pathlib behavior: exactly ``//`` is preserved per POSIX,
    any other all-separator path collapses to a single separator.
    """
    return _strip_trailing_sep(path, filesystem(path).sep)


def _strip_trailing_sep(path: str, sep: str) -> str:
    stripped = path.rstrip(sep)
    if stripped:
        return stripped
    # All separators — preserve exactly "//" per POSIX, otherwise collapse
    if path == sep * 2:
        return path
    return sep


logger = logging.getLogger(__name__)


async def cleanup_s3_sessions() -> None:
    """Close cached S3FileSystem sessions to prevent 'Unclosed connector' errors.

    s3fs caches S3FileSystem instances via fsspec's instance cache. Each holds an
    aiobotocore client with an open aiohttp.ClientSession. At process exit, s3fs's
    weakref finalizer fails to close these properly due to a bug in its close_session
    method (it accesses _connector instead of _sessions on AIOHTTPSession), causing
    aiohttp.ClientSession.__del__ to emit 'Unclosed client session' / 'Unclosed
    connector' warnings. See https://github.com/fsspec/s3fs/issues/943

    This function explicitly closes the sessions via the proper async cleanup path,
    disarms s3fs's finalizer for each creator it closed, and clears the instance
    cache. Disarming matters: the finalizer would otherwise exit the same creator a
    second time when the instance is garbage collected, as a bare task on whatever
    event loop happens to be running, and that second exit fails with
    ``AssertionError: Session was never entered`` in an unrelated context. The
    finalizer is detached only once the close has succeeded, so a failed or
    cancelled close still leaves s3fs's own fallback in place.
    """
    import sys

    if "s3fs" not in sys.modules:
        # s3fs was never imported so there can be no cached instances
        return

    from s3fs import S3FileSystem  # type: ignore

    instances = list(S3FileSystem._cache.values())
    if not instances:
        return

    try:
        for instance in instances:
            s3creator = getattr(instance, "_s3creator", None)
            if s3creator is not None:
                try:
                    await s3creator.__aexit__(None, None, None)
                except Exception:
                    pass
                else:
                    _detach_s3fs_finalizer(instance, s3creator)
    finally:
        try:
            S3FileSystem.clear_instance_cache()
        except Exception:
            logger.warning("Failed to clear S3FileSystem instance cache", exc_info=True)
        else:
            trace_message(
                logger,
                "s3",
                "Cleaned up %d cached S3FileSystem instance(s)",
                len(instances),
            )


def _detach_s3fs_finalizer(instance: Any, s3creator: Any) -> None:
    """Disarm the ``close_session`` finalizer s3fs registered for ``s3creator``.

    s3fs registers ``weakref.finalize(self, self.close_session, self.loop,
    self._s3creator)`` each time it creates a client, so an instance whose session
    was refreshed carries one finalizer per creator. Only the finalizer holding the
    creator we have just exited is detached; the others still own their clients.
    """
    close_session = getattr(type(instance), "close_session", None)
    for ref in weakref.getweakrefs(instance):
        finalizer = getattr(ref, "__callback__", None)
        if not isinstance(finalizer, weakref.finalize):
            continue
        info = finalizer.peek()
        if info is None:
            continue
        _obj, func, args, _kwargs = info
        if func is close_session and len(args) == 2 and args[1] is s3creator:
            finalizer.detach()


DEFAULT_FS_OPTIONS: dict[str, dict[str, Any]] = dict(
    # disable all S3 native caching
    s3=dict(
        default_fill_cache=False,
        default_cache_type="none",
        cache_regions=False,
        config_kwargs={"signature_version": "s3v4"},
    ),
    # Azure schemes (credentials resolved dynamically in default_fs_options)
    az=dict(),
    abfs=dict(),
    abfss=dict(),
)
