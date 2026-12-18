"""Bounded, chunked sandbox → host file copy, and its host → sandbox counterpart.

The shared copy-out primitive for sandbox snapshot strategies (design
§8): a file produced inside the sandbox's root-only area is copied to
the host in fixed-size chunks (``dd`` per chunk + ``read_file``).
Chunking limits buffering when the sandbox follows the protocol;
``read_file`` may stage data before enforcing its read limit. The host
enforces a hard cap on the bytes it will accept — the sandbox-reported
size is advisory, the cap is checked against bytes actually read and
the copy aborts mid-transfer once it is exceeded.

Lives at the ``_checkpoint`` level rather than under ``_snapshot/``
because ``_snapshot/__init__`` imports the strategies, which import
``_sandbox_restic``, which needs this module — placing it under
``_snapshot/`` would make that a cycle.
"""

from __future__ import annotations

import hashlib
from contextlib import suppress
from pathlib import Path
from typing import NamedTuple

from inspect_ai._util.nofollow import Directory
from inspect_ai.util._sandbox._framework_operation import framework_sandbox_operation
from inspect_ai.util._sandbox._privileged import privileged_shell
from inspect_ai.util._sandbox.environment import SandboxEnvironment
from inspect_ai.util._sandbox.limits import override_max_read_file_size

DEFAULT_COPY_CHUNK_SIZE = 8 * 1024 * 1024

DD_FULLBLOCK_PROBE = (
    "dd if=/dev/null of=/dev/null bs=1 count=0 iflag=fullblock >/dev/null 2>&1"
)
"""Shell probe for ``dd iflag=fullblock`` (GNU/busybox; absent on BSD dd)."""


class CopyOutResult(NamedTuple):
    """The byte count and SHA-256 digest computed by the host during copying."""

    sha256: str
    """Digest of the bytes actually read from the sandbox."""

    size: int
    """Bytes actually read (equals the reported size on success)."""


def copy_out_partial_path(dest: Path) -> Path:
    """The in-flight file ``copy_out`` writes before renaming to ``dest``.

    ``<dir>/.<name>.partial`` — hidden, beside ``dest``. A ``dest`` whose
    name is already hidden gets no second leading dot, so residue from a
    hard kill (SIGKILL, OOM) stays hidden beside ``dest`` where a
    caller's sweep looks for it.
    """
    name = dest.name if dest.name.startswith(".") else f".{dest.name}"
    return dest.with_name(f"{name}.partial")


async def probe_dd_fullblock(env: SandboxEnvironment) -> bool:
    """Whether the sandbox's ``dd`` supports ``iflag=fullblock``.

    Without it a short read (fuse/9p-backed filesystems) desyncs the
    block-indexed ``skip`` from the bytes actually copied, dropping data
    — which the caller's digest or content checks then reject loudly,
    so the flag is an optimization for robustness, not a correctness
    requirement.
    """
    result = await privileged_shell(env, DD_FULLBLOCK_PROBE, user="root")
    return result.success


async def copy_out(
    env: SandboxEnvironment,
    *,
    src: str,
    chunk_path: str,
    size: int,
    dest: Path,
    max_bytes: int,
    label: str,
    chunk_size: int = DEFAULT_COPY_CHUNK_SIZE,
    dd_fullblock: bool = False,
    expected_sha256: str | None = None,
) -> CopyOutResult:
    """Copy the in-sandbox file ``src`` to the host path ``dest`` in chunks.

    ``size`` is the sandbox-reported byte count; it drives the chunk
    loop but is untrusted: the copy fails before the first read when
    ``size`` exceeds ``max_bytes``, and aborts mid-transfer if the bytes
    actually read would exceed either ``max_bytes`` or ``size``. Each
    chunk is produced by ``dd`` into ``chunk_path`` (inside the
    sandbox's root-only area) and read back with ``read_file``.

    Request root explicitly when the provider declares a ``user`` parameter.
    Only providers with the old file interface retain their existing transfer
    behavior. A failure from an updated provider always propagates; it never
    triggers a retry without the requested user. Callers must keep ``chunk_path``
    inside their verified root-owned private directory.

    Written to :func:`copy_out_partial_path` and renamed into place only
    after the copy completes (and, when ``expected_sha256`` is given,
    the digest of the bytes actually read matches it), so an
    interrupted, over-cap, or digest-mismatched copy never leaves a
    completed file at ``dest``, including cancellation mid-transfer.
    Only a hard kill can leave the partial file behind; callers that
    care sweep it by that name, and ``copy_out`` removes one it finds
    before creating its own. The partial file is created exclusively and
    neither it nor the final rename follows a link: a link at either
    name is replaced, and a link at ``dest``'s directory raises
    ``UnsafePathError``. ``label`` prefixes error messages.

    Comparing the received bytes with a sandbox-reported digest detects
    a mismatch, such as accidental corruption during copying. A
    compromised sandbox can supply matching bytes and a matching digest;
    agreement does not authenticate the archive.
    """
    if size < 0:
        raise RuntimeError(f"{label}: sandbox reported a negative size ({size})")
    if size > max_bytes:
        raise RuntimeError(
            f"{label}: sandbox-reported size {size} bytes exceeds the "
            f"max_sandbox_snapshot_bytes cap of {max_bytes} bytes"
        )
    digest = hashlib.sha256()
    read_params = {"user": "root"} if env._supports_file_user("read_file") else {}
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = copy_out_partial_path(dest).name
    with Directory(dest.parent) as directory:
        with suppress(FileNotFoundError):
            directory.unlink(partial)
        out = directory.create_file(partial)
        try:
            with out:
                index = 0
                copied = 0
                while copied < size:
                    script = (
                        f"rm -f {chunk_path} && dd if={src} of={chunk_path} "
                        f"bs={chunk_size} skip={index} count=1 "
                        f"{'iflag=fullblock ' if dd_fullblock else ''}"
                        f"2>/dev/null"
                    )
                    result = await privileged_shell(env, script, user="root")
                    if not result.success:
                        raise RuntimeError(
                            f"{label}: chunk copy failed: {result.stderr}"
                        )
                    with (
                        override_max_read_file_size(chunk_size * 2),
                        framework_sandbox_operation(),
                    ):
                        data = await env.read_file(
                            chunk_path, text=False, **read_params
                        )
                    if not data:
                        raise RuntimeError(
                            f"{label}: unexpected EOF at chunk {index} "
                            f"({copied}/{size} bytes)"
                        )
                    copied += len(data)
                    if copied > max_bytes:
                        raise RuntimeError(
                            f"{label}: transfer exceeded the max_sandbox_snapshot_bytes "
                            f"cap of {max_bytes} bytes (aborted after {copied} bytes)"
                        )
                    if copied > size:
                        raise RuntimeError(
                            f"{label}: read {copied} bytes but the sandbox reported {size}"
                        )
                    out.write(data)
                    digest.update(data)
                    index += 1
            if expected_sha256 is not None and digest.hexdigest() != expected_sha256:
                raise RuntimeError(
                    f"{label}: received bytes do not match the sandbox-reported SHA-256: "
                    f"{expected_sha256} != host-read sha256 {digest.hexdigest()}"
                )
        except BaseException:
            with suppress(FileNotFoundError):
                directory.unlink(partial)
            raise
        directory.replace(partial, dest.name)
    return CopyOutResult(sha256=digest.hexdigest(), size=copied)


async def copy_in(
    env: SandboxEnvironment,
    *,
    src: Path,
    dest: str,
    label: str,
    chunk_size: int = DEFAULT_COPY_CHUNK_SIZE,
) -> None:
    """Copy the host file ``src`` to the in-sandbox path ``dest`` in chunks.

    Each chunk is appended to ``dest`` by its own root ``sh`` exec:
    ``exec`` takes fully materialized input bytes, so a single exec would
    buffer the whole file in host RAM and can exceed per-call provider
    limits. ``label`` prefixes error messages.
    """
    with open(src, "rb") as f:
        redirect = ">"
        while data := f.read(chunk_size):
            result = await privileged_shell(
                env, f"cat {redirect} {dest}", input=data, user="root"
            )
            if not result.success:
                raise RuntimeError(f"{label}: copy-in failed: {result.stderr}")
            redirect = ">>"
