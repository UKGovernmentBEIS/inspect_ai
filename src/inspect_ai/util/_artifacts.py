import builtins
import errno
import hashlib
import struct
import zlib
from typing import TYPE_CHECKING

import anyio
import zstandard
from botocore.exceptions import ClientError

from inspect_ai._util.async_zip import AsyncZipReader
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.compression import DecompressedSizeError
from inspect_ai._util.redact import redact_url

if TYPE_CHECKING:
    from inspect_ai.log._log import EvalSample, SampleArtifact


def sample_artifacts(sample: "EvalSample") -> "SampleArtifacts":
    """Artifacts of a sample read from a log.

    Args:
        sample: Sample read from an `.eval` log.

    Returns:
        SampleArtifacts: Lists and reads the sample's artifacts.
    """
    return SampleArtifacts(sample)


class SampleArtifacts:
    """The artifacts stored with a sample.

    Use `sample_artifacts()` to get one.
    """

    def __init__(self, sample: "EvalSample") -> None:
        self._sample = sample

    def list(self) -> "builtins.list[SampleArtifact]":
        """List the sample's artifacts.

        This does not open the log.
        """
        return [*(self._sample.artifacts or [])]

    async def read(self, name: str) -> bytes:
        """Read an artifact's content.

        Reads the content from the log the sample was read from, and checks
        its size and SHA-256. The whole artifact is held in memory.

        Args:
            name: Name of the artifact.

        Returns:
            bytes: The artifact's content.

        Raises:
            KeyError: The sample has no artifact with this name.
            ValueError: The sample was not read from an `.eval` file or URL,
                or the log does not hold the content the sample lists.
        """
        # imported here because inspect_ai.log imports inspect_ai.util
        from inspect_ai.log._recorders.eval import artifact_member_name

        sample = self._sample
        artifact_of = f"artifact '{name}' of sample {sample.id} (epoch {sample.epoch})"
        source = sample._artifact_source
        if source is None:
            raise ValueError(
                f"Cannot read {artifact_of}: the sample was not read from an "
                ".eval file or URL."
            )
        artifact = next((a for a in self.list() if a.name == name), None)
        if artifact is None:
            raise KeyError(name)

        error = f"Cannot read {artifact_of} from {redact_url(source.location)}"
        member = artifact_member_name(source.sample_id, source.epoch, artifact.sha256)
        data: bytes | None = None
        # The errors below are not chained or quoted: they can hold the log's
        # URL, which can carry credentials.
        try:
            async with AsyncFilesystem() as fs:
                reader = AsyncZipReader(fs, source.location)
                entry = (await reader.entries()).entry(member) if member else None
                if entry is not None:
                    data = await reader.read_member_fully(entry, max_size=artifact.size)
        except (FileNotFoundError, NotADirectoryError):
            raise ValueError(f"{error}: the log no longer exists.") from None
        except DecompressedSizeError:
            raise ValueError(
                f"{error}: the content is larger than its listed size."
            ) from None
        except Exception as ex:
            if not _is_damage(ex):
                raise
            raise ValueError(
                f"{error}: the log or the content is damaged ({type(ex).__name__})."
            ) from None
        if data is None:
            raise ValueError(f"{error}: the log does not hold its content.")

        # in a thread, as hashing a large artifact would block the event loop
        digest = await anyio.to_thread.run_sync(hashlib.sha256, data)
        if len(data) != artifact.size or digest.hexdigest() != artifact.sha256:
            raise ValueError(
                f"{error}: the content does not match the listed size and SHA-256."
            )
        return data


def _is_damage(ex: Exception) -> bool:
    """Whether an error means the log's bytes are wrong, not that access failed."""
    if isinstance(ex, ClientError):
        # an offset past the end of an S3 object
        return ex.response.get("Error", {}).get("Code") == "InvalidRange"
    if isinstance(ex, OSError):
        # a directory in place of the log, or an offset no file can have
        return ex.errno in (errno.EISDIR, errno.EINVAL)
    return isinstance(
        ex,
        (
            ValueError,
            OverflowError,
            NotImplementedError,
            struct.error,
            zlib.error,
            zstandard.ZstdError,
        ),
    )
