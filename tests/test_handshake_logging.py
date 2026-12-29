"""Verify that the integration's setup and recovery logs omit session tokens."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from vrchatapi.websocket import VRChatWebSocket
from yarl import URL

from custom_components.vrchat import coordinator


@pytest.mark.parametrize("status", [401, 503])
@pytest.mark.parametrize("recovery", [False, True])
async def test_pipeline_failures_do_not_log_session_tokens(
    monkeypatch, caplog, status, recovery
):
    """Log failures helpfully without exposing request URLs or response text."""
    token = "fixture-not-a-real-session-cookie"

    async def refuse(url, **_kwargs):
        assert URL(url).query["authToken"] == token
        request = aiohttp.RequestInfo(URL(url), "GET", {}, URL(url))
        raise aiohttp.WSServerHandshakeError(
            request, (), status=status, message=f"untrusted response: {token}"
        )

    session = SimpleNamespace(closed=False, ws_connect=refuse)
    socket = VRChatWebSocket(auth_token=token, session=session)
    api = SimpleNamespace(copy=MagicMock(), clear_cookie=MagicMock())
    async def start(_user):
        await socket.connect()

    replacement = SimpleNamespace(
        start=AsyncMock(side_effect=start), close=AsyncMock()
    )
    entry = SimpleNamespace(
        entry_id="fixture_entry",
        unique_id="usr_handshake_fixture",
        title="Fixture",
        data={coordinator.CONF_2FA_CODE_ENTITY: "sensor.fixture"},
        async_start_reauth=MagicMock(),
    )
    store = SimpleNamespace(async_load=AsyncMock(return_value={}))
    hass = SimpleNamespace(
        states={"sensor.fixture": SimpleNamespace(state="000000")},
        config_entries=SimpleNamespace(async_schedule_reload=MagicMock()),
    )
    caplog.set_level("DEBUG", logger=coordinator.__name__)
    monkeypatch.setattr(coordinator.dr, "async_get", MagicMock())
    monkeypatch.setattr(coordinator, "VRChatAPI", MagicMock(return_value=api))
    monkeypatch.setattr(coordinator, "get_vrchat_auth_cookie_store", lambda *_: store)
    monkeypatch.setattr(coordinator, "RESTART_DUE_TO_AUTH_ERROR_BACKOFFS", (0, 0))
    runtime = coordinator.VRChatAccountDataCoordinator(hass, entry)
    monkeypatch.setattr(runtime, "_new_client", MagicMock(return_value=replacement))
    monkeypatch.setattr(runtime, "_authenticate_api", AsyncMock(return_value={}))

    if recovery:
        api.copy.return_value = api
        runtime.client = SimpleNamespace(api=api)
        await runtime._reauthenticate()
        assert replacement.start.await_count == 2
        assert replacement.close.await_count == 2
        if status == 401:
            entry.async_start_reauth.assert_called_once_with(hass)
            hass.config_entries.async_schedule_reload.assert_not_called()
        else:
            entry.async_start_reauth.assert_not_called()
            hass.config_entries.async_schedule_reload.assert_called_once_with("fixture_entry")
        assert "VRChat account recovery failed" in caplog.text
    else:
        error_type = (
            coordinator.VRChatAccountAuthFailed
            if status == 401 else coordinator.VRChatAccountSetupFailed
        )
        with pytest.raises(error_type):
            await runtime.async_start()
        replacement.close.assert_awaited_once()
        if status == 503:
            assert "VRChat setup will retry" in caplog.text

    if recovery or status == 503:
        assert f"HTTP {status}" in caplog.text
    assert "Traceback" not in caplog.text
    assert token not in caplog.text
    assert "authToken" not in caplog.text
    assert "untrusted response" not in caplog.text
