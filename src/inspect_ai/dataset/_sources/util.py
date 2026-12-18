import os
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from inspect_ai._util.content import (
    Content,
    ContentAudio,
    ContentDocument,
    ContentImage,
    ContentVideo,
)
from inspect_ai._util.file import FileSystem, dirname, filesystem
from inspect_ai._util.url import is_data_uri, is_http_url
from inspect_ai.model._chat_message import ChatMessage, ChatMessageUser
from inspect_ai.util._sandbox.environment import SandboxEnvironmentSpec

from .._dataset import Dataset, Sample


def dataset_dir(location: str) -> str:
    """The directory that holds the dataset at `location`.

    Paths in a dataset are resolved against this directory, and media in its
    input must be inside it, so both use this one function.

    A local location that is relative (e.g. "data.jsonl" or
    "file://data/data.jsonl") gives an absolute directory, so paths resolved
    against it name the same files whatever the working directory is when
    they are read. A dataset in the root directory gives the root directory.
    """
    fs = filesystem(location)
    if not fs.is_local():
        return dirname(location)

    stripped = os.path.expanduser(_without_local_protocol(location))
    if os.path.isabs(stripped) and len(os.path.dirname(stripped)) > 1:
        return dirname(location)

    parent = os.path.dirname(_local_path(fs, location)) or "/"
    has_protocol = _without_local_protocol(location) != location
    return f"file://{parent}" if has_protocol else parent


def default_dataset_name(file: str) -> str:
    """The name of a dataset read from `file` when none is given: its filename's stem.

    The query and fragment of an `http(s)` URL are not part of its filename,
    and can carry credentials. In a local path or an object-store key, `?` and
    `#` are ordinary characters. A URL with no filename is named after its
    host.
    """
    if is_http_url(file.lower()):
        url = urlsplit(file)
        return Path(url.path).stem or url.netloc.rpartition("@")[2]
    return Path(file).stem


def resolve_sample_files(dataset: Dataset) -> None:
    """Resolve relative file paths to absolute (using the input file path)"""
    # bail if the dataset has no location
    if not dataset.location:
        return

    # filesystem and parent for resolving paths
    fs = filesystem(dataset.location)
    parent_dir = dataset_dir(dataset.location)
    if not parent_dir.endswith(("/", fs.sep)):
        parent_dir = f"{parent_dir}{fs.sep}"

    # resolve file locations
    def resolve_file(file: str) -> str:
        # an empty string is literal file contents, never a path (resolving
        # it would yield the dataset's parent directory, which exists)
        if file == "":
            return file
        # try/except (and ignore) to tolerate 'paths' that are actually
        # file contents (so will trip OS name too long constraints)
        try:
            target_file = f"{parent_dir}{file}"
            if fs.exists(target_file):
                return target_file
            else:
                return file
        except OSError:
            return file

    # for each sample
    for sample in dataset:
        # check for sandbox config file
        if sample.sandbox and isinstance(sample.sandbox.config, str):
            sample.sandbox = SandboxEnvironmentSpec(
                sample.sandbox.type, resolve_file(sample.sandbox.config)
            )

        # check for files
        if sample.files is not None:
            for path in sample.files.keys():
                sample.files[path] = resolve_file(sample.files[path])

        # check for setup script
        if sample.setup is not None:
            sample.setup = resolve_file(sample.setup)

        # check for image paths
        if not isinstance(sample.input, str):
            sample.input = messages_with_resolved_content(sample.input, resolve_file)


def messages_with_resolved_content(
    messages: list[ChatMessage], resolver: Callable[[str], str]
) -> list[ChatMessage]:
    return [message_with_resolved_content(message, resolver) for message in messages]


def message_with_resolved_content(
    message: ChatMessage, resolver: Callable[[str], str]
) -> ChatMessage:
    if isinstance(message, ChatMessageUser) and not isinstance(message.content, str):
        return message.model_copy(
            update=dict(
                content=[
                    chat_content_with_resolved_content(content, resolver)
                    for content in message.content
                ],
            )
        )
    else:
        return message


def chat_content_with_resolved_content(
    content: Content, resolver: Callable[[str], str]
) -> Content:
    if isinstance(content, ContentImage):
        return ContentImage(
            image=resolver(content.image),
            detail=content.detail,
        )
    elif isinstance(content, ContentAudio):
        return ContentAudio(audio=resolver(content.audio), format=content.format)
    elif isinstance(content, ContentVideo):
        return ContentVideo(video=resolver(content.video), format=content.format)
    elif isinstance(content, ContentDocument):
        return content.model_copy(update=dict(document=resolver(content.document)))
    else:
        return content


def check_sample_input_media(dataset: Dataset, root: str | None) -> None:
    """Check that media in data-read sample input comes from the dataset's directory.

    Images, audio, video, and documents in a sample's `input` are read from
    disk and sent to the model. When `input` is read from data by a `FieldSpec`
    (rather than built by a `record_to_sample` function), a file path must be
    inside the dataset's directory, so a dataset can't send host files such as
    `~/.ssh/id_rsa` to the model. Data URIs and http(s) URLs are unaffected.

    Call after `resolve_sample_files()` (which resolves relative paths against
    the dataset's directory).

    Args:
        dataset: Dataset to check.
        root: The dataset's directory (`None` if it has none, in which case
            no file paths are allowed).
    """
    for sample in dataset:
        if isinstance(sample.input, str):
            continue
        for message in sample.input:
            if isinstance(message.content, str):
                continue
            for content in message.content:
                reference = _media_reference(content)
                if reference is None or is_data_uri(reference):
                    continue
                if is_http_url(reference):
                    continue
                checked = _reference_within(reference, root)
                if checked is None:
                    raise ValueError(
                        f"{_sample_subject(sample)} has {content.type} '{reference}' "
                        "in its input, which is not inside its dataset's directory. "
                        "Media in input read from a dataset must be a data URI, an "
                        "http(s) URL, or a path inside the dataset's directory. To "
                        "use other files, build the sample's input in Python with a "
                        "record_to_sample function."
                    )
                # store the path that was checked, so the file read later is
                # the file checked here whatever the working directory is then
                _set_media_reference(content, checked)


def _media_reference(content: Content) -> str | None:
    if isinstance(content, ContentImage):
        return content.image
    elif isinstance(content, ContentAudio):
        return content.audio
    elif isinstance(content, ContentVideo):
        return content.video
    elif isinstance(content, ContentDocument):
        return content.document
    else:
        return None


def _set_media_reference(content: Content, reference: str) -> None:
    if isinstance(content, ContentImage):
        content.image = reference
    elif isinstance(content, ContentAudio):
        content.audio = reference
    elif isinstance(content, ContentVideo):
        content.video = reference
    elif isinstance(content, ContentDocument):
        content.document = reference


def _reference_within(path: str, root: str | None) -> str | None:
    """The reference to read `path` by if it is inside `root`, otherwise `None`.

    A relative local path comes back absolute. It is taken as relative to
    `root`, never to the working directory, which can differ between loading
    the dataset and reading the file.
    """
    # chained filesystems (e.g. "simplecache::file://...") are never a plain
    # path inside the dataset's directory
    if not root or "::" in path:
        return None
    try:
        path_fs = filesystem(path)
        root_fs = filesystem(root)
        if path_fs.is_local() and root_fs.is_local():
            root_abs = _local_path(root_fs, root)
            local = os.path.expanduser(_without_local_protocol(path))
            relative = not os.path.isabs(local)
            if relative:
                local = os.path.join(root_abs, local)
            # normalise the same way the reader does, so the path checked is
            # the path that is opened
            path_abs = _local_path(path_fs, local)
            within = os.path.commonpath(
                [os.path.realpath(path_abs), os.path.realpath(root_abs)]
            ) == os.path.realpath(root_abs)
            if not within:
                return None
            # an absolute reference names the same file wherever it is read from
            return path_abs if relative else path
        elif not path_fs.is_local() and not root_fs.is_local():
            # Compared as written: object stores read "." and ".." as literal
            # parts of a key, so normalising them away would check a different
            # object from the one that is read. A reference with such a part
            # is refused, as other filesystems do collapse them.
            prefix = root.rstrip("/") + "/"
            if not path.startswith(prefix):
                return None
            parts = path[len(prefix) :].split("/")
            return None if any(part in ("", ".", "..") for part in parts) else path
        else:
            return None
    except Exception:
        # fail closed (unknown protocols, paths on different drives, ...)
        return None


def _local_path(fs: FileSystem, path: str) -> str:
    # absolute: fsspec resolves a relative local path against the working
    # directory
    return str(fs.fs._strip_protocol(os.path.expanduser(path)))


def _without_local_protocol(path: str) -> str:
    # as fsspec's local filesystem strips them, but without making the path
    # absolute against the working directory
    for prefix in ("file://", "local://", "file:", "local:"):
        if path.startswith(prefix):
            return path[len(prefix) :]
    return path


def _sample_subject(sample: Sample) -> str:
    return "Sample" if sample.id is None else f"Sample '{sample.id}'"
