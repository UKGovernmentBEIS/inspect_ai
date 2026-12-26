"""Hypothesis strategies for eval log samples.

`eval_samples()` builds `EvalSample` values with messages, model output,
scores and a transcript of events, all holding raw values (the sample is
marked resolved with "full", as one produced by a run and fully resolved).
The text slots draw from `hostile_text()`, which favours the strings the log
code treats specially: ones that begin with `attachment://` or `tc://`
(including ones naming a key the sample really stores), text over the
100-character pooling threshold, and data URIs. JSON slots draw from
`json_values()`, which includes NaN and the infinities, `True` beside `1`,
and occasional deep nesting.

Text is drawn from a small per-sample pool as well as fresh, so the same
content recurs across messages and events, as it does in a real transcript,
and exercises attachment and pool de-duplication.

The strategies leave out inputs that hit a known bug, each marked
"Known bug" with the test in `tests/log/test_log_roundtrip_properties.py`
that reproduces it. When a fix lands, remove the exclusion.
"""

from __future__ import annotations

import base64
import math
import string
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

from hypothesis import strategies as st
from pydantic import JsonValue

from inspect_ai._util.content import (
    Content,
    ContentAudio,
    ContentData,
    ContentDocument,
    ContentImage,
    ContentReasoning,
    ContentText,
    ContentToolUse,
    ContentVideo,
)
from inspect_ai._util.error import EvalError
from inspect_ai._util.hash import content_key
from inspect_ai._util.json import JsonChange
from inspect_ai.dataset import Sample
from inspect_ai.event import (
    Event,
    InfoEvent,
    ModelEvent,
    SampleInitEvent,
    ScoreEvent,
    SpanBeginEvent,
    SpanEndEvent,
    StateEvent,
    StoreEvent,
    SubtaskEvent,
    ToolEvent,
)
from inspect_ai.log import EvalSample
from inspect_ai.log._condense import (
    WalkContext,
    events_attachment_fn,
    mark_attachments_resolved,
    walk_chat_message,
)
from inspect_ai.log._log import EvalRetryError
from inspect_ai.model import (
    ChatCompletionChoice,
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
    GenerateConfig,
    ModelCall,
    ModelOutput,
)
from inspect_ai.scorer import Score
from inspect_ai.tool import ToolCall, ToolInfo
from inspect_ai.tool._tool_call import ToolCallContent

REF_PREFIXES = ("attachment://", "tc://")
"""Prefixes readers take as an attachment reference."""

POOL_THRESHOLD = 100
"""Event text longer than this is pooled as an attachment (`events_attachment_fn`)."""

MAX_JSON_DEPTH = 230
"""Deepest JSON value drawn by default.

Known bug: condensing replaces content nested deeper than
`MAX_JSON_VALUE_DEPTH` (240), counted from the sample, even when the log
writer could write it (test_writable_deep_content_survives_condensing). This
leaves room for a value's own position in the sample. It is fixed here,
not derived from that limit, so lowering the limit fails the properties.
"""

_PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes(range(40))).decode()
DATA_URIS = (
    f"data:image/png;base64,{_PNG}",
    "data:audio/wav;base64,UklGRiQAAABXQVZF",
    "data:application/pdf;base64,JVBERi0xLjQK",
)

_short_text = st.text(max_size=12)
_ascii = st.text(alphabet=string.ascii_letters + string.digits, max_size=12)
_nonempty_ascii = st.text(
    alphabet=string.ascii_letters + string.digits, min_size=1, max_size=12
)
_lone_surrogates = st.text(
    alphabet=st.characters(min_codepoint=0xD800, max_codepoint=0xDFFF),
    min_size=1,
    max_size=3,
)


class Slots(NamedTuple):
    """The strategies a sample's fields draw from."""

    text: st.SearchStrategy[str]
    """Text, for every string slot."""

    keys: st.SearchStrategy[str]
    """Dict keys in JSON values."""

    json: st.SearchStrategy[JsonValue]
    """JSON values (`json_values`)."""

    floats: st.SearchStrategy[float]
    """Floats, for score values."""


@st.composite
def _ref_text(draw: st.DrawFn, atoms: list[str]) -> str:
    """Text that begins with a reference prefix.

    The key is random, the content key of another string in the sample (so
    it names an attachment condensing will really create), or a hash-like
    string of the right width.
    """
    prefix = draw(st.sampled_from(REF_PREFIXES))
    key = draw(
        st.one_of(
            _short_text,
            st.sampled_from(atoms).map(content_key) if atoms else st.nothing(),
            st.text(alphabet="0123456789abcdef", min_size=32, max_size=32),
        )
    )
    suffix = draw(st.sampled_from(["", " ", "\n", "/x"]))
    return f"{prefix}{key}{suffix}"


def _fresh_text(atoms: list[str], surrogates: bool) -> st.SearchStrategy[str]:
    fresh = st.one_of(
        _short_text,
        _ref_text(atoms),
        # around the pooling threshold, sometimes with a reference prefix
        st.tuples(
            st.sampled_from(["", *REF_PREFIXES]),
            st.text(min_size=1, max_size=8),
            st.integers(min_value=POOL_THRESHOLD // 2, max_value=POOL_THRESHOLD + 5),
        ).map(lambda t: t[0] + (t[1] * t[2])[: POOL_THRESHOLD + 10]),
        st.sampled_from(DATA_URIS),
    )
    return fresh | _lone_surrogates if surrogates else fresh


def hostile_text(
    atoms: list[str] | None = None, surrogates: bool = False
) -> st.SearchStrategy[str]:
    """Text that is often content the log code treats specially.

    Args:
        atoms: Strings already used in the sample. Half the draws reuse one,
            so content recurs across fields.
        surrogates: Include lone surrogates. A log writes one as escaped
            text (`to_json_safe`), so it does not read back as written.
    """
    atoms = atoms or []
    fresh = _fresh_text(atoms, surrogates)
    if not atoms:
        return fresh
    return st.one_of(st.sampled_from(atoms), fresh)


def _floats(non_finite: bool = True) -> st.SearchStrategy[float]:
    finite = st.floats(allow_nan=False, allow_infinity=False)
    if not non_finite:
        return finite | st.just(-0.0)
    return finite | st.sampled_from([math.nan, math.inf, -math.inf, -0.0])


def json_values(
    text: st.SearchStrategy[str],
    keys: st.SearchStrategy[str],
    floats: st.SearchStrategy[float],
    max_depth: int = MAX_JSON_DEPTH,
) -> st.SearchStrategy[JsonValue]:
    """JSON values, with NaN and the infinities, and occasionally deep nesting.

    Args:
        text: Strings.
        keys: Dict keys.
        floats: Floats.
        max_depth: Deepest nesting drawn.
    """
    scalars: st.SearchStrategy[JsonValue] = st.one_of(
        st.none(),
        st.booleans(),
        st.integers(min_value=-(2**63), max_value=2**63),
        floats,
        text,
    )
    shallow = st.recursive(
        scalars,
        lambda children: st.one_of(
            st.lists(children, max_size=3),
            st.dictionaries(keys, children, max_size=3),
        ),
        max_leaves=8,
    )
    return st.one_of(shallow, _deep_json(scalars, max_depth))


@st.composite
def _deep_json(
    draw: st.DrawFn, leaf: st.SearchStrategy[JsonValue], max_depth: int
) -> JsonValue:
    """A value nested in alternating dicts and lists."""
    value = draw(leaf)
    depth = draw(st.integers(min_value=1, max_value=max_depth))
    for i in range(depth):
        value = [value] if i % 2 else {"k": value}
    return value


def json_dicts(
    slots: Slots, min_size: int = 0, max_size: int = 3
) -> st.SearchStrategy[dict[str, JsonValue]]:
    return st.dictionaries(slots.keys, slots.json, min_size=min_size, max_size=max_size)


def contents(slots: Slots) -> st.SearchStrategy[Content]:
    """One of each kind of message content, with text in every text slot."""
    text = slots.text
    return st.one_of(
        st.builds(ContentText, text=text),
        st.builds(
            ContentReasoning,
            reasoning=text,
            signature=st.none() | text,
            redacted=st.booleans(),
        ),
        st.builds(ContentImage, image=st.sampled_from(DATA_URIS[:1]) | text),
        st.builds(ContentAudio, audio=text, format=st.sampled_from(["wav", "mp3"])),
        st.builds(ContentVideo, video=text, format=st.just("mp4")),
        # Known bug: an empty filename reads back derived from the attachment key
        # (test_document_with_empty_filename_reads_back_as_written). A nonempty
        # MIME type also keeps arbitrary text such as "//[" away from
        # mimetypes.guess_type, which raises on it on Python 3.14.
        st.builds(
            ContentDocument,
            document=text,
            filename=_nonempty_ascii,
            mime_type=st.sampled_from(["application/octet-stream", "text/plain"]),
        ),
        st.builds(ContentData, data=json_dicts(slots)),
        st.builds(
            ContentToolUse,
            tool_type=st.just("web_search"),
            id=_ascii,
            name=_ascii,
            arguments=text,
            result=text,
            error=st.none() | text,
        ),
    )


def _message_content(slots: Slots) -> st.SearchStrategy[str | list[Content]]:
    return st.one_of(slots.text, st.lists(contents(slots), max_size=3))


def tool_calls(slots: Slots) -> st.SearchStrategy[ToolCall]:
    return st.builds(
        ToolCall,
        id=_ascii,
        function=_ascii,
        arguments=json_dicts(slots),
        parse_error=st.none() | slots.text,
        view=st.none()
        | st.builds(
            ToolCallContent,
            title=st.none() | slots.text,
            format=st.sampled_from(["text", "markdown"]),
            content=slots.text,
        ),
    )


def _assistant_tool_calls(slots: Slots) -> st.SearchStrategy[list[ToolCall] | None]:
    # Known bug: an empty list reads back as None when the content is a list
    # (test_assistant_empty_tool_calls_read_back_as_written).
    return st.none() | st.lists(tool_calls(slots), min_size=1, max_size=2)


def chat_messages(slots: Slots) -> st.SearchStrategy[ChatMessage]:
    """One chat message of any role."""
    content = _message_content(slots)
    metadata = st.none() | json_dicts(slots, max_size=2)
    return st.one_of(
        st.builds(ChatMessageSystem, content=content, metadata=metadata),
        st.builds(ChatMessageUser, content=content, metadata=metadata),
        st.builds(
            ChatMessageAssistant,
            content=content,
            tool_calls=_assistant_tool_calls(slots),
            model=st.none() | _ascii,
            metadata=metadata,
        ),
        st.builds(
            ChatMessageTool,
            content=content,
            tool_call_id=st.none() | _ascii,
            function=st.none() | _ascii,
            metadata=metadata,
        ),
    )


def model_outputs(slots: Slots) -> st.SearchStrategy[ModelOutput]:
    assistant = st.builds(
        ChatMessageAssistant,
        content=_message_content(slots),
        tool_calls=_assistant_tool_calls(slots),
    )
    return st.builds(
        ModelOutput,
        model=_ascii,
        choices=st.lists(
            st.builds(ChatCompletionChoice, message=assistant), max_size=2
        ),
        # empty lets the validator derive it from the first choice
        completion=st.just("") | slots.text,
        error=st.none() | slots.text,
    ).filter(_completion_not_a_reference_to_first_choice)


def _completion_not_a_reference_to_first_choice(output: ModelOutput) -> bool:
    # Known bug: a completion equal to the first choice's text as an event
    # condenses it, where that differs from the text, reads back as the text
    # (test_completion_equal_to_a_reference_reads_back_as_written).
    if not output.choices:
        return True
    message = output.choices[0].message
    # The walker gets a copy, so nothing it does reaches the sample.
    condensed = walk_chat_message(
        message.model_copy(deep=True),
        events_attachment_fn({}, escape_refs=True),
        WalkContext(message_cache={}, only_core=False),
    ).text
    return output.completion != condensed or condensed == message.text


def scores(slots: Slots) -> st.SearchStrategy[Score]:
    scalar = st.one_of(st.booleans(), st.integers(), slots.floats, slots.text)
    return st.builds(
        Score,
        value=st.one_of(
            scalar,
            st.lists(scalar, max_size=3),
            st.dictionaries(_ascii, st.one_of(scalar, st.none()), max_size=3),
        ),
        answer=st.none() | slots.text,
        explanation=st.none() | slots.text,
        metadata=st.none() | json_dicts(slots, max_size=2),
    )


_EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc)
_timestamps = st.integers(min_value=0, max_value=10**6).map(
    lambda s: _EPOCH + timedelta(seconds=s)
)


@st.composite
def model_events(
    draw: st.DrawFn, slots: Slots, conversation: list[ChatMessage]
) -> ModelEvent:
    """A model event whose input is a prefix of the sample's conversation.

    Successive events share message objects, as a real transcript does, which
    is what the message pool de-duplicates.
    """
    cut = draw(st.integers(min_value=0, max_value=len(conversation)))
    model_input = list(conversation[:cut])
    new_version = draw(st.booleans())
    if model_input and new_version:
        # another version of a message under the same id, as when a solver
        # changes a message the transcript has already logged
        i = draw(st.integers(min_value=0, max_value=len(model_input) - 1))
        model_input[i] = model_input[i].model_copy(
            update={"content": draw(_message_content(slots))}
        )
    wire_message = st.fixed_dictionaries(
        {"role": st.sampled_from(["user", "assistant"]), "content": slots.text}
    )
    call = draw(
        st.none()
        | st.builds(
            ModelCall,
            request=st.fixed_dictionaries(
                {"messages": st.lists(wire_message, max_size=3)},
                optional={"extra": slots.json},
            ),
            # Known bug: an empty response reads back as None
            # (test_model_call_empty_response_reads_back_as_written).
            response=st.none() | json_dicts(slots, min_size=1, max_size=3),
        )
    )
    return ModelEvent(
        timestamp=draw(_timestamps),
        model=draw(_ascii),
        input=model_input,
        tools=draw(
            st.lists(
                st.builds(ToolInfo, name=_ascii, description=slots.text), max_size=2
            )
        ),
        tool_choice="auto",
        config=GenerateConfig(),
        output=draw(model_outputs(slots)),
        error=draw(st.none() | slots.text),
        call=call,
    )


def _tool_events(slots: Slots) -> st.SearchStrategy[ToolEvent]:
    media = st.builds(ContentImage, image=st.sampled_from(DATA_URIS[:1]) | slots.text)
    result = st.one_of(
        slots.text,
        st.integers(),
        st.booleans(),
        media,
        st.lists(st.builds(ContentText, text=slots.text) | media, max_size=3),
    )
    return st.builds(
        ToolEvent,
        timestamp=_timestamps,
        id=_ascii,
        function=_ascii,
        arguments=json_dicts(slots),
        result=result,
    )


def _json_changes(slots: Slots) -> st.SearchStrategy[JsonChange]:
    return st.builds(
        JsonChange,
        op=st.sampled_from(["add", "replace", "remove"]),
        path=_ascii.map(lambda p: f"/{p}"),
        value=slots.json,
        replaced=slots.json,
    )


def leaf_events(
    slots: Slots, conversation: list[ChatMessage]
) -> st.SearchStrategy[Event]:
    """Events of the kinds whose content condensing rewrites, and a few it doesn't."""
    return st.one_of(
        model_events(slots, conversation),
        _tool_events(slots),
        st.builds(
            InfoEvent,
            timestamp=_timestamps,
            source=st.none() | _ascii,
            # Known bug: None is dropped from the log, which then fails to read
            # (test_info_event_with_none_data_reads_back).
            data=slots.json.filter(lambda data: data is not None),
        ),
        st.builds(
            StoreEvent,
            timestamp=_timestamps,
            changes=st.lists(_json_changes(slots), max_size=2),
        ),
        st.builds(
            StateEvent,
            timestamp=_timestamps,
            changes=st.lists(_json_changes(slots), max_size=2),
        ),
        st.builds(
            SampleInitEvent,
            timestamp=_timestamps,
            sample=st.builds(
                Sample,
                input=slots.text
                | st.lists(chat_messages(slots), min_size=1, max_size=2),
                target=slots.text,
            ),
            state=slots.json,
        ),
        st.builds(ScoreEvent, timestamp=_timestamps, score=scores(slots)),
        st.builds(
            SubtaskEvent,
            timestamp=_timestamps,
            name=_ascii,
            input=json_dicts(slots),
            result=slots.json,
        ),
    )


@st.composite
def events(
    draw: st.DrawFn, slots: Slots, conversation: list[ChatMessage], max_size: int = 6
) -> list[Event]:
    """A transcript: leaf events, some inside a span."""
    leaves = draw(st.lists(leaf_events(slots, conversation), max_size=max_size))
    in_span = draw(st.booleans())
    if leaves and in_span:
        span = draw(_ascii)
        start = draw(st.integers(min_value=0, max_value=len(leaves)))
        end = draw(st.integers(min_value=start, max_value=len(leaves)))
        leaves = [
            *leaves[:start],
            SpanBeginEvent(timestamp=_EPOCH, id=span, name=span),
            *leaves[start:end],
            SpanEndEvent(timestamp=_EPOCH, id=span),
            *leaves[end:],
        ]
    return leaves


def _non_finite_as_none(value: object) -> object:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _non_finite_as_none(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_non_finite_as_none(item) for item in value]
    return value


def _no_versions_differ_only_in_null(events: list[Event]) -> bool:
    """Whether no two model input messages differ only in NaN, infinity or None.

    Known bug: the pool key encodes NaN, the infinities and None alike, so a
    version that differs from another only there reads back as the other
    (test_message_versions_with_one_pool_key_read_back). This is computed
    apart from the pool's own key, so a regression in the key is not hidden.
    """
    dumps = {
        repr(message.model_dump()): repr(_non_finite_as_none(message.model_dump()))
        for event in events
        if isinstance(event, ModelEvent)
        for message in event.input
    }
    return len(dumps) == len(set(dumps.values()))


def _eval_errors(slots: Slots) -> st.SearchStrategy[EvalError]:
    return st.builds(
        EvalError, message=slots.text, traceback=slots.text, traceback_ansi=slots.text
    )


def _encodable(text: str) -> bool:
    try:
        text.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


@st.composite
def eval_samples(
    draw: st.DrawFn,
    max_events: int = 6,
    max_depth: int = MAX_JSON_DEPTH,
    surrogates: bool = False,
    non_finite: bool = True,
) -> EvalSample:
    """An `EvalSample` holding raw values, marked resolved with "full".

    Args:
        draw: Hypothesis draw function.
        max_events: Most transcript events, spans aside.
        max_depth: Deepest nesting of a JSON value.
        surrogates: Include lone surrogates in text (see `hostile_text`).
        non_finite: Include NaN and the infinities.
    """
    atoms = draw(st.lists(_fresh_text([], surrogates), max_size=4))
    text = hostile_text(atoms, surrogates)
    # Known bug: a lone surrogate in a nested dict key fails the log writers
    # (test_surrogate_in_nested_key_writes).
    keys = _ascii | hostile_text([atom for atom in atoms if _encodable(atom)])
    floats = _floats(non_finite)
    slots = Slots(
        text=text,
        keys=keys,
        json=json_values(text, keys, floats, max_depth),
        floats=floats,
    )
    conversation = draw(st.lists(chat_messages(slots), max_size=5))
    sample = EvalSample(
        id=draw(st.integers(min_value=1, max_value=1000) | _ascii.filter(bool)),
        epoch=draw(st.integers(min_value=1, max_value=3)),
        input=draw(text | st.lists(chat_messages(slots), min_size=1, max_size=2)),
        target=draw(text | st.lists(text, max_size=2)),
        messages=conversation,
        output=draw(model_outputs(slots)),
        scores=draw(st.none() | st.dictionaries(_ascii, scores(slots), max_size=2)),
        metadata=draw(json_dicts(slots)),
        store=draw(json_dicts(slots)),
        events=draw(
            events(slots, conversation, max_size=max_events).filter(
                _no_versions_differ_only_in_null
            )
        ),
        error=draw(st.none() | _eval_errors(slots)),
        error_retries=draw(
            st.none()
            | st.lists(
                st.builds(
                    EvalRetryError,
                    message=text,
                    traceback=text,
                    traceback_ansi=text,
                    events=events(slots, conversation, max_size=3),
                ),
                max_size=2,
            )
        ),
    )
    return mark_attachments_resolved(sample, "full")
