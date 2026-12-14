"""SmartHQ error types and log redaction (standard library only)."""
from __future__ import annotations

from urllib.parse import urlsplit


class SmartHQError(Exception):
    """API error wrapper. Messages never include credentials or response bodies."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class SmartHQAuthError(SmartHQError):
    """The account's token was rejected or could not be refreshed."""


def is_auth_error(err: BaseException) -> bool:
    return isinstance(err, SmartHQAuthError) or getattr(err, "status", None) == 401


def describe_error(err: BaseException) -> str:
    """Error type plus HTTP status when known; never the message text.

    aiohttp exceptions embed the request URL, and the SmartHQ WebSocket URL
    carries the access token in its query string.
    """
    status = getattr(err, "status", None)
    return f"{type(err).__name__} (HTTP {status})" if status else type(err).__name__


def safe_url(url: str) -> str:
    """scheme://host/path without the query string (which can carry tokens)."""
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return "<url>"
    return f"{parts.scheme}://{parts.hostname or ''}{parts.path}"


def safe_host(url: str) -> str:
    try:
        return urlsplit(str(url)).hostname or "<unknown host>"
    except ValueError:
        return "<unknown host>"
