"""Regression coverage for the custom integration's HA adapter."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from vrchatapi.highlevel import VRChatAccount, VRChatUser
from vrchatapi.websocket import VRChatEvent

from custom_components.vrchat import coordinator as coordinator_module
from custom_components.vrchat.config_flow import VRChatConfigFlow
from custom_components.vrchat.const import CONF_2FA_CODE_ENTITY, USER_AGENT
from custom_components.vrchat.coordinator import (
    VRChatAccountDataCoordinator,
    VRChatUserDataCoordinator,
    VRChatUserDataEntity,
)
from custom_components.vrchat.image import (
    VRChatUserCurrentAvatarImage,
    VRChatUserLocationImage,
)
from custom_components.vrchat.sensor import (
    VRChatUserLocationSensor,
    VRChatUserStateSensor,
    VRChatUserStatusDescriptionSensor,
)


def make_user(data: dict, *, world: object = None) -> VRChatUserDataCoordinator:
    """Create an adapter around a high-level user without starting HA."""
    entry = SimpleNamespace(unique_id="self", entry_id="entry")
    registry = SimpleNamespace(
        async_get_device_by_identifier=MagicMock(
            return_value=SimpleNamespace(id="device")
        )
    )
    account = cast(
        VRChatAccountDataCoordinator,
        SimpleNamespace(
            config_entry=entry,
            current_user_data={"id": "self"},
            device_registry=registry,
            hass=SimpleNamespace(),
        ),
    )
    sdk_user = cast(
        VRChatUser,
        SimpleNamespace(
            id=data["id"],
            data=data,
            world=world,
            destination_world=None,
        ),
    )
    return VRChatUserDataCoordinator(account, sdk_user)


def test_device_info_does_not_write_bio_as_model() -> None:
    """Bio stays profile data and is not added to HA device model."""
    user = make_user({"id": "self", "displayName": "Self", "bio": "Profile"})

    assert user.device_info["name"] == "Self"
    assert "model" not in user.device_info


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        pytest.param(
            {
                "id": "friend",
                "status": "active",
                "iconUrl": "icon.png",
                "userIcon": "user.png",
            },
            "icon.png",
            id="icon-url",
        ),
        pytest.param(
            {"id": "friend", "status": "active", "iconUrl": "", "userIcon": "user.png"},
            "user.png",
            id="empty-icon-falls-back",
        ),
        pytest.param(
            {"id": "friend", "status": "active", "currentAvatarImageUrl": "avatar.png"},
            "avatar.png",
            id="avatar-fallback",
        ),
    ],
)
def test_state_sensor_picture_fallback(data: dict, expected: str) -> None:
    """The state sensor uses the best available user picture URL."""
    assert VRChatUserStateSensor(make_user(data)).entity_picture == expected


@pytest.mark.parametrize(
    ("entity_type", "legacy_key", "translation_key"),
    [
        (VRChatUserCurrentAvatarImage, "currentAvatarImage", "current_avatar_image"),
        (VRChatUserLocationImage, "locationImage", "location_image"),
        (VRChatUserStatusDescriptionSensor, "statusDescription", "status_description"),
    ],
)
def test_translation_keys_preserve_unique_ids(
    entity_type: type[VRChatUserDataEntity], legacy_key: str, translation_key: str
) -> None:
    """Use valid translation keys without changing an existing registry ID."""
    entity = object.__new__(entity_type)
    entity.user = make_user({"id": "friend"})
    identifier = next(iter(entity.device_info["identifiers"]))[1]

    assert entity.translation_key == translation_key
    assert entity.unique_id == f"vrchat.{legacy_key}.{identifier}"


def test_avatar_image_picture_uses_thumbnail_then_full_image() -> None:
    """The avatar image entity falls back when no thumbnail is available."""
    user = make_user({"id": "friend", "currentAvatarImageUrl": "full.png"})
    image = object.__new__(VRChatUserCurrentAvatarImage)
    image.user = user

    assert image.entity_picture == "full.png"

    user.user.data = {
        "id": "friend",
        "currentAvatarThumbnailImageUrl": "thumb.png",
        "currentAvatarImageUrl": "full.png",
    }
    assert image.entity_picture == "thumb.png"


@pytest.mark.asyncio
async def test_avatar_image_clears_cache_when_url_disappears() -> None:
    """A removed URL cannot serve old bytes, even if it later returns."""
    image = object.__new__(VRChatUserCurrentAvatarImage)
    image.user = SimpleNamespace(data={"currentAvatarImageUrl": "old.png"})
    image._attr_image_url = "old.png"
    image._cached_image = SimpleNamespace(content=b"old")

    image.user.data = {}
    assert await image.async_image() is None
    assert image.image_last_updated is None
    assert image._cached_image is None

    image.user.data = {"currentAvatarImageUrl": "old.png"}
    image._async_load_image_from_url = AsyncMock(
        return_value=SimpleNamespace(content=b"fresh", content_type="image/png")
    )
    assert await image.async_image() == b"fresh"
    image._async_load_image_from_url.assert_awaited_once_with("old.png")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("step", "form_data"),
    [
        pytest.param(
            "async_step_login",
            {"username": "user@example.com", "password": "secret"},
            id="password",
        ),
        pytest.param("async_step_enter_cookies", {"auth": "token"}, id="cookies"),
    ],
)
async def test_config_flow_uses_ha_user_agent(
    monkeypatch: pytest.MonkeyPatch, step: str, form_data: dict[str, str]
) -> None:
    """Both authentication methods keep the integration's request identity."""
    flow = VRChatConfigFlow()
    monkeypatch.setattr(flow, "authenticate", AsyncMock(return_value={}))

    await getattr(flow, step)(form_data)

    assert flow.api.api_client.user_agent == USER_AGENT
    await flow.close_api()


def test_unnamed_world_location_uses_world_id() -> None:
    """An explicit empty world name displays its ID."""
    user = make_user(
        {
            "id": "friend",
            "status": "active",
            "location": "wrld_test:instance",
            "worldId": "wrld_test",
        },
        world=SimpleNamespace(data={"name": ""}),
    )

    assert VRChatUserLocationSensor(user).native_value == "wrld_test"


def test_location_preserves_resolved_name_while_world_metadata_is_missing() -> None:
    """Missing metadata does not replace a resolved location with its ID."""
    user = make_user(
        {
            "id": "friend",
            "status": "active",
            "location": "wrld_test:instance",
            "worldId": "wrld_test",
        }
    )
    sensor = VRChatUserLocationSensor(user)
    sensor._attr_native_value = "Resolved world"

    assert sensor.native_value == "Resolved world"


def test_pipeline_event_keeps_ha_event_payload() -> None:
    """The account callback retains the custom integration event contract."""
    coordinator = object.__new__(VRChatAccountDataCoordinator)
    fired = []
    coordinator.config_entry = SimpleNamespace(unique_id="self", entry_id="entry")
    coordinator.hass = SimpleNamespace(
        bus=SimpleNamespace(
            async_fire=lambda event_type, data: fired.append((event_type, data))
        )
    )
    user = make_user({"id": "friend", "displayName": "Friend"})
    coordinator.users = {"friend": user}
    content = {"userId": "friend", "travelingToWorldId": "wrld_test"}
    event = VRChatEvent(
        "friend-online", content, raw=json.dumps({"type": "friend-online"})
    )

    coordinator._pipeline_event(event, {"id": "friend", "displayName": "Old"})

    event_type, data = fired[0]
    assert event_type == "vrchat_event"
    assert data["account_id"] == "self"
    assert data["config_entry_id"] == "entry"
    assert data["device_id"] == "device"
    assert data["old_user"]["displayName"] == "Old"
    assert data["content"]["travelingToWorldId"] == "wrld_test"


def make_reauth_coordinator() -> tuple[VRChatAccountDataCoordinator, MagicMock]:
    """Build a coordinator with a running account and a replacement API."""
    replacement_api = MagicMock(close=AsyncMock())
    old_api = MagicMock()
    old_api.copy.return_value = replacement_api
    old_client = MagicMock(api=old_api, close=AsyncMock())
    coordinator = object.__new__(VRChatAccountDataCoordinator)
    coordinator.client = old_client
    coordinator.config_entry = SimpleNamespace(
        unique_id="self",
        entry_id="entry",
        data={CONF_2FA_CODE_ENTITY: "sensor.code"},
        async_start_reauth=MagicMock(),
    )
    coordinator.hass = SimpleNamespace(
        states=SimpleNamespace(get=lambda _: SimpleNamespace(state="123456")),
        config_entries=SimpleNamespace(async_schedule_reload=MagicMock()),
    )
    coordinator.device_registry = SimpleNamespace(
        async_get_device_by_identifier=MagicMock(return_value=None)
    )
    coordinator.entity_platforms = {}
    coordinator.discovery_paused = False
    coordinator._membership_lock = asyncio.Lock()
    coordinator.users = {}
    coordinator.auto_restart = True
    coordinator._auth_task = None
    coordinator._cookie_save_tasks = set()
    coordinator._close_task = None
    return coordinator, replacement_api


@pytest.mark.asyncio
async def test_failed_reauthentication_keeps_existing_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A partially populated replacement must not replace an HA adapter."""
    coordinator, replacement_api = make_reauth_coordinator()
    existing = make_user({"id": "friend", "displayName": "Old"})
    coordinator.users["friend"] = existing
    old_user = existing.user
    monkeypatch.setattr(coordinator_module, "RESTART_DUE_TO_AUTH_ERROR_BACKOFFS", [0])
    monkeypatch.setattr(
        coordinator, "_authenticate_api", AsyncMock(return_value={"id": "self"})
    )

    async def fail_after_user(self: VRChatAccount, initial: dict) -> None:
        await self.async_set_user({"id": "friend", "displayName": "Replacement"})
        raise RuntimeError("friend fetch failed")

    monkeypatch.setattr(VRChatAccount, "start", fail_after_user)

    await coordinator._reauthenticate()

    assert coordinator.users["friend"] is existing
    assert existing.user is old_user
    assert coordinator.client.api is not replacement_api
    replacement_api.close.assert_awaited_once()
    coordinator.config_entry.async_start_reauth.assert_not_called()
    coordinator.hass.config_entries.async_schedule_reload.assert_called_once_with("entry")


@pytest.mark.asyncio
async def test_successful_reauthentication_commits_users_after_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HA adapters switch only after the replacement has fully started."""
    coordinator, _ = make_reauth_coordinator()
    old_user = cast(
        VRChatUser,
        SimpleNamespace(id="friend", data={"id": "friend", "displayName": "Old"}),
    )
    existing = VRChatUserDataCoordinator(coordinator, old_user)
    coordinator.users["friend"] = existing
    monkeypatch.setattr(coordinator_module, "RESTART_DUE_TO_AUTH_ERROR_BACKOFFS", [0])
    monkeypatch.setattr(
        coordinator, "_authenticate_api", AsyncMock(return_value={"id": "self"})
    )

    async def start_with_user(self: VRChatAccount, initial: dict) -> None:
        self.current_user_data = initial
        await self.async_set_user({"id": "friend", "displayName": "Replacement"})
        assert existing.user is old_user
        self.available = True

    monkeypatch.setattr(VRChatAccount, "start", start_with_user)

    await coordinator._reauthenticate()

    assert coordinator.users["friend"] is existing
    assert existing.user.data["displayName"] == "Replacement"
    assert coordinator.client.users["friend"] is existing.user


@pytest.mark.asyncio
async def test_cancelled_reauthentication_closes_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unloading during authentication closes the pending API."""
    coordinator, replacement_api = make_reauth_coordinator()
    started = asyncio.Event()

    async def authenticate(_api: object) -> dict:
        started.set()
        await asyncio.Event().wait()
        return {"id": "self"}

    monkeypatch.setattr(coordinator, "_authenticate_api", authenticate)
    coordinator._auth_task = asyncio.create_task(coordinator._reauthenticate())
    await started.wait()

    await coordinator.close()

    replacement_api.close.assert_awaited_once()
    coordinator.client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_location_wait_uses_sdk_shared_fetch() -> None:
    """Wait via the SDK rather than awaiting the cache-owned task directly."""
    world = SimpleNamespace(data=None, task=object(), get_data=AsyncMock())
    user = make_user({"id": "friend"}, world=world)
    await VRChatUserLocationSensor(user).async_update()

    world.get_data.assert_awaited_once_with()


@pytest.mark.parametrize("location", ["private", "offline"])
def test_special_location_hides_stale_world(location: str) -> None:
    """An explicit state wins over stale world and destination fields."""
    from custom_components.vrchat.image import VRChatUserLocationImage

    world = SimpleNamespace(
        data={"name": "Old map", "thumbnailImageUrl": "old.png", "imageUrl": "map.png"}
    )
    user = make_user(
        {"id": "friend", "status": "offline", "location": location}, world=world
    )
    user.user.destination_world = world
    sensor = VRChatUserLocationSensor(user)
    image = object.__new__(VRChatUserLocationImage)
    image.user = user

    assert sensor.native_value == location
    assert sensor.entity_picture is None
    assert "name" not in sensor.extra_state_attributes
    assert image.entity_picture is None
    assert image.image_url is None


def test_nullable_presence_and_explicit_clear() -> None:
    """A null presence is safe and an explicit clear still wins."""
    from custom_components.vrchat.sensor import VRChatUserStatusDescriptionSensor

    extract = VRChatUserStatusDescriptionSensor.get_raw_state_from_user_data
    assert extract({"presence": None}) is None
    assert (
        extract({"statusDescription": "", "presence": {"statusDescription": "stale"}})
        == ""
    )


def test_normalized_status_is_a_supported_ha_enum() -> None:
    """Normalize legacy separators without changing free-form descriptions."""
    from custom_components.vrchat.sensor import VRChatUserStatusSensor

    state = VRChatUserStatusSensor.get_state_from_user_data
    assert state({"status": "join_me"}) == "join_me"
    assert state({"status": "join me"}) == "join_me"
    assert state({"status": "ask me"}) == "ask_me"
    assert state({"status": "future_state"}) is None


@pytest.mark.asyncio
async def test_cancelled_config_flow_closes_temporary_client() -> None:
    """Cancelling a flow disposes the local client without a server logout."""
    flow = VRChatConfigFlow()
    flow._api = api = SimpleNamespace(close=AsyncMock())
    tasks = []
    flow.hass = SimpleNamespace(
        async_create_task=lambda coro: tasks.append(asyncio.create_task(coro))
    )

    flow.async_remove()
    await asyncio.gather(*tasks)

    api.close.assert_awaited_once_with()
    assert flow.api is None


async def test_location_only_friend_online_does_not_report_stale_offline():
    """An online event gives location, not a replacement profile status."""
    from custom_components.vrchat.binary_sensor import VRChatUserIsInGameBinarySensor

    api = MagicMock(get_world=AsyncMock(), close=AsyncMock())
    account = VRChatAccount(api, "self")
    try:
        account.worlds.get("wrld_test", {"id": "wrld_test", "name": "World"})
        friend = account.set_user(
            {
                "id": "friend",
                "displayName": "Friend",
                "status": "offline",
                "location": "offline",
            }
        )
        await account.handle_event(
            VRChatEvent(
                "friend-online", {"userId": "friend", "location": "wrld_test:42"}
            )
        )
        assert (
            VRChatUserIsInGameBinarySensor.get_state_from_user_data(friend.data) is True
        )
        assert VRChatUserStateSensor.get_state_from_user_data(friend.data) is None
        assert (
            VRChatUserLocationSensor(
                make_user(friend.data, world=friend.world)
            ).native_value
            == "World"
        )
        await account.handle_event(
            VRChatEvent(
                "user-update", {"userId": "friend", "user": {"status": "ask me"}}
            )
        )
        assert VRChatUserStateSensor.get_state_from_user_data(friend.data) == "ask_me"
        assert friend.data["location"] == "wrld_test:42"
    finally:
        await account.close()


PRIVATE_PROFILE_FIELDS = {
    "authToken": "synthetic-token",
    "obfuscatedEmail": "synthetic-email",
    "obfuscatedPendingEmail": "synthetic-pending-email",
    "steamId": "synthetic-steam",
    "oculusId": "synthetic-oculus",
    "picoId": "synthetic-pico",
    "googleId": "synthetic-google",
    "appleId": "synthetic-apple",
    "discordId": "synthetic-discord",
    "discordDetails": {"synthetic": "account"},
    "friends": ["synthetic-friend"],
    "onlineFriends": ["synthetic-online-friend"],
    "presence": {"synthetic": "presence"},
    "location": "synthetic-private-location",
    "futureNewSDKField": ["synthetic-new"],
    "bio": {"synthetic": "not a string"},
}


@pytest.mark.parametrize("user_id", ["self", "friend"])
def test_ha_state_exposes_only_public_profile_fields(user_id: str) -> None:
    """State snapshots omit private data without changing the internal profile."""
    profile = {
        "id": user_id,
        "displayName": "Example",
        "status": "active",
        **PRIVATE_PROFILE_FIELDS,
    }
    user = make_user(profile)
    assert VRChatUserStateSensor(user).extra_state_attributes == {
        "id": user_id,
        "displayName": "Example",
        "status": "active",
        "friend_of": "self",
    }
    assert user.data["authToken"] == "synthetic-token"


def test_pipeline_user_update_projects_current_and_previous_profiles() -> None:
    """No private status attributes are forwarded or persisted on the HA bus."""
    coordinator = object.__new__(VRChatAccountDataCoordinator)
    coordinator.config_entry = SimpleNamespace(unique_id="self", entry_id="entry")
    fire = MagicMock()
    coordinator.hass = SimpleNamespace(bus=SimpleNamespace(async_fire=fire))
    coordinator.users = {"self": make_user({"id": "self"})}
    current = {"id": "self", "displayName": "New", **PRIVATE_PROFILE_FIELDS}
    previous = {"id": "self", "displayName": "Old", **PRIVATE_PROFILE_FIELDS}
    content = {"userId": "self", "user": current, **PRIVATE_PROFILE_FIELDS}
    raw = json.dumps({"type": "user-update", "content": json.dumps(content)})
    coordinator._pipeline_event(VRChatEvent("user-update", content, raw=raw), previous)

    event_type, data = fire.call_args.args
    assert event_type == "vrchat_event"
    assert data == {
        "type": "user-update",
        "content": {"userId": "self", "user": {"id": "self", "displayName": "New"}},
        "old_user": {"id": "self", "displayName": "Old", "friend_of": "self"},
        "account_id": "self",
        "config_entry_id": "entry",
        "device_id": "device",
    }
    assert current["authToken"] == previous["authToken"] == "synthetic-token"
