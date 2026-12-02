"""Regression tests for the custom integration's multi-platform adapter."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from homeassistant.components.image import ImageEntity
from homeassistant.const import Platform
from vrchatapi.highlevel import VRChatAPI

from custom_components import vrchat
from custom_components.vrchat.coordinator import VRChatAccountDataCoordinator
from custom_components.vrchat.sensor import VRChatUserStatusSensor

SELF = {"id": "usr_self", "displayName": "Own Account"}
FRIEND = {"id": "usr_friend", "displayName": "Friend", "status": "active"}


def fixture(monkeypatch):
    """Create a coordinator with real SDK membership and fake HA interfaces."""
    from custom_components.vrchat import coordinator

    monkeypatch.setattr(ImageEntity, "__init__", lambda *_: None)

    store = SimpleNamespace(async_save=AsyncMock())
    registry = SimpleNamespace(
        async_get_device_by_identifier=MagicMock(return_value=None),
        async_remove_device=MagicMock(),
        async_update_device=MagicMock(),
        async_get_or_create=MagicMock(),
    )
    monkeypatch.setattr(coordinator.dr, "async_get", lambda _: registry)
    monkeypatch.setattr(coordinator, "get_vrchat_auth_cookie_store", lambda *_: store)
    entry = SimpleNamespace(
        unique_id=SELF["id"],
        entry_id="entry",
        data={},
        async_create_task=lambda _hass, coro, *_args, **kwargs: asyncio.create_task(
            coro
        ),
    )
    runtime = VRChatAccountDataCoordinator(SimpleNamespace(), entry)
    runtime.client = runtime._new_client(VRChatAPI({}))
    runtime.client.current_user_data = SELF
    return runtime, registry


async def test_transactional_readd_drains_all_pending_platforms(monkeypatch):
    runtime, registry = fixture(monkeypatch)
    friend_started = asyncio.Event()
    pending = set()
    retired = []

    async def register(platform, entities, **_kwargs):
        if entities[0].user.user.id != FRIEND["id"]:
            return
        pending.add(platform)
        if len(pending) == 2:
            friend_started.set()
        try:
            await asyncio.Future()
        finally:
            pending.discard(platform)
            retired.append(platform)

    def platform(name):
        return SimpleNamespace(
            entities={},
            async_add_entities=lambda *args, **kwargs: register(name, *args, **kwargs),
        )

    runtime.entity_platforms = {
        Platform.SENSOR: platform(Platform.SENSOR),
        Platform.IMAGE: platform(Platform.IMAGE),
    }

    def get_device(identifier, _entry):
        if identifier[1].endswith(FRIEND["id"]):
            return SimpleNamespace(id="friend-device", name=FRIEND["displayName"])
        return None

    def remove_device(device_id):
        assert device_id == "friend-device"
        assert not pending
        assert FRIEND["id"] in runtime.client.users

    registry.async_get_device_by_identifier.side_effect = get_device
    registry.async_remove_device.side_effect = remove_device
    try:
        first = await runtime.client.async_set_user(FRIEND)
        old_adapter = runtime.users[FRIEND["id"]]
        await asyncio.wait_for(friend_started.wait(), 1)

        remove = runtime.client.request_remove_user(FRIEND["id"])
        readd = runtime.client.request_set_user(FRIEND)
        await asyncio.wait_for(remove, 1)
        second = await asyncio.wait_for(readd, 1)

        assert first is not second
        assert runtime.users[FRIEND["id"]] is not old_adapter
        assert set(retired) == {Platform.IMAGE, Platform.SENSOR}
        registry.async_remove_device.assert_called_once_with("friend-device")
        assert not old_adapter.registration_tasks
    finally:
        await runtime.close()


async def test_unload_waits_for_pending_registration(monkeypatch):
    runtime, _ = fixture(monkeypatch)
    started = asyncio.Event()
    settled = asyncio.Event()

    async def register(*_args, **_kwargs):
        started.set()
        try:
            await asyncio.Future()
        finally:
            settled.set()

    runtime.entity_platforms[Platform.SENSOR] = SimpleNamespace(
        entities={}, async_add_entities=register
    )
    await runtime.client.async_set_user(FRIEND)
    await asyncio.wait_for(started.wait(), 1)

    async def unload(_entry, platforms):
        assert settled.is_set()
        assert Platform.IMAGE in platforms
        return True

    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_unload_platforms=unload)
    )
    assert await vrchat.async_unload_entry(hass, SimpleNamespace(runtime_data=runtime))
    assert runtime.client.closed
    assert not runtime.users[FRIEND["id"]].registration_tasks


async def test_push_preserves_identity_and_only_renames_changed_devices(monkeypatch):
    runtime, registry = fixture(monkeypatch)
    try:
        sdk_user = await runtime.client.async_set_user(FRIEND)
        user = runtime.users[FRIEND["id"]]
        registry.async_get_device_by_identifier.return_value = SimpleNamespace(
            id="friend-device", name="Friend", name_by_user="Custom"
        )
        entity = VRChatUserStatusSensor(user)
        assert entity.unique_id == "vrchat.status.usr_self:usr_friend"
        entity._vrchat_added = True
        entity.async_write_ha_state = MagicMock()
        user.added_entity_map[type(entity)] = entity

        runtime._user_updated(sdk_user, True)
        entity.async_write_ha_state.assert_not_called()
        registry.async_update_device.assert_not_called()

        runtime._user_updated(sdk_user, False)
        entity.async_write_ha_state.assert_called_once_with()
        registry.async_update_device.assert_not_called()

        await runtime.client.async_set_user({**FRIEND, "displayName": "New Name"})
        registry.async_update_device.assert_called_once_with(
            "friend-device", name="New Name"
        )
        assert entity.unique_id == "vrchat.status.usr_self:usr_friend"
    finally:
        await runtime.close()


async def test_friend_device_links_to_parent_without_touching_customizations(
    monkeypatch,
):
    runtime, registry = fixture(monkeypatch)
    try:
        await runtime.client.async_set_user(SELF)
        await runtime.client.async_set_user(FRIEND)
        registry.async_get_device_by_identifier.side_effect = (
            lambda identifier, _entry: (
                SimpleNamespace(id="parent", name="Own Account")
                if identifier[1] == "usr_self:usr_self"
                else SimpleNamespace(
                    id="child", via_device_id=None, name_by_user="Custom"
                )
            )
        )

        runtime.async_register_account_device()
        runtime.users[FRIEND["id"]].async_sync_device_parent()

        args = registry.async_get_or_create.call_args.kwargs
        assert args["identifiers"] == {("vrchat", "usr_self:usr_self")}
        registry.async_update_device.assert_called_once_with(
            "child", via_device_id="parent"
        )
    finally:
        await runtime.close()


async def test_setup_failure_and_ha_stop_close_account(monkeypatch):
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP

    runtime = SimpleNamespace(
        async_start=AsyncMock(),
        async_register_account_device=MagicMock(),
        close=AsyncMock(),
    )
    monkeypatch.setattr(vrchat, "VRChatAccountDataCoordinator", lambda *_: runtime)
    stop_unsubscribe = MagicMock()
    listen_once = MagicMock(return_value=stop_unsubscribe)
    forward = AsyncMock(side_effect=RuntimeError("platform forwarding failed"))
    hass = SimpleNamespace(
        bus=SimpleNamespace(async_listen_once=listen_once),
        config_entries=SimpleNamespace(async_forward_entry_setups=forward),
    )
    entry = SimpleNamespace(async_on_unload=MagicMock())

    import pytest

    with pytest.raises(RuntimeError, match="platform forwarding failed"):
        await vrchat.async_setup_entry(hass, entry)
    runtime.close.assert_awaited_once_with()
    stop_unsubscribe.assert_called_once_with()

    forward.side_effect = None
    runtime.close.reset_mock()
    assert await vrchat.async_setup_entry(hass, entry)
    event, stop_callback = listen_once.call_args.args
    assert event == EVENT_HOMEASSISTANT_STOP
    await stop_callback(None)
    runtime.close.assert_awaited_once_with()
