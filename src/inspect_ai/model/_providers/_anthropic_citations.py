from typing import cast

from anthropic.types import (
    CitationCharLocation,
    CitationCharLocationParam,
    CitationContentBlockLocation,
    CitationContentBlockLocationParam,
    CitationPageLocation,
    CitationPageLocationParam,
    CitationsSearchResultLocation,
    CitationsWebSearchResultLocation,
    CitationWebSearchResultLocationParam,
    TextCitation,
    TextCitationParam,
)
from anthropic.types.beta import BetaTextCitation

from inspect_ai._util.citation import (
    Citation,
    DocumentCitation,
    DocumentRange,
    UrlCitation,
)

_NON_BETA_CITATIONS = (
    CitationCharLocation,
    CitationContentBlockLocation,
    CitationPageLocation,
    CitationsSearchResultLocation,
    CitationsWebSearchResultLocation,
)


def to_inspect_citation(
    input: TextCitation | BetaTextCitation | TextCitationParam,
) -> Citation:
    # a beta citation has the same fields under the same `type`: read it as one
    if not isinstance(input, dict) and not isinstance(input, _NON_BETA_CITATIONS):
        input = cast(TextCitationParam, input.model_dump())
    if isinstance(input, dict):
        if input["type"] == "char_location":
            input = CitationCharLocation.model_validate(input)
        elif input["type"] == "content_block_location":
            input = CitationContentBlockLocation.model_validate(input)
        elif input["type"] == "page_location":
            input = CitationPageLocation.model_validate(input)
        elif input["type"] == "search_result_location":
            input = CitationsSearchResultLocation.model_validate(input)
        elif input["type"] == "web_search_result_location":
            input = CitationsWebSearchResultLocation.model_validate(input)

    match input:
        case CitationsWebSearchResultLocation(
            cited_text=cited_text,
            title=title,
            url=url,
            encrypted_index=encrypted_index,
        ):
            # Sanitize a citation to work around https://github.com/anthropics/anthropic-sdk-python/issues/965.
            return UrlCitation(
                cited_text=cited_text,
                title=title
                if title is None or len(title) <= 255
                else title[:254] + "…",
                url=url,
                internal={"encrypted_index": encrypted_index},
            )

        case CitationCharLocation(
            cited_text=cited_text,
            document_index=document_index,
            document_title=title,
            end_char_index=end_char_index,
            start_char_index=start_char_index,
        ):
            return DocumentCitation(
                cited_text=cited_text,
                title=title,
                range=DocumentRange(
                    type="char", start_index=start_char_index, end_index=end_char_index
                ),
                internal={"document_index": document_index},
            )

        case CitationContentBlockLocation(
            cited_text=cited_text,
            document_index=document_index,
            document_title=title,
            end_block_index=end_block_index,
            start_block_index=start_block_index,
        ):
            return DocumentCitation(
                cited_text=cited_text,
                title=title,
                range=DocumentRange(
                    type="block",
                    start_index=start_block_index,
                    end_index=end_block_index,
                ),
                internal={"document_index": document_index},
            )

        case CitationPageLocation(
            cited_text=cited_text,
            document_index=document_index,
            document_title=title,
            end_page_number=end_page_number,
            start_page_number=start_page_number,
        ):
            return DocumentCitation(
                cited_text=cited_text,
                title=title,
                range=DocumentRange(
                    type="page",
                    start_index=start_page_number - 1,
                    end_index=end_page_number - 1,
                ),
                internal={"document_index": document_index},
            )

    assert False, f"Unexpected citation type: {input.type}"


def to_anthropic_citation(input: Citation) -> TextCitationParam | None:
    # NOTE: This function cannot assume that this module was responsible for the
    # creation of any Citation object found in the input. For example, when using
    # Tavily as an external web search provider, the citations will be created by
    # the Tavily code and will not have an internal.

    if (internal := input.internal) is None:
        return None

    cited_text = str(input.cited_text)
    match input:
        case UrlCitation(title=title, url=url):
            encrypted_index = internal.get("encrypted_index", None)
            assert isinstance(encrypted_index, str), (
                "URL citations require encrypted_index in internal field"
            )

            return CitationWebSearchResultLocationParam(
                type="web_search_result_location",
                cited_text=cited_text,
                title=title,
                url=url,
                encrypted_index=encrypted_index,
            )

        case DocumentCitation(title=title, range=range):
            document_index = internal.get("document_index", None)
            assert isinstance(document_index, int), (
                "DocumentCharCitation require encrypted_index in internal field"
            )
            assert range, "DocumentCitation must have a range"

            start_index = range.start_index
            end_index = range.end_index

            match range.type:
                case "char":
                    return CitationCharLocationParam(
                        type="char_location",
                        cited_text=cited_text,
                        document_title=title,
                        document_index=document_index,
                        start_char_index=start_index,
                        end_char_index=end_index,
                    )
                case "block":
                    return CitationContentBlockLocationParam(
                        type="content_block_location",
                        cited_text=cited_text,
                        document_title=title,
                        document_index=document_index,
                        start_block_index=start_index,
                        end_block_index=end_index,
                    )
                case "page":
                    return CitationPageLocationParam(
                        type="page_location",
                        cited_text=cited_text,
                        document_title=title,
                        document_index=document_index,
                        start_page_number=start_index + 1,
                        end_page_number=end_index + 1,
                    )

    # If we can't handle this citation type, raise an error
    raise ValueError(f"Unsupported citation type: {input.type}")
