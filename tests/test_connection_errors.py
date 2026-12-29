"""Expected failures use translated errors and native retries, never raw logs."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import traceback

import aiohttp
import pytest
from vrchatapi.exceptions import ApiException

from custom_components.vrchat import config_flow, coordinator

SENTINEL = "fixture-url-auth-token"


@pytest.mark.parametrize("error,key", [
    (TimeoutError(SENTINEL), "cannot_connect"),
    (aiohttp.ClientConnectionError(SENTINEL), "cannot_connect"),
    (aiohttp.InvalidURL("http://example.invalid/" + SENTINEL), "cannot_connect"),
    (ApiException(status=503, reason=SENTINEL), "cannot_connect"),
    (ApiException(status=429, reason=SENTINEL), "rate_limited"),
])
@pytest.mark.parametrize("step,form", [
    ("login", {"username": "fixture", "password": "fixture-password"}),
    ("enter_cookies", {"auth": "fixture-auth"}),
    ("2fa", {"2fa_code": "001234"}),
    ("email_2fa", {"email_2fa_code": "001234"}),
])
async def test_expected_network_failure_form(step, form, error, key, monkeypatch):
    flow = config_flow.VRChatConfigFlow()
    flow.context = {}
    api = SimpleNamespace(
        close=AsyncMock(),
        verify2_fa=AsyncMock(side_effect=error),
        verify2_fa_email_code=AsyncMock(side_effect=error),
    )
    monkeypatch.setattr(config_flow, "VRChatAPI", lambda *_a, **_kw: api)
    monkeypatch.setattr(flow, "authenticate", AsyncMock(side_effect=error))
    await flow.set_api(api)
    try:
        result = await getattr(flow, f"async_step_{step}")(form)
        assert result["errors"] == {"base": key}
        assert SENTINEL not in repr(result)
    finally:
        await flow.close_api()


def fixture_rate_limit(delay):
    # Test both the previous SDK's status and the new SDK's typed response.
    error = ApiException(status=429, reason=SENTINEL)
    error.retry_after = delay
    return error


def prepare_runtime(monkeypatch, errors):
    api = SimpleNamespace(copy=MagicMock(), clear_cookie=MagicMock())
    api.copy.return_value = api
    replacement = SimpleNamespace(
        start=AsyncMock(side_effect=errors), close=AsyncMock()
    )
    entry = SimpleNamespace(
        entry_id="entry", unique_id="usr_fixture", title="Fixture",
        data={coordinator.CONF_2FA_CODE_ENTITY: "sensor.fixture"},
        async_start_reauth=MagicMock(),
    )
    store = SimpleNamespace(async_load=AsyncMock(return_value={}))
    hass = SimpleNamespace(
        states={"sensor.fixture": SimpleNamespace(state="000123")},
        config_entries=SimpleNamespace(async_schedule_reload=MagicMock()),
    )
    monkeypatch.setattr(coordinator.dr, "async_get", MagicMock())
    monkeypatch.setattr(coordinator, "VRChatAPI", MagicMock(return_value=api))
    monkeypatch.setattr(coordinator, "get_vrchat_auth_cookie_store", lambda *_: store)
    runtime = coordinator.VRChatAccountDataCoordinator(hass, entry)
    monkeypatch.setattr(runtime, "_new_client", MagicMock(return_value=replacement))
    monkeypatch.setattr(runtime, "_authenticate_api", AsyncMock(return_value={}))
    return runtime, api, replacement


@pytest.mark.parametrize("error,delay", [
    (TimeoutError(SENTINEL), None),
    (aiohttp.ClientError(SENTINEL), None),
    (fixture_rate_limit(125), 125),
    (ApiException(status=503, reason=SENTINEL), None),
])
async def test_setup_uses_native_retry(error, delay, monkeypatch, caplog):
    runtime, _, replacement = prepare_runtime(monkeypatch, [error])
    with pytest.raises(coordinator.VRChatAccountSetupFailed) as exc:
        await runtime.async_start()
    assert exc.value.retry_after == delay
    assert SENTINEL not in "".join(traceback.format_exception(exc.value))
    assert SENTINEL not in caplog.text
    replacement.close.assert_awaited_once()


async def test_recovery_honors_rate_limit_and_reloads_without_reauth(monkeypatch, caplog):
    runtime, api, replacement = prepare_runtime(
        monkeypatch, [fixture_rate_limit(125), fixture_rate_limit(240)]
    )
    runtime.client = SimpleNamespace(api=api)
    monkeypatch.setattr(coordinator, "RESTART_DUE_TO_AUTH_ERROR_BACKOFFS", [0, 60])
    sleep = AsyncMock()
    monkeypatch.setattr(coordinator.asyncio, "sleep", sleep)
    await runtime._reauthenticate()
    assert [call.args[0] for call in sleep.await_args_list] == [125, 240]
    assert replacement.start.await_count == 2
    runtime.config_entry.async_start_reauth.assert_not_called()
    runtime.hass.config_entries.async_schedule_reload.assert_called_once_with("entry")
    assert SENTINEL not in caplog.text
