import builtins
import hashlib
import re
import zlib
from typing import TYPE_CHECKING

import anyio
import zstandard

from inspect_ai._util.async_zip import AsyncZipReader
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.compression import DecompressedSizeError
from inspect_ai._util.file import basename, is_wrapped_path, url_protocol
from inspect_ai._util.zip_common import ZipCompressionMethod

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
        its size and SHA-256. The whole artifact is held in memory. If the log
        cannot be reached or read, the storage error is raised.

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

        error = f"Cannot read {artifact_of} from {_log_file_name(source.location)}"
        member = artifact_member_name(source.sample_id, source.epoch, artifact.sha256)
        data: bytes | None = None
        async with AsyncFilesystem() as fs:
            reader = AsyncZipReader(fs, source.location)
            entry = (await reader.entries()).entry(member) if member else None
            if entry is not None:
                # checked here, as a filesystem can raise NotImplementedError too
                try:
                    ZipCompressionMethod(entry.compression_method)
                except ValueError as ex:
                    raise ValueError(
                        f"{error}: unknown compression method "
                        f"{entry.compression_method}."
                    ) from ex
                try:
                    data = await reader.read_member_fully(entry, max_size=artifact.size)
                except (DecompressedSizeError, zlib.error, zstandard.ZstdError) as ex:
                    raise ValueError(f"{error}: {ex}") from ex
        if data is None:
            raise ValueError(f"{error}: the log does not hold its content.")

        # in a thread, as hashing a large artifact would block the event loop
        digest = await anyio.to_thread.run_sync(hashlib.sha256, data)
        if len(data) != artifact.size or digest.hexdigest() != artifact.sha256:
            raise ValueError(
                f"{error}: the content does not match the listed size and SHA-256."
            )
        return data


def _log_file_name(location: str) -> str:
    """The file name in a log's location, or "the source log" if it has none.

    The rest of a URL is left out, as it can carry credentials.
    """
    if url_protocol(location) is not None:
        url = re.split(r"[?#]", location, maxsplit=1)[0]
        location = url.rpartition("://")[2].partition("/")[2].strip("/")
    elif is_wrapped_path(location):
        location = location.rpartition("::")[2]
    return basename(location) if location else "the source log"
