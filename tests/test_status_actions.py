"""Protect status-update payloads when upgrading the generated SDK."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.config_entries import ConfigEntryState
import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from vrchatapi.exceptions import ApiException
from vrchatapi import ApiClient

from custom_components.vrchat.action import VRChatUpdateUserStatusAction
from custom_components.vrchat.select import VRChatUserStatusSelect


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"status": "active"}, {"status": "active"}),
        ({"status": "join_me"}, {"status": "join me"}),
        ({"status": "ask_me"}, {"status": "ask me"}),
        ({"status": "join me"}, {"status": "join me"}),
        ({"status": "ask me"}, {"status": "ask me"}),
        ({"status_description": "Hello"}, {"statusDescription": "Hello"}),
        (
            {"status": "busy", "status_description": "Working"},
            {"status": "busy", "statusDescription": "Working"},
        ),
        ({"status_description": " "}, {"statusDescription": " "}),
        ({"status": "offline"}, {"status": "offline"}),
        ({"status_description": "喵" * 32}, {"statusDescription": "喵" * 32}),
        ({}, {}),
    ],
)
async def test_status_action_sends_only_requested_fields(
    fields: dict[str, str], expected: dict[str, str]
) -> None:
    """A description-only update must not send the SDK's default offline status."""
    update_user = AsyncMock()
    entry = SimpleNamespace(
        domain="vrchat",
        state=ConfigEntryState.LOADED,
        runtime_data=SimpleNamespace(
            auto_restart=True,
            current_user=SimpleNamespace(update_user=update_user)
        )
    )
    call = SimpleNamespace(
        data=VRChatUpdateUserStatusAction.schema({"config_entry_id": "entry", **fields}),
        hass=SimpleNamespace(
            config_entries=SimpleNamespace(async_get_entry=lambda _: entry)
        ),
    )

    await VRChatUpdateUserStatusAction.service_func(call)

    update_user.assert_awaited_once()
    request = update_user.await_args.args[0]
    async with ApiClient() as client:
        assert client.sanitize_for_serialization(request) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("option", "wire"), [("join_me", "join me"), ("ask_me", "ask me")]
)
async def test_status_select_translates_api_values(option: str, wire: str) -> None:
    """Selecting a localized option must send the expected VRChat value."""
    select = object.__new__(VRChatUserStatusSelect)
    select.user = SimpleNamespace(update_user=AsyncMock())

    assert option in select.entity_description.options
    await select.async_select_option(option)

    async with ApiClient() as client:
        assert client.sanitize_for_serialization(
            select.user.update_user.await_args.args[0]
        ) == {"status": wire}

@pytest.mark.parametrize("fields", [
    {},
    {"config_entry_id": ""},
    {"config_entry_id": 123},
    {"status": "active"},
    {"config_entry_id": "entry", "status": "bad"},
    {"config_entry_id": "entry", "status": 123},
    {"config_entry_id": "entry", "status_description": 123},
    {"config_entry_id": "entry", "status_description": "a" * 33},
    {"config_entry_id": "entry", "status_description": None},
    {"config_entry_id": "entry", "unexpected": "fixture"},
])
def test_status_action_schema_rejects_malformed_data(fields):
    with pytest.raises(vol.Invalid):
        VRChatUpdateUserStatusAction.schema(fields)


@pytest.mark.parametrize("entry,key", [
    (None, "invalid_account"),
    (SimpleNamespace(domain="other"), "invalid_account"),
    (SimpleNamespace(domain="vrchat", state=ConfigEntryState.NOT_LOADED), "account_not_loaded"),
    (SimpleNamespace(domain="vrchat", state=ConfigEntryState.LOADED), "account_not_loaded"),
    (SimpleNamespace(domain="vrchat", state=ConfigEntryState.LOADED,
                     runtime_data=SimpleNamespace(auto_restart=False)), "account_not_loaded"),
])
async def test_status_action_validates_account_before_update(entry, key):
    call = SimpleNamespace(
        data={"config_entry_id":"entry", "status":"active"},
        hass=SimpleNamespace(config_entries=SimpleNamespace(async_get_entry=lambda _: entry)),
    )
    with pytest.raises(ServiceValidationError) as exc:
        await VRChatUpdateUserStatusAction.service_func(call)
    assert exc.value.translation_key == key


@pytest.mark.parametrize("status,key", [
    (429, "status_update_rate_limited"),
    (401, "status_update_auth_failed"),
    (503, "status_update_failed"),
])
async def test_status_action_translates_remote_failure(status, key):
    import traceback

    token = "fixture-fake-cookie"
    entry = SimpleNamespace(
        domain="vrchat",
        state=ConfigEntryState.LOADED,
        runtime_data=SimpleNamespace(
            auto_restart=True,
            current_user=SimpleNamespace(
                update_user=AsyncMock(side_effect=ApiException(status=status, reason=token))
            ),
        ),
    )
    call = SimpleNamespace(
        data={"config_entry_id":"entry", "status":"active"},
        hass=SimpleNamespace(config_entries=SimpleNamespace(async_get_entry=lambda _: entry)),
    )
    with pytest.raises(HomeAssistantError) as exc:
        await VRChatUpdateUserStatusAction.service_func(call)
    assert exc.value.translation_key == key
    assert token not in "".join(traceback.format_exception(exc.value))


async def test_registered_service_validates_and_routes_to_selected_account(tmp_path):
    """Use HA's actual service registry, including the registration schema."""
    from homeassistant.core import HomeAssistant

    from custom_components.vrchat import async_setup

    hass = HomeAssistant(str(tmp_path))
    updates = {"first": AsyncMock(), "second": AsyncMock()}
    entries = {
        entry_id: SimpleNamespace(
            domain="vrchat",
            state=ConfigEntryState.LOADED,
            runtime_data=SimpleNamespace(
                auto_restart=True,
                current_user=SimpleNamespace(update_user=update),
            ),
        )
        for entry_id, update in updates.items()
    }
    hass.config_entries = SimpleNamespace(async_get_entry=entries.get)
    try:
        assert await async_setup(hass, {})
        with pytest.raises((ServiceValidationError, vol.Invalid)):
            await hass.services.async_call(
                "vrchat", "update_user_status",
                {"config_entry_id": "first", "status_description": "a" * 33},
                blocking=True,
            )
        await hass.services.async_call(
            "vrchat", "update_user_status",
            {"config_entry_id": "second", "status_description": " "},
            blocking=True,
        )
        updates["first"].assert_not_awaited()
        updates["second"].assert_awaited_once()
        async with ApiClient() as client:
            assert client.sanitize_for_serialization(
                updates["second"].await_args.args[0]
            ) == {"statusDescription": " "}
    finally:
        await hass.async_block_till_done()
        hass.import_executor.shutdown()
