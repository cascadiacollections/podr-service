"""Compatibility rules for the existing query-string API."""

import re
from typing import overload
from urllib.parse import urlsplit

from podr.config import FEED_MAX_COUNT, GENRES


class APIError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@overload
def parse_integer(value: str | None, default: int) -> int: ...
@overload
def parse_integer(value: str | None, default: None = None) -> int | None: ...
def parse_integer(value: str | None, default: int | None = None) -> int | None:
    # Preserve JavaScript parseInt(..., 10), including inputs such as '15px'.
    match = re.match(r"^\s*([+-]?)0*([0-9]+)", value or "")
    if not match:
        return default
    sign, digits = match.groups()
    # int() refuses more than 4300 digits with ValueError, which was a 500 on
    # every route that reads an integer. Every caller range-checks the result,
    # so a number that long only needs to stay out of range.
    if len(digits) > _INTEGER_DIGITS:
        digits = "1" + "0" * _INTEGER_DIGITS
    return int(sign + digits)


# More than any bound a caller checks against (the largest is 2**63 - 1).
_INTEGER_DIGITS = 30


def query_text(value: str | None) -> str:
    if not value:
        raise APIError("Missing required query parameter: q")
    # JavaScript measures UTF-16 code units, including surrogate pairs.
    if len(value.encode("utf-16-le")) // 2 > 200:
        raise APIError("Query exceeds maximum length of 200 characters")
    if re.search(r"<script|javascript:|on\w+=|<iframe|data:", value, re.I):
        raise APIError("Query contains invalid characters")
    return value


def search_limit(value: str | None) -> int:
    result = parse_integer(value) if value else 15
    if result is None or not 1 <= result <= 200:
        raise APIError("Limit must be between 1 and 200")
    return result


def genre_id(value: str | None) -> int:
    if not value or not value.strip():
        return -1
    result = parse_integer(value)
    if result != -1 and result not in GENRES:
        genres = ", ".join(f"{key} ({name})" for key, name in GENRES.items())
        raise APIError(f"Invalid genre ID. Valid genres: {genres}")
    return result


# The largest ID iTunes lookup accepts (2**63 - 1); one more returns HTTP 400.
MAX_PODCAST_ID = 2**63 - 1


def podcast_id(value: str | None) -> int:
    if not value:
        raise APIError("Missing required parameter: id")
    result = parse_integer(value)
    # iTunes rejects IDs past the signed 64-bit range with HTTP 400, and an
    # upstream 4xx counts as a circuit-breaker failure. Refuse them here.
    if result is None or result <= 0 or result > MAX_PODCAST_ID:
        raise APIError("Invalid podcast ID")
    return result


def feed_url(value: str | None) -> str:
    if not value:
        raise APIError("Missing required query parameter: rss_url")
    if len(value) > 2048:
        raise APIError("rss_url exceeds maximum length of 2048 characters")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:  # a malformed IPv6 host or invalid port
        raise APIError("rss_url must be an absolute http(s) URL") from None
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise APIError("rss_url must be an absolute http(s) URL")
    return value


def feed_count(value: str | None) -> int:
    return clamped_limit(value, FEED_MAX_COUNT, FEED_MAX_COUNT)


def clamped_limit(value: str | None, default: int, maximum: int) -> int:
    return min(max(parse_integer(value, default) or default, 1), maximum)
