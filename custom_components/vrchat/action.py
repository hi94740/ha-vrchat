"""Actions for the VRChat integration."""

from abc import ABC, abstractmethod
from collections.abc import Coroutine, Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState

from homeassistant.core import (
    EntityServiceResponse,
    HassJobType,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.typing import VolSchemaType
from vrchatapi import UpdateUserRequest

from .api_errors import API_ERRORS, is_auth_error, status_code
from .const import DOMAIN, VRCHAT_USER_STATUS_OPTIONS, vrchat_api_status
from .coordinator import VRChatConfigEntry


class VRChatAction(ABC):
    """ABC for VRChat actions."""

    service: str
    schema: VolSchemaType | None = None
    supports_response: SupportsResponse = SupportsResponse.NONE
    job_type: HassJobType | None = None
    description_placeholders: Mapping[str, str] | None = None

    @classmethod
    @callback
    @abstractmethod
    def service_func(
        cls, call: ServiceCall
    ) -> (
        ServiceResponse
        | Coroutine[Any, Any, ServiceResponse | EntityServiceResponse]
        | EntityServiceResponse
    ):
        """Action function."""

    def __init_subclass__(cls):
        """Add action to list."""
        actions.append(cls)


actions: list[VRChatAction] = []


class VRChatUpdateUserStatusAction(VRChatAction):
    """VRChat update user status action."""

    service = "update_user_status"
    schema = vol.Schema({
        vol.Required("config_entry_id"): vol.All(str, vol.Length(min=1)),
        vol.Optional("status"): vol.In([*VRCHAT_USER_STATUS_OPTIONS, "join me", "ask me"]),
        vol.Optional("status_description"): vol.All(str, vol.Length(max=32)),
    })

    @classmethod
    @callback
    async def service_func(cls, call):
        """Action."""
        data = call.data
        entry: VRChatConfigEntry | None = call.hass.config_entries.async_get_entry(
            data["config_entry_id"]
        )
        if entry is None or entry.domain != DOMAIN:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_account",
            )
        if (
            entry.state is not ConfigEntryState.LOADED
            or getattr(entry, "runtime_data", None) is None
            or not entry.runtime_data.auto_restart
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="account_not_loaded",
            )
        try:
            await entry.runtime_data.current_user.update_user(
                UpdateUserRequest(
                    status=vrchat_api_status(data.get("status")),
                    status_description=data.get("status_description"),
                )
            )
        except API_ERRORS as error:
            if status_code(error) == 429:
                key = "status_update_rate_limited"
            elif is_auth_error(error):
                key = "status_update_auth_failed"
            else:
                key = "status_update_failed"
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key=key,
            ) from None
