"""Classify API and transport failures without exposing response contents."""

import math

import aiohttp
from vrchatapi.exceptions import ApiException, UnauthorizedException
from vrchatapi.websocket import VRChatWebSocketError

# Keep compatibility with the previous SDK until the new release is pinned.
# Its aiohttp transport exceptions are handled through the same boundary.
API_ERRORS = (ApiException, VRChatWebSocketError, aiohttp.ClientError, TimeoutError)


def status_code(error: Exception) -> int | None:
    """Return a real HTTP status, not arbitrary server-controlled values."""
    status = getattr(error, "status", None)
    return status if type(status) is int and 100 <= status <= 599 else None


def is_auth_error(error: Exception) -> bool:
    """Only an authentication challenge or HTTP 401 indicates authentication."""
    return isinstance(error, UnauthorizedException) or status_code(error) == 401


def is_connection_error(error: Exception) -> bool:
    """Identify malformed responses and expected connection failures."""
    status = status_code(error)
    if isinstance(error, (aiohttp.ClientError, TimeoutError, VRChatWebSocketError)):
        return True
    return isinstance(error, ApiException) and (
        getattr(error, "kind", None) is not None
        or (status is not None and (200 <= status < 300 or 500 <= status < 600))
    )


def retry_after(error: Exception) -> float | None:
    """Use the SDK's parsed Retry-After value without trusting raw headers."""
    if status_code(error) == 429:
        delay = getattr(error, "retry_after", None)
        if type(delay) in (int, float) and math.isfinite(delay) and delay >= 0:
            return float(delay)
    return None


def safe_failure_label(error: Exception) -> str:
    """Describe a failure using only locally classified information."""
    if (status := status_code(error)) is not None:
        return f"HTTP {status}"
    if is_connection_error(error):
        return "connection error"
    if isinstance(error, ApiException):
        return "API error"
    return "unexpected error"
