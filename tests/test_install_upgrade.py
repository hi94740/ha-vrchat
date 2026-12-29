"""Offline fresh-install and previous-entry upgrade lifecycle smoke tests."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from vrchatapi.highlevel import TwoFactorAuthChallenge, TwoFactorAuthRequired, VRChatAPI

from custom_components import vrchat
from custom_components.vrchat import config_flow, coordinator
from custom_components.vrchat.sensor import VRChatUserStatusDescriptionSensor

ACCOUNT = {
    "id": "usr_fixture", "username": "fixture-user", "displayName": "Fixture",
    "friends": [], "onlineFriends": [], "offlineFriends": [],
    "status": "active", "statusDescription": "Ready", "location": "offline",
}
CONFIG = {
    "username": "fixture-user", "password": "fixture-password",
    "proxy": "http://fixture:fixture-proxy@proxy.invalid:8080",
    "2fa_code_entity": "sensor.fixture",
}
OLD_COOKIE = {"auth": "old-fixture-session", "twoFactorAuth": "old-fixture-2fa"}
NEW_COOKIE = {"auth": "new-fixture-session", "twoFactorAuth": "new-fixture-2fa"}


class IdleSocket:
    """A pipeline that stays idle until the real SDK account is closed."""

    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.Future()


@pytest.mark.parametrize("upgrade", [False, True])
async def test_fresh_install_and_existing_entry_lifecycle(monkeypatch, upgrade):
    """Exercise config flow, persisted cookie handoff, SDK start and HA unload."""
    jar = OLD_COOKIE.copy() if upgrade else {}
    checks = []

    async def load():
        return jar.copy()

    async def save(cookie):
        jar.clear()
        jar.update(cookie)

    store = SimpleNamespace(async_load=AsyncMock(side_effect=load), async_save=AsyncMock(side_effect=save))
    registry = SimpleNamespace(
        async_get_device_by_identifier=MagicMock(return_value=None),
        async_get_or_create=MagicMock(),
    )
    entry = SimpleNamespace(
        unique_id=ACCOUNT["id"], entry_id="legacy-entry" if upgrade else "new-entry",
        title=ACCOUNT["username"], version=1, data=CONFIG.copy(),
        setup_lock=asyncio.Lock(), async_on_unload=MagicMock(),
    )
    entries = SimpleNamespace(
        async_get_known_entry=lambda _: entry,
        async_forward_entry_setups=AsyncMock(),
        async_unload_platforms=AsyncMock(return_value=True),
    )
    hass = SimpleNamespace(
        states={"sensor.fixture": SimpleNamespace(state="000123")},
        config_entries=entries,
        bus=SimpleNamespace(async_listen_once=MagicMock(return_value=MagicMock())),
    )
    monkeypatch.setattr(coordinator.dr, "async_get", lambda _: registry)
    monkeypatch.setattr(coordinator, "get_vrchat_auth_cookie_store", lambda *_: store)
    monkeypatch.setattr(config_flow, "get_vrchat_auth_cookie_store", lambda *_: store)
    initial_data = {}
    monkeypatch.setattr(coordinator, "InitialCurrentUserData", initial_data)
    monkeypatch.setattr(config_flow, "InitialCurrentUserData", initial_data)

    async def current_user(api):
        # Real SDK cookie jar + real high-level client; only the remote replies
        # are replaced with fixtures in this test.
        checks.append(api.cookie.copy())
        if not api.cookie.get("twoFactorAuth"):
            api.cookie = {"auth": NEW_COOKIE["auth"]}
            raise TwoFactorAuthRequired(TwoFactorAuthChallenge.TOTP)
        return ACCOUNT.copy()

    async def verify(api, code):
        assert code == "000123"
        assert api.cookie == {"auth": NEW_COOKIE["auth"]}
        api.cookie = {"twoFactorAuth": NEW_COOKIE["twoFactorAuth"]}

    async def connect(_api, **_kwargs):
        return IdleSocket()

    monkeypatch.setattr(VRChatAPI, "get_current_user", current_user)
    monkeypatch.setattr(VRChatAPI, "verify2_fa", verify)
    monkeypatch.setattr(VRChatAPI, "ws_connect", connect)

    # The pre-existing v1.0.5-style config and cookie are still accepted without
    # a migration, preserving its stable account/device/entity identifiers.
    old_runtime = None
    if upgrade:
        assert await vrchat.async_setup_entry(hass, entry)
        old_runtime = entry.runtime_data
        assert old_runtime.available
        assert old_runtime.api.cookie == OLD_COOKIE
        old_entity_id = VRChatUserStatusDescriptionSensor(old_runtime.current_user).unique_id
        assert jar == OLD_COOKIE

    flow = config_flow.VRChatConfigFlow()
    flow.context = {"entry_id": entry.entry_id} if upgrade else {}
    flow.hass = hass
    monkeypatch.setattr(flow, "async_set_unique_id", AsyncMock())
    monkeypatch.setattr(flow, "_abort_if_unique_id_configured", MagicMock())
    monkeypatch.setattr(flow, "_abort_if_unique_id_mismatch", MagicMock())

    def save_config(*args, data, **_kwargs):
        entry.data = data
        return {"type": "fixture-result"}

    monkeypatch.setattr(flow, "async_create_entry", save_config)
    monkeypatch.setattr(flow, "async_update_reload_and_abort", save_config)
    submit = {
        "username": CONFIG["username"],
        "options": {"2fa_code_entity": CONFIG["2fa_code_entity"]},
    }
    if not upgrade:
        submit["password"] = CONFIG["password"]
        submit["options"]["proxy"] = CONFIG["proxy"]
    try:
        assert await flow.async_step_login(submit) == {"type": "fixture-result"}
        assert entry.data == CONFIG
        assert jar == NEW_COOKIE
        assert initial_data[ACCOUNT["id"]] == ACCOUNT
        if old_runtime is not None:
            assert old_runtime.client.closed
        assert await vrchat.async_setup_entry(hass, entry)
        runtime = entry.runtime_data
        assert runtime.available
        assert runtime.api.cookie == NEW_COOKIE
        assert runtime.current_user_data == ACCOUNT
        new_entity_id = VRChatUserStatusDescriptionSensor(runtime.current_user).unique_id
        assert new_entity_id == f"vrchat.statusDescription.{ACCOUNT['id']}:{ACCOUNT['id']}"
        if upgrade:
            assert old_entity_id == new_entity_id
        assert jar == NEW_COOKIE
        assert await vrchat.async_unload_entry(hass, entry)
        assert runtime.client.closed
        assert not runtime.available
    finally:
        await flow.close_api()
        if getattr(entry, "runtime_data", None):
            await entry.runtime_data.close()
    assert checks == ([OLD_COOKIE, {}, {"auth": NEW_COOKIE["auth"], "twoFactorAuth": NEW_COOKIE["twoFactorAuth"]}] if upgrade else [{}, NEW_COOKIE])
