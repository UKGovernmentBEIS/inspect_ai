import re
from urllib.parse import urlsplit, urlunsplit

REDACTED = "<redacted>"


def url_for_display(url: str) -> str:
    """`url` for a log record or error message, without the parts that carry credentials.

    Userinfo, the query and the fragment are each replaced by `<redacted>`, so
    the result is visibly not the URL that was requested. A URL with none of
    them is returned as given. A string that cannot be parsed is replaced
    whole. So is one with no host name and an `@` outside its userinfo (a
    missing scheme, slash or host name), because that `@` may end credentials
    that were not parsed as userinfo. Credentials in the path are not
    recognised, including a password whose unencoded `/` ends the host early.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return REDACTED
    # The query and fragment count: an unencoded `?` or `#` in a password puts
    # its `@` there, and the text before it would be shown.
    if not parts.hostname and "@" in parts.path + parts.query + parts.fragment:
        return REDACTED
    _, has_userinfo, host = parts.netloc.rpartition("@")
    if not (has_userinfo or parts.query or parts.fragment):
        return url
    return urlunsplit(
        (
            parts.scheme,
            f"{REDACTED}@{host}" if has_userinfo else host,
            parts.path,
            parts.query and REDACTED,
            parts.fragment and REDACTED,
        )
    )


def is_http_url(url: str) -> bool:
    return url.startswith("http://") or url.startswith("https://")


def is_data_uri(url: str) -> bool:
    # Match any data: URI with a base64 payload. Per RFC 2397 the media type is
    # optional (e.g. "data:;base64,...") and may carry parameters such as
    # ";charset=utf-8", so only require the ";base64," marker before the data.
    pattern = r"^data:[^,]*;base64,"
    return re.match(pattern, url) is not None


def data_uri_mime_type(data_url: str) -> str | None:
    pattern = r"^data:([^;,]+)[;,]"
    match = re.match(pattern, data_url)
    if match:
        mime_type = match.group(1)
        return mime_type
    else:
        return None


def data_uri_to_base64(data_uri: str) -> str:
    pattern = r"^data:[^,]*,"
    stripped_uri = re.sub(pattern, "", data_uri)
    return stripped_uri
