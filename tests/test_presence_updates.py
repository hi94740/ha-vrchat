"""Regression coverage for custom VRChat presence updates.

Run with the Home Assistant development environment and the custom integration
repository on PYTHONPATH.
"""

import asyncio
import json
from collections.abc import Coroutine, Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from vrchatapi import UpdateUserRequest

from custom_components.vrchat.coordinator import (
    VRChatAccountDataCoordinator,
    VRChatUserDataCoordinator,
)
from custom_components.vrchat.sensor import VRChatUserStateSensor


@pytest.fixture
def account() -> Iterator[VRChatAccountDataCoordinator]:
    """Use real coordinators without starting authentication or HA entities."""
    account = object.__new__(VRChatAccountDataCoordinator)
    account.current_user_data = {"id": "me"}
    account.users = {}
    account.config_entry = MagicMock(unique_id="me", entry_id="entry")
    account.hass = MagicMock()
    account.api = MagicMock()
    account.add_entities_callback_map = {}
    with patch.object(VRChatUserDataCoordinator, "device_entry", None):
        yield account


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_type", "extra", "expected_location"),
    [
        pytest.param("friend-add", {}, "private", id="fetch-missing-location"),
        pytest.param(
            "friend-online",
            {"location": "traveling"},
            "traveling",
            id="apply-outer-location",
        ),
    ],
)
async def test_new_friend_event(
    account: VRChatAccountDataCoordinator,
    event_type: str,
    extra: dict[str, str],
    expected_location: str,
) -> None:
    """Initial events retain fetched location and apply outer event fields."""
    account.api.get_user = AsyncMock(
        return_value={"id": "friend", "status": "active", "location": "private"}
    )
    tasks: list[asyncio.Task] = []

    def create_task(coro: Coroutine[None, None, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    with patch.object(account, "create_task", side_effect=create_task):
        account._handle_ws_message(
            {
                "type": event_type,
                "content": json.dumps(
                    {
                        "userId": "friend",
                        "user": {"id": "friend", "status": "active"},
                        **extra,
                    }
                ),
            }
        )
        await asyncio.gather(*tasks)
    user = account.users["friend"]
    assert user.data["location"] == expected_location
    assert VRChatUserStateSensor.get_state_from_user_data(user.data) == "active"
    account.api.get_user.assert_awaited_once_with("friend")


@pytest.mark.asyncio
@pytest.mark.parametrize("description", ["", "existing"])
async def test_update_description_preserves_presence(
    account: VRChatAccountDataCoordinator, description: str
) -> None:
    """An incomplete profile response cannot erase current game presence."""
    user = account.set_user(
        {
            "id": "me",
            "status": "active",
            "statusDescription": description,
            "presence": {"world": "private", "instance": "private"},
        }
    )
    with patch.object(
        account,
        "use_api",
        new=AsyncMock(
            return_value={"id": "me", "status": "active", "statusDescription": "new"}
        ),
    ):
        await user.update_user(UpdateUserRequest(status_description="new"))
    assert user.data["statusDescription"] == "new"
    assert user.data["location"] == "private"
    assert user.data["presence"]["world"] == "private"
    assert VRChatUserStateSensor.get_state_from_user_data(user.data) == "active"


@pytest.mark.asyncio
async def test_update_uses_latest_presence(
    account: VRChatAccountDataCoordinator,
) -> None:
    """Merge against data received while the REST request was pending."""
    user = account.set_user({"id": "me", "status": "active", "location": "offline"})
    started = asyncio.Event()
    finish = asyncio.Event()

    async def response(callback: object) -> dict[str, str]:
        started.set()
        await finish.wait()
        return {"id": "me", "statusDescription": "new"}

    with patch.object(account, "use_api", side_effect=response):
        task = asyncio.create_task(
            user.update_user(UpdateUserRequest(status_description="new"))
        )
        await started.wait()
        await user.async_handle_event(
            {
                "type": "user-location",
                "content": {
                    "userId": "me",
                    "user": {"id": "me", "status": "active"},
                    "location": "private",
                },
            }
        )
        finish.set()
        await task
    assert user.data["location"] == "private"
    assert user.data["statusDescription"] == "new"


def test_set_user_does_not_overwrite_existing_user(
    account: VRChatAccountDataCoordinator,
) -> None:
    """Concurrent initial fetches reuse the existing coordinator."""
    user = account.set_user({"id": "friend", "location": "private"})
    assert account.set_user({"id": "friend", "location": "offline"}, False) is user
    assert user.data["location"] == "private"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        pytest.param({"location": "offline"}, id="explicit-location"),
        pytest.param(
            {"presence": {"world": "offline", "instance": "offline"}},
            id="fresh-presence",
        ),
    ],
)
async def test_update_accepts_explicit_presence(
    account: VRChatAccountDataCoordinator, response: dict[str, str | dict[str, str]]
) -> None:
    """Explicit location updates replace previously derived location fields."""
    user = account.set_user({"id": "me", "status": "active", "location": "private"})
    with patch.object(account, "use_api", new=AsyncMock(return_value=response)):
        await user.update_user(UpdateUserRequest(status_description="new"))
    assert user.data["location"] == "offline"
    assert user.data["worldId"] == "offline"
    assert user.data["instanceId"] == "offline"
    assert (
        VRChatUserStateSensor.get_state_from_user_data(user.data)
        == "active on web or mobile"
    )
