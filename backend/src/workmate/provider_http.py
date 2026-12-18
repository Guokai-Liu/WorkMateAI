"""Shared HTTP error classification, independent of either model SDK."""

import time
from collections.abc import Callable
from email.utils import parsedate_to_datetime


def reason_for(status: int) -> str:
    if 300 <= status < 400:
        return "redirect"
    if status == 429:
        return "rate_limit"
    if status in (401, 403):
        return "auth"
    if status in (408, 504):
        return "timeout"
    if 500 <= status < 600:
        return "server"
    return "protocol"


def retry_after(value: str | None, now: Callable[[], float] = time.time) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is not None:
            return max(0.0, when.timestamp() - now())
    except ValueError, TypeError, OverflowError, OSError:
        return None
    return None
