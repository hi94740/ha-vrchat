"""Authentication callbacks must not expose SDK response details."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
import traceback

import pytest
from vrchatapi.exceptions import ApiException
from vrchatapi.highlevel import TwoFactorAuthChallenge, TwoFactorAuthRequired

from custom_components.vrchat import coordinator


def runtime_with_code():
    """Prepare a runtime with only a synthetic automatic TOTP state."""
    runtime = object.__new__(coordinator.VRChatAccountDataCoordinator)
    runtime.config_entry = SimpleNamespace(
        title="Fixture", data={coordinator.CONF_2FA_CODE_ENTITY: "sensor.fixture"}
    )
    runtime.hass = SimpleNamespace(states={"sensor.fixture": SimpleNamespace(state="000000")})
    return runtime


def test_auth_callback_omits_error_contents(caplog):
    """Even exception text containing a header/body must stay out of the log."""
    runtime = runtime_with_code()
    runtime.auto_restart = False
    runtime._auth_error(RuntimeError("fake-secret-token"))
    assert "authentication expired" in caplog.text
    assert "fake-secret-token" not in caplog.text


@pytest.mark.parametrize("verify_failure", [False, True])
async def test_challenge_not_chained_to_followup_error(verify_failure):
    """The response that requested 2FA cannot appear in later tracebacks."""
    runtime = runtime_with_code()
    challenge = TwoFactorAuthRequired(TwoFactorAuthChallenge.TOTP)
    challenge.reason = "fixture-cookie-secret"
    failure = ApiException(status=503, reason="fixture-service-error")
    api = SimpleNamespace(
        get_current_user=AsyncMock(side_effect=[challenge, failure]),
        verify2_fa=AsyncMock(side_effect=failure if verify_failure else None),
    )
    with pytest.raises(ApiException) as err:
        await runtime._authenticate_api(api)
    assert err.value is failure
    assert "fixture-cookie-secret" not in "".join(traceback.format_exception(err.value))


async def test_invalid_automatic_code_does_not_chain_sdk_response():
    """A translated authentication failure must not print the raw SDK error."""
    runtime = runtime_with_code()
    api = SimpleNamespace(
        get_current_user=AsyncMock(side_effect=TwoFactorAuthRequired(TwoFactorAuthChallenge.TOTP)),
        verify2_fa=AsyncMock(side_effect=ApiException(status=401, reason="fixture-cookie-secret")),
    )
    with pytest.raises(coordinator.VRChatAccountAuthFailed) as err:
        await runtime._authenticate_api(api)
    assert "fixture-cookie-secret" not in "".join(traceback.format_exception(err.value))


@pytest.mark.parametrize("lang", ["en", "zh-Hans"])
def test_auth_and_setup_error_translations(lang):
    """Reviewer-requested exception keys have all matching placeholders."""
    import json
    import re
    from pathlib import Path
    import string

    base = Path(coordinator.__file__).parent / "translations"
    strings = json.loads((base / f"{lang}.json").read_text())["exceptions"]
    expected = {
        "auth_failed": {"config_entry_title"},
        "auto_2fa_auth_failed": {"config_entry_title", "totp_code_entity"},
        "auto_2fa_not_ready": {"totp_code_entity"},
        "setup_failed": {"config_entry_title"},
    }
    for key, placeholders in expected.items():
        fields = {
            name
            for _, name, _, _ in string.Formatter().parse(strings[key]["message"])
            if name is not None
        }
        assert fields == placeholders
        assert all(re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", field) for field in fields)
