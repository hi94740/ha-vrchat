"""The VRChat integration."""

import logging

from homeassistant.const import CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.typing import ConfigType
from vrchatapi.highlevel import VRChatAPI

from .action import actions
from .const import DOMAIN, USER_AGENT
from .coordinator import VRChatAccountDataCoordinator, VRChatConfigEntry
from .store import VRChatAuthCookieStore, get_vrchat_auth_cookie_store

_LOGGER = logging.getLogger(__name__)

_PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.IMAGE,
]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register actions."""
    for action in actions:
        hass.services.async_register(
            DOMAIN,
            action.service,
            action.service_func,
            action.schema,
            action.supports_response,
            action.job_type,
            description_placeholders=action.description_placeholders,
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: VRChatConfigEntry) -> bool:
    """Set up VRChat from a config entry."""

    entry.runtime_data = VRChatAccountDataCoordinator(hass, entry)
    try:
        await entry.runtime_data.async_start()
    except BaseException:
        await entry.runtime_data.close()
        raise

    await hass.config_entries.async_forward_entry_setups(entry, _PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: VRChatConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, _PLATFORMS):
        await entry.runtime_data.close()
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: VRChatConfigEntry) -> None:
    """Handle removal of an entry."""
    unique_id = entry.unique_id
    if unique_id is None:
        return
    cookie_store = get_vrchat_auth_cookie_store(hass, unique_id)
    if CONF_PASSWORD in entry.data:
        try:
            async with VRChatAPI(
                entry.data,
                await cookie_store.async_load(),
                user_agent=USER_AGENT,
            ) as api:
                await api.logout()
        except Exception:
            _LOGGER.exception("Error logging out.")
    if removed_cookie_store := VRChatAuthCookieStore.pop(unique_id, None):
        await removed_cookie_store.async_remove()
