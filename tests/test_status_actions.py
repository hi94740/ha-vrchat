"""Protect status-update payloads when upgrading the generated SDK."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from vrchatapi import ApiClient

from custom_components.vrchat.action import VRChatUpdateUserStatusAction


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"status": "active"}, {"status": "active"}),
        ({"status_description": "Hello"}, {"statusDescription": "Hello"}),
        (
            {"status": "busy", "status_description": "Working"},
            {"status": "busy", "statusDescription": "Working"},
        ),
        ({"status_description": " "}, {"statusDescription": " "}),
        ({}, {}),
    ],
)
async def test_status_action_sends_only_requested_fields(
    fields: dict[str, str], expected: dict[str, str]
) -> None:
    """A description-only update must not send the SDK's default offline status."""
    update_user = AsyncMock()
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(
            current_user=SimpleNamespace(update_user=update_user)
        )
    )
    call = SimpleNamespace(
        data={"config_entry_id": "entry", **fields},
        hass=SimpleNamespace(
            config_entries=SimpleNamespace(async_get_known_entry=lambda _: entry)
        ),
    )

    await VRChatUpdateUserStatusAction.service_func(call)

    update_user.assert_awaited_once()
    request = update_user.await_args.args[0]
    async with ApiClient() as client:
        assert client.sanitize_for_serialization(request) == expected
