import mimetypes
from pathlib import Path
from typing import Any, Literal, Sequence, Union

from pydantic import BaseModel, Field, JsonValue, model_validator

from inspect_ai._util.citation import Citation
from inspect_ai._util.url import data_uri_mime_type

_REPLAY_REASONING = "responses_encrypted_reasoning"


class ContentBase(BaseModel):
    internal: JsonValue | None = Field(default=None)
    """Model provider specific payload - typically used to aid transformation back to model types."""


class ContentText(ContentBase):
    """Text content."""

    type: Literal["text"] = Field(default="text")
    """Type."""

    text: str
    """Text content."""

    refusal: bool | None = Field(default=None)
    """Was this a refusal message?"""

    citations: Sequence[Citation] | None = Field(default=None)
    """Citations supporting the text block."""

    cache_breakpoint: bool | None = Field(default=None)
    """Place an explicit prompt-cache boundary after this block, replacing the provider's automatic breakpoints for the whole request. Unsupported placements (e.g. tool results, mid-conversation system messages, empty blocks) or models fall back to normal automatic caching. Anthropic Claude API and OpenAI `gpt-5.6`+ only."""


class ContentReasoning(ContentBase):
    """Reasoning content.

    See the specification for [thinking blocks](https://platform.claude.com/docs/en/build-with-claude/extended-thinking) for Claude models.
    """

    type: Literal["reasoning"] = Field(default="reasoning")
    """Type."""

    reasoning: str
    """Reasoning content."""

    summary: str | None = Field(default=None)
    """Reasoning summary or readable reasoning text, if available."""

    signature: str | None = Field(default=None)
    """Signature for reasoning content (used by some models to ensure that reasoning content is not modified for replay)"""

    redacted: bool = Field(default=False)
    """Indicates that the explicit content of this reasoning block has been redacted."""

    @classmethod
    def from_redacted(
        cls,
        *,
        reasoning: str,
        signature: str,
        replay: Literal["reasoning", "signature"],
    ) -> "ContentReasoning":
        """Create a redacted block and select which field carries its replay payload.

        Args:
            reasoning: Opaque reasoning or a display placeholder.
            signature: Item ID or opaque signature.
            replay: Field to send when replaying the redacted block.
        """
        return cls(
            reasoning=reasoning,
            signature=signature,
            redacted=True,
            internal={_REPLAY_REASONING: True} if replay == "reasoning" else None,
        )

    @property
    def redacted_replay(self) -> str | None:
        """Opaque replay payload for redacted blocks without a summary.

        Unmarked histories default to the signature.
        """
        if not self.redacted or self.signature is None or self.summary is not None:
            return None
        if (
            isinstance(self.internal, dict)
            and self.internal.get(_REPLAY_REASONING) is True
        ):
            return self.reasoning
        return self.signature

    @property
    def text(self) -> str:
        """Pure text rendering of reasoning (used for replay/interop)."""
        thinking = self.reasoning if not self.redacted else (self.summary or "")
        return f"<think>{thinking}</think>"


class ContentToolUse(ContentBase):
    """Server side tool use."""

    type: Literal["tool_use"] = Field(default="tool_use")
    """Type."""

    tool_type: Literal["web_search", "mcp_call", "code_execution"]
    """The type of the tool call."""

    id: str
    """The unique ID of the tool call."""

    name: str
    """Name of the tool."""

    context: str | None = Field(default=None)
    """Tool context (e.g. MCP Server)"""

    arguments: str
    """Arguments passed to the tool."""

    result: str
    """Result from the tool call."""

    error: str | None = Field(default=None)
    """The error from the tool call (if any)."""


class ContentImage(ContentBase):
    """Image content."""

    type: Literal["image"] = Field(default="image")
    """Type."""

    image: str
    """Either a URL of the image or the base64 encoded image data."""

    detail: Literal["auto", "low", "high", "original"] = Field(default="auto")
    """Specifies the detail level of the image.

    Currently only supported for OpenAI. Learn more in the [Vision guide](https://developers.openai.com/api/docs/guides/images-vision#choose-an-image-detail-level).
    """


ContentAudioFormat = Literal["wav", "mp3"]


class ContentAudio(ContentBase):
    """Audio content."""

    type: Literal["audio"] = Field(default="audio")
    """Type."""

    audio: str
    """Audio file path or base64 encoded data URL."""

    format: ContentAudioFormat
    """Format of audio data ('mp3' or 'wav')"""


ContentVideoFormat = Literal["mp4", "mpeg", "mov"]


class ContentVideo(ContentBase):
    """Video content."""

    type: Literal["video"] = Field(default="video")
    """Type."""

    video: str
    """Video file path or base64 encoded data URL."""

    format: ContentVideoFormat
    """Format of video data ('mp4', 'mpeg', or 'mov')"""


class ContentDocument(ContentBase):
    """Document content (e.g. a PDF)."""

    type: Literal["document"] = Field(default="document")
    """Type."""

    document: str
    """Document file path or base64 encoded data URL."""

    filename: str = Field(default_factory=str)
    """Document filename (automatically determined from 'document' if not specified)."""

    mime_type: str = Field(default_factory=str)
    """Document mime type (automatically determined from 'document' if not specified)."""

    citations: bool = Field(default=False)
    """Enable model-generated citations for text or PDF documents.

    Anthropic requires citations on all citation-capable documents in a request;
    the provider enables them on every text or PDF document when any document
    enables them. Image citations are unsupported. Providers without document-
    citation support ignore this field.
    """

    @model_validator(mode="before")
    @classmethod
    def set_name_and_mime_type(cls, data: Any) -> Any:
        """Automatically set name and mime_type if not provided."""
        if not isinstance(data, dict):
            return data
        document: str | None = data.get("document")
        filename: str | None = data.get("filename")
        mime_type: str | None = data.get("mime_type")

        if not document:
            # Let Pydantic handle the missing required field
            return data

        if document.startswith("data:"):
            if not mime_type:
                mime_type = data_uri_mime_type(document) or "application/octet-stream"
            if not filename:
                extension = mime_type.split("/")[-1]
                filename = f"document.{extension}"

        else:
            path = Path(document)
            if not filename:
                filename = path.name

            if not mime_type:
                guessed_type, _ = mimetypes.guess_type(str(path))
                mime_type = guessed_type or "application/octet-stream"

        data["filename"] = filename
        data["mime_type"] = mime_type

        return data


class ContentData(ContentBase):
    """Model internal."""

    type: Literal["data"] = Field(default="data")
    """Type."""

    data: dict[str, JsonValue]
    """Model provider specific payload - required for internal content."""


Content = Union[
    ContentText,
    ContentReasoning,
    ContentImage,
    ContentAudio,
    ContentVideo,
    ContentData,
    ContentToolUse,
    ContentDocument,
]
"""Content sent to or received from a model."""
