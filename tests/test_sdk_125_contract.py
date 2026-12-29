"""Exercise the installed SDK 1.25.0 error contract at the HA boundary."""

from types import SimpleNamespace

from vrchatapi.exceptions import RateLimitException, ResponseDecodeException, TransportException

from custom_components.vrchat.api_errors import retry_after
from custom_components.vrchat.config_flow import _auth_error_key


def test_sdk_rate_limit_is_consumed_by_ha():
    error = RateLimitException(
        http_resp=SimpleNamespace(
            status=429,
            reason="fixture",
            data=b"",
            headers={"Retry-After": "125"},
        )
    )
    assert retry_after(error) == 125
    assert _auth_error_key(error) == "rate_limited"


def test_sdk_connection_errors_are_consumed_by_ha():
    assert _auth_error_key(TransportException("tls")) == "cannot_connect"
    assert _auth_error_key(ResponseDecodeException(status=200)) == "cannot_connect"
