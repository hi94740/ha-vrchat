"""Automatic TOTP should use only ready six-digit state values."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from vrchatapi.highlevel import TwoFactorAuthChallenge, TwoFactorAuthRequired

from custom_components.vrchat import config_flow, coordinator

ENTITY = "sensor.fixture"
STATES = [None, "unknown", "unavailable", "", "12345", "1234567", "abc123", "１２３４５６", 123456]


def hass_for(code):
    return SimpleNamespace(states={} if code is None else {ENTITY: SimpleNamespace(state=code)})


def challenge_api():
    challenge = TwoFactorAuthRequired(TwoFactorAuthChallenge.TOTP)
    return SimpleNamespace(
        get_current_user=AsyncMock(side_effect=[challenge, {"id": "fixture"}]),
        verify2_fa=AsyncMock(),
        close=AsyncMock(),
        config={},
        cookie={},
    )


@pytest.mark.parametrize("code", STATES)
async def test_missing_automatic_code_falls_back_to_manual_form(monkeypatch, code):
    flow = config_flow.VRChatConfigFlow()
    flow.context = {}
    flow.hass = hass_for(code)
    api = challenge_api()
    monkeypatch.setattr(config_flow, "VRChatAPI", lambda *args, **kwargs: api)
    monkeypatch.setattr(flow, "complete_setup", AsyncMock(return_value={}))
    result = await flow.async_step_login(
        {"username": "fixture-user", "password": "fixture", "options": {"2fa_code_entity": ENTITY}}
    )
    assert result["step_id"] == "2fa"
    assert result["errors"] == {"base": "auto_2fa_not_ready"}
    api.verify2_fa.assert_not_awaited()
    assert api.get_current_user.await_count == 1
    # A manually entered code can use the same session instead of relogging.
    api.cookie = {}
    api.config = {}
    result = await flow.async_step_2fa({"2fa_code": "000123"})
    assert result == {}
    api.verify2_fa.assert_awaited_once_with("000123")


@pytest.mark.parametrize("code", STATES)
async def test_setup_waits_for_ready_automatic_code(code):
    runtime = object.__new__(coordinator.VRChatAccountDataCoordinator)
    runtime.hass = hass_for(code)
    runtime.config_entry = SimpleNamespace(data={"2fa_code_entity": ENTITY}, title="Fixture")
    api = challenge_api()
    with pytest.raises(coordinator.VRChatAutomaticCodeNotReady):
        await runtime._authenticate_api(api)
    api.verify2_fa.assert_not_awaited()


async def test_setup_preserves_leading_zeroes():
    runtime = object.__new__(coordinator.VRChatAccountDataCoordinator)
    runtime.hass = hass_for("000123")
    runtime.config_entry = SimpleNamespace(data={"2fa_code_entity": "sensor.fixture"})
    api = challenge_api()
    assert await runtime._authenticate_api(api) == {"id": "fixture"}
    api.verify2_fa.assert_awaited_once_with("000123")


async def test_recovery_does_not_start_login_until_code_is_ready(monkeypatch):
    runtime = object.__new__(coordinator.VRChatAccountDataCoordinator)
    runtime.hass = hass_for("unavailable")
    runtime.config_entry = SimpleNamespace(
        entry_id="entry",
        data={"2fa_code_entity": ENTITY}, async_start_reauth=MagicMock(),
    )
    runtime.hass.config_entries = SimpleNamespace(async_schedule_reload=MagicMock())
    runtime.client = SimpleNamespace(api=SimpleNamespace(copy=MagicMock()))
    runtime.auto_restart = True
    monkeypatch.setattr(coordinator, "RESTART_DUE_TO_AUTH_ERROR_BACKOFFS", [0, 0])
    await runtime._reauthenticate()
    runtime.client.api.copy.assert_not_called()
    runtime.config_entry.async_start_reauth.assert_not_called()
    runtime.hass.config_entries.async_schedule_reload.assert_called_once_with("entry")
