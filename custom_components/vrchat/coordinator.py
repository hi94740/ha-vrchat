"""Adapt the VRChat high-level account to Home Assistant entities and devices."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping
from functools import cached_property, partial
from typing import Any, Final

import vrchatapi
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import EntityPlatform
from vrchatapi.highlevel import (
    AccountIdMismatch,
    TwoFactorAuthChallenge,
    TwoFactorAuthRequired,
    VRChatAccount,
    VRChatAPI,
    VRChatUser,
    VRChatWorldData,
)
from vrchatapi.highlevel.presence import (
    VRChatSpecialLocationString,
    process_vrchat_string,
)
from vrchatapi.highlevel.types import CurrentUser, HighLevelUserData, User
from vrchatapi.websocket import VRChatEvent, VRChatWebSocketError

from .api_errors import API_ERRORS, is_auth_error, retry_after, safe_failure_label
from .const import (
    CONF_2FA_CODE_ENTITY,
    DOMAIN,
    RESTART_DUE_TO_AUTH_ERROR_BACKOFFS,
    RETRY_DELAY_SECOND,
    USER_AGENT,
    VRCHAT_USER_PAGE_BASE_URL,
    WEBSOCKET_INACTIVE_TIMEOUT_SECOND,
)
from .public_profile import public_event_content, public_profile
from .store import InitialCurrentUserData, get_vrchat_auth_cookie_store
from .utils import async_finish_task, get_totp_code

_LOGGER = logging.getLogger(__name__)
EXCEPTION_MESSAGE_VRCHAT_WEBSOCKET_EVENT: Final = (
    "Error handling VRChat websocket message."
)
type VRChatConfigEntry = ConfigEntry[VRChatAccountDataCoordinator]


class VRChatAccountDataCoordinator:
    """Own the HA lifecycle and translate high-level account notifications."""

    def __init__(self, hass: HomeAssistant, entry: VRChatConfigEntry) -> None:
        self.hass = hass
        self.config_entry = entry
        self.device_registry = dr.async_get(hass)
        assert entry.unique_id is not None
        self.cookie_store = get_vrchat_auth_cookie_store(hass, entry.unique_id)
        self.client: VRChatAccount | None = None
        self.users: dict[str, VRChatUserDataCoordinator] = {}
        self.entity_platforms: dict[str, EntityPlatform] = {}
        self.discovery_paused = False
        self._membership_lock = asyncio.Lock()
        self.auto_restart = True
        self._auth_task: asyncio.Task[None] | None = None
        self._cookie_save_tasks: set[asyncio.Task[None]] = set()
        self._close_task: asyncio.Task[None] | None = None

    @property
    def api(self) -> VRChatAPI:
        """Return the current high-level API object."""
        assert self.client is not None
        return self.client.api

    @property
    def available(self) -> bool:
        """Return the account connection state."""
        return self.client is not None and self.client.available

    @property
    def current_user_data(self) -> CurrentUser:
        """Return the current account snapshot."""
        if self.client is not None:
            return self.client.current_user_data
        assert self.config_entry.unique_id is not None
        return InitialCurrentUserData[self.config_entry.unique_id]

    @cached_property
    def current_user(self) -> VRChatUserDataCoordinator:
        """Return the signed-in user's HA adapter."""
        assert self.config_entry.unique_id is not None
        return self.users[self.config_entry.unique_id]

    @property
    def username(self) -> str:
        """Return the signed-in user's name."""
        return self.current_user_data["username"]

    @property
    def code_entity_id(self) -> str | None:
        """Return the configured automatic TOTP entity ID."""
        return self.config_entry.data.get(CONF_2FA_CODE_ENTITY)

    @property
    def code_entity(self):
        """Return the configured automatic TOTP entity."""
        return (
            self.hass.states.get(self.code_entity_id)
            if self.code_entity_id is not None
            else None
        )

    async def _save_cookie(self, api: VRChatAPI) -> None:
        if not self.auto_restart:
            return
        # A cancelled API request must not leave an untracked disk write behind.
        task = asyncio.create_task(self.cookie_store.async_save(api.cookie))
        self._cookie_save_tasks.add(task)
        task.add_done_callback(self._cookie_save_tasks.discard)
        await async_finish_task(task)

    async def _authenticate_api(self, api: VRChatAPI) -> CurrentUser:
        try:
            return await api.get_current_user()
        except TwoFactorAuthRequired as error:
            if (
                error.challenge is not TwoFactorAuthChallenge.TOTP
                or self.code_entity_id is None
            ):
                raise
        if (code := get_totp_code(self.hass, self.code_entity_id)) is None:
            raise VRChatAutomaticCodeNotReady(self.config_entry, self.code_entity_id)
        # Do not retain the challenge response (which can issue cookies) in
        # the exception context of verification or the subsequent user request.
        try:
            await api.verify2_fa(code)
        except vrchatapi.exceptions.ApiException as auth_error:
            if auth_error.status in (400, 401, 403, 422):
                raise VRChatAccountAuthFailed(
                    self.config_entry,
                    translation_key="auto_2fa_auth_failed",
                    translation_placeholders={
                        "totp_code_entity": self.code_entity_id or ""
                    },
                ) from None
            raise
        return await api.get_current_user()

    def _new_client(self, api: VRChatAPI, *, notify: bool = True) -> VRChatAccount:
        assert self.config_entry.unique_id is not None

        async def before_user_remove(user_id: str) -> None:
            await self._async_prepare_user_removal(client, user_id)

        client = VRChatAccount(
            api,
            self.config_entry.unique_id,
            on_user=self._user_updated if notify else None,
            on_remove=self._user_removed if notify else None,
            before_user_remove=before_user_remove,
            on_event=self._pipeline_event,
            on_available=self._availability_updated if notify else None,
            on_auth_error=self._auth_error,
            on_authenticated=self._save_cookie,
            retry_delay=RETRY_DELAY_SECOND,
            inactive_timeout=WEBSOCKET_INACTIVE_TIMEOUT_SECOND,
        )
        return client

    async def async_start(self) -> None:
        """Authenticate and start the SDK account."""
        assert self.config_entry.unique_id is not None
        api = None
        try:
            api = VRChatAPI(
                self.config_entry.data,
                await self.cookie_store.async_load(),
                user_agent=USER_AGENT,
            )
            self.client = self._new_client(api)
            initial = InitialCurrentUserData.pop(self.config_entry.unique_id, None)
            if initial is None:
                initial = await self._authenticate_api(api)
            await self.client.start(initial)
        except (ConfigEntryAuthFailed, ConfigEntryNotReady, ConfigEntryError):
            await self._close_failed_setup(api)
            raise
        except AccountIdMismatch as error:
            await self._close_failed_setup(api)
            raise ConfigEntryError(
                translation_domain=DOMAIN,
                translation_key="unique_id_mismatch",
                translation_placeholders={
                    "config_entry_title": self.config_entry.title,
                    "expected_id": error.expected,
                    "got_id": error.actual,
                },
            ) from None
        except API_ERRORS as error:
            await self._close_failed_setup(api)
            if is_auth_error(error):
                raise VRChatAccountAuthFailed(self.config_entry) from None
            # HA logs and retries ConfigEntryNotReady, honoring Retry-After.
            _LOGGER.debug("VRChat setup will retry (%s)", safe_failure_label(error))
            raise VRChatAccountSetupFailed(
                self.config_entry, retry_after=retry_after(error)
            ) from None
        except Exception:
            await self._close_failed_setup(api)
            _LOGGER.error("Unexpected VRChat setup error")
            raise VRChatAccountSetupFailed(self.config_entry) from None

    async def _close_failed_setup(self, api: VRChatAPI | None) -> None:
        """Dispose a partial client without exposing the failed response."""
        try:
            if self.client is not None:
                await self.client.close()
            elif api is not None:
                await api.close()
        except Exception:
            _LOGGER.warning("Unable to close VRChat client after failed setup")

    def async_register_account_device(self) -> None:
        """Ensure the parent device exists before registering any friend entities."""
        account_id = self.config_entry.unique_id
        assert account_id is not None
        self.device_registry.async_get_or_create(
            config_entry_id=self.config_entry.entry_id,
            identifiers={(DOMAIN, f"{account_id}:{account_id}")},
            name=self.current_user_data.get("displayName"),
            configuration_url=VRCHAT_USER_PAGE_BASE_URL + account_id,
        )

    def _user_updated(self, data: VRChatUser, world_update: bool) -> None:
        user = self.users.get(data.id)
        if user is None:
            user = self.users[data.id] = VRChatUserDataCoordinator(self, data)
        else:
            user.user = data
        if self.discovery_paused or user.removing:
            return
        user.async_update_entities(force_refresh=True, world_update=world_update)
        if not world_update:
            user.async_sync_device_name()

    async def _async_prepare_user_removal(
        self, source: VRChatAccount, user_id: str, *, missing_only: bool = False
    ) -> None:
        """Drain discovery and remove the HA device before SDK removal commits."""
        async with self._membership_lock:
            if self.client is not source or (user := self.users.get(user_id)) is None:
                return
            if missing_only and user_id in source.users:
                return
            user.removing = True
            await user.async_drain_registrations()
            # Retire live entity instances before a same-ID re-add can be scheduled.
            for entity_cls, entity in tuple(user.added_entity_map.items()):
                if (
                    (platform := entity.platform) is not None
                    and (entity_id := entity.entity_id) is not None
                    and platform.entities.get(entity_id) is entity
                ):
                    await entity.async_remove(force_remove=True)
                    user.added_entity_map.pop(entity_cls, None)
            if missing_only and user_id in source.users:
                user.removing = False
                self._user_updated(source.users[user_id], False)
                return
            if (device := user.device_entry) is not None:
                self.device_registry.async_remove_device(device.id)

    def _user_removed(self, user_id: str) -> None:
        self.users.pop(user_id, None)

    def _availability_updated(self, available: bool) -> None:
        if not self.discovery_paused:
            for user in self.users.values():
                if not user.removing:
                    user.async_update_entities(force_refresh=available)

    def _auth_error(self, error: Exception) -> None:
        _LOGGER.error("VRChat authentication expired")
        if self.auto_restart and (self._auth_task is None or self._auth_task.done()):
            self._auth_task = self.hass.async_create_task(self._reauthenticate())

    async def _reauthenticate(self) -> None:
        old_client = self.client
        if old_client is None:
            return
        retry_delay = 0.0
        retry_setup = False
        for delay in RESTART_DUE_TO_AUTH_ERROR_BACKOFFS:
            if self.code_entity_id is None:
                break
            if delay := max(delay, retry_delay):
                await asyncio.sleep(delay)
            retry_delay = 0.0
            if not self.auto_restart:
                return
            if get_totp_code(self.hass, self.code_entity_id) is None:
                # Do not start another login while the code source is unready.
                retry_setup = True
                continue
            api = old_client.api.copy()
            api.clear_cookie()
            replacement = self._new_client(api, notify=False)
            try:
                initial = await self._authenticate_api(api)
                await replacement.start(initial)
            except asyncio.CancelledError:
                await replacement.close()
                raise
            except ConfigEntryAuthFailed:
                await replacement.close()
                retry_setup = False
                continue
            except API_ERRORS as error:
                await replacement.close()
                retry_setup = not is_auth_error(error)
                retry_delay = retry_after(error) or 0.0
                _LOGGER.debug(
                    "VRChat account recovery failed (%s)", safe_failure_label(error)
                )
                continue
            except ConfigEntryNotReady:
                await replacement.close()
                retry_setup = True
                continue
            except Exception:
                _LOGGER.error("Unexpected VRChat account recovery error")
                await replacement.close()
                retry_setup = True
                continue
            # Finish the handoff as one owned task even if shutdown cancels
            # the reauthentication caller while registrations are draining.
            await async_finish_task(
                asyncio.create_task(
                    self._async_commit_reauthentication(old_client, replacement)
                )
            )
            return
        if not self.auto_restart:
            return
        if retry_setup:
            # Hand transient failures to HA's native setup retry rather than
            # presenting a login failure. Never reload before a server cooldown.
            if retry_delay:
                await asyncio.sleep(retry_delay)
            if self.auto_restart:
                self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)
            return
        self.config_entry.async_start_reauth(self.hass)

    async def _async_commit_reauthentication(
        self, old_client: VRChatAccount, replacement: VRChatAccount
    ) -> None:
        """Switch callbacks, then reconcile removed and retained HA adapters."""
        async with self._membership_lock:
            old_client.on_user = None
            old_client.on_remove = None
            old_client.on_event = None
            old_client.on_available = None
            old_client.on_auth_error = None
            self.client = replacement
            replacement.on_user = self._user_updated
            replacement.on_remove = self._user_removed
            replacement.on_available = self._availability_updated
        try:
            for user_id in tuple(self.users):
                if (sdk_user := replacement.users.get(user_id)) is not None:
                    self.users[user_id].removing = False
                    self._user_updated(sdk_user, False)
                else:
                    await self._async_prepare_user_removal(
                        replacement, user_id, missing_only=True
                    )
                    if user_id not in replacement.users:
                        self._user_removed(user_id)
            for sdk_user in tuple(replacement.users.values()):
                if sdk_user.id not in self.users:
                    self._user_updated(sdk_user, False)
            self._availability_updated(replacement.available)
        finally:
            try:
                await old_client.close()
            except Exception:
                _LOGGER.warning("Failed to close the previous VRChat account")

    def _pipeline_event(
        self,
        event: VRChatEvent | VRChatWebSocketError,
        old_user: HighLevelUserData | None,
    ) -> None:
        """Forward Pipeline events using the existing HA event contract."""
        try:
            raw = event.raw
            data = json.loads(raw) if raw else {}
            if not isinstance(data, dict):
                data = {}
            if isinstance(event, VRChatWebSocketError):
                data.setdefault("type", "error")
            else:
                data["type"] = event.type or "unknown"
                if event.content is not None or "content" in data:
                    data["content"] = public_event_content(data["type"], event.content)
            data["account_id"] = self.config_entry.unique_id
            data["config_entry_id"] = self.config_entry.entry_id
            content = data.get("content")
            if (
                isinstance(content, dict)
                and (user_id := content.get("userId"))
                and old_user is not None
            ):
                data["old_user"] = {
                    **public_profile(old_user),
                    "friend_of": self.config_entry.unique_id,
                }
                if (user := self.users.get(user_id)) is not None and (
                    device := user.device_entry
                ) is not None:
                    data["device_id"] = device.id
            self.hass.bus.async_fire(f"{DOMAIN}_event", data)
        except Exception:
            _LOGGER.exception(EXCEPTION_MESSAGE_VRCHAT_WEBSOCKET_EVENT)

    async def async_setup_platform(self, name: str, platform: EntityPlatform) -> None:
        """Register the platform and initialize current users."""
        if self.discovery_paused:
            return
        self.entity_platforms[name] = platform
        tasks = [
            task
            for user in self.users.values()
            if (task := user.setup_entities(name)) is not None
        ]
        # A single friend removal must not cancel the HA platform setup.
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def async_pause_discovery(self) -> None:
        """Block new registrations and wait for platform jobs to settle."""
        self.discovery_paused = True
        await asyncio.gather(
            *(user.async_drain_registrations() for user in tuple(self.users.values()))
        )

    def resume_discovery(self) -> None:
        """Resume discovery if HA could not complete an unload."""
        if self.auto_restart:
            self.discovery_paused = False
            for user in self.users.values():
                user.setup_entities()

    async def close(self) -> None:
        """Stop account and background work."""
        self.auto_restart = False
        self.discovery_paused = True
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._async_close())
        task = self._close_task
        try:
            await async_finish_task(task)
        except asyncio.CancelledError:
            if task.cancelled() and self._close_task is task:
                self._close_task = None
            raise
        except Exception:
            if self._close_task is task:
                self._close_task = None
            raise

    async def _async_close(self) -> None:
        """Share teardown so concurrent callers cannot cancel writers twice."""
        try:
            if self._auth_task is not None:
                self._auth_task.cancel()
                await asyncio.gather(self._auth_task, return_exceptions=True)
            await self.async_pause_discovery()
            if self.client is not None:
                await self.client.close()
        finally:
            # Service calls can authenticate outside the SDK's background tasks.
            # Finish any write they already started before handing off the store.
            if self._cookie_save_tasks:
                await asyncio.gather(*tuple(self._cookie_save_tasks))


class VRChatUserDataCoordinator:
    """Keep the entity layer independent from the SDK user object."""

    def __init__(self, account: VRChatAccountDataCoordinator, user: VRChatUser) -> None:
        self.added_entity_map: dict[
            type[VRChatUserDataEntity], VRChatUserDataEntity
        ] = {}
        self.account = account
        self.user = user
        self.removing = False
        self.registration_tasks: set[asyncio.Task[None]] = set()

    @property
    def data(self) -> User:
        """Return user data with the integration's account link."""
        return {**self.user.data, "friend_of": self.account.config_entry.unique_id}

    @property
    def world(self) -> VRChatWorldData | None:
        """Return the user's current world metadata."""
        return self.user.world

    @property
    def destination_world(self) -> VRChatWorldData | None:
        """Return the user's travel destination metadata."""
        return self.user.destination_world

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        user_id = self.data["id"]
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self.account.config_entry.unique_id}:{user_id}")},
            name=self.data.get("displayName"),
            configuration_url=VRCHAT_USER_PAGE_BASE_URL + user_id,
        )

    @property
    def device_entry(self):
        """Return the device representing this user."""
        identifier = next(iter(self.device_info["identifiers"]))
        registry = self.account.device_registry
        if hasattr(registry, "async_get_device_by_identifier"):
            return registry.async_get_device_by_identifier(
                identifier, self.account.config_entry.entry_id
            )
        return registry.async_get_device({identifier})

    def async_sync_device_name(self) -> None:
        """Apply display-name changes without touching user customizations."""
        if (
            (name := self.user.data.get("displayName"))
            and (device := self.device_entry) is not None
            and name != device.name
        ):
            self.account.device_registry.async_update_device(device.id, name=name)

    def async_sync_device_parent(self) -> None:
        """Link a friend to the same account, without changing user metadata."""
        if self.is_current_user or (friend_device := self.device_entry) is None:
            return
        if (account_device := self.account.current_user.device_entry) is not None and (
            friend_device.via_device_id != account_device.id
        ):
            self.account.device_registry.async_update_device(
                friend_device.id, via_device_id=account_device.id
            )

    @cached_property
    def is_current_user(self) -> bool:
        """Return whether this is the configured account."""
        return self.data["id"] == self.account.current_user_data["id"]

    @cached_property
    def is_not_current_user(self) -> bool:
        """Return whether this is a friend device."""
        return not self.is_current_user

    async def update_user(self, data: vrchatapi.UpdateUserRequest) -> None:
        """Update the user through the SDK account."""
        await self.user.update_user(data)

    def async_update_entities(
        self, *, force_refresh: bool, world_update: bool = False
    ) -> None:
        """Schedule entities affected by user or world data changes."""
        if not world_update:
            self.setup_entities()
        for entity in self.added_entity_map.values():
            if entity._vrchat_added and (
                not world_update or entity.subscribe_to_world_update
            ):
                try:
                    entity.async_push_state(refresh_location=force_refresh)
                except Exception:
                    _LOGGER.exception("Unable to publish VRChat entity state")

    def setup_entities(self, platform: str | None = None) -> asyncio.Task[None] | None:
        """Schedule tracked registration independently for every user and platform."""
        if self.removing or self.account.discovery_paused:
            return None
        platforms = self.account.entity_platforms
        last_task = None
        for platform_name in platforms if platform is None else (platform,):
            if platform_name not in platforms:
                continue
            new_entities = []
            for entity_cls in vrchat_user_data_entity_classes_map[platform_name]:
                if entity_cls not in self.added_entity_map and entity_cls.should_add(
                    self
                ):
                    entity = entity_cls(self)
                    self.added_entity_map[entity_cls] = entity
                    new_entities.append(entity)
            if new_entities:
                last_task = self.account.config_entry.async_create_task(
                    self.account.hass,
                    self._async_register_entities(
                        platforms[platform_name], new_entities
                    ),
                    f"Register VRChat {platform_name} entities for {self.user.id}",
                    eager_start=False,
                )
                self.registration_tasks.add(last_task)
                last_task.add_done_callback(
                    partial(self._registration_finished, new_entities)
                )
        return last_task

    async def _async_register_entities(
        self, platform: EntityPlatform, entities: list[VRChatUserDataEntity]
    ) -> None:
        """Register from cached data; later world notifications fill in metadata."""
        try:
            await platform.async_add_entities(entities, update_before_add=False)
        except Exception:
            _LOGGER.exception("Unable to register VRChat entities")

    def _registration_finished(
        self, entities: list[VRChatUserDataEntity], task: asyncio.Task[None]
    ) -> None:
        self.registration_tasks.discard(task)
        # Preserve disabled entities; only retry additions that never got to HA.
        for entity in entities:
            if entity.entity_id is None:
                entity_cls = type(entity)
                if self.added_entity_map.get(entity_cls) is entity:
                    self.added_entity_map.pop(entity_cls)

    async def async_drain_registrations(self) -> None:
        """Cancel and join outstanding registrations without cancelling twice."""
        if not (tasks := tuple(self.registration_tasks)):
            return
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()

        async def join() -> None:
            await asyncio.gather(*tasks, return_exceptions=True)

        await async_finish_task(asyncio.create_task(join()))


class VRChatAccountSetupFailed(ConfigEntryNotReady):
    """VRChat account setup failed error."""

    def __init__(
        self, config_entry: VRChatConfigEntry, *, retry_after: float | None = None
    ) -> None:
        super().__init__(
            translation_domain=DOMAIN,
            translation_key="setup_failed",
            translation_placeholders={"config_entry_title": config_entry.title},
            retry_after=retry_after,
        )


class VRChatAutomaticCodeNotReady(ConfigEntryNotReady):
    """The configured automatic TOTP code source is not ready."""

    def __init__(self, config_entry: VRChatConfigEntry, entity_id: str) -> None:
        super().__init__(
            translation_domain=DOMAIN,
            translation_key="auto_2fa_not_ready",
            translation_placeholders={"totp_code_entity": entity_id},
        )


class VRChatAccountAuthFailed(ConfigEntryAuthFailed):
    """VRChat account auth failed error."""

    def __init__(
        self,
        config_entry: VRChatConfigEntry,
        translation_key: str = "auth_failed",
        translation_placeholders: dict[str, str] | None = None,
    ) -> None:
        super().__init__(
            translation_domain=DOMAIN,
            translation_key=translation_key,
            translation_placeholders={
                "config_entry_title": config_entry.title,
                **(translation_placeholders or {}),
            },
        )


class VRChatUserDataEntity(Entity):
    """ABC for an entity that represents a VRChat user data point."""

    _attr_should_poll = False
    _attr_has_entity_name = True

    icon_map: dict[Any, str] | None = None

    should_add_for_current_user = True
    should_add_for_non_current_user = True

    subscribe_to_world_update = False

    VRCHAT_ENTITY_PLATFORM: str | None = None

    def __init_subclass__(cls, platform: str | None = None, **kwargs):
        """Register subclass."""
        if platform is not None:
            cls.VRCHAT_ENTITY_PLATFORM = platform
        elif (platform := cls.VRCHAT_ENTITY_PLATFORM) is not None:
            cls._register_vrchat_user_data_entity_subclass(platform)
        return super().__init_subclass__(**kwargs)

    def __init__(self, user: VRChatUserDataCoordinator):
        """Initialization."""
        self.user = user
        self._vrchat_added = False
        self._world_state_task: asyncio.Task[None] | None = None
        self._waiting_for_world: VRChatWorldData | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.user.async_sync_device_parent()
        self.user.async_sync_device_name()
        self._vrchat_added = True
        self._async_schedule_world_state()

    async def async_will_remove_from_hass(self) -> None:
        self._vrchat_added = False
        if (task := self._world_state_task) is not None:
            if not task.done() and not task.cancelling():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await super().async_will_remove_from_hass()

    def async_push_state(self, *, refresh_location: bool) -> None:
        """Write cached push state; coalesce only asynchronous world waits."""
        self.async_write_ha_state()
        if refresh_location:
            self._async_schedule_world_state()

    def _async_schedule_world_state(self) -> None:
        if not isinstance(self, VRChatUserLocationEntityMixin):
            return
        world = self.user.world or self.user.destination_world
        if (
            self.explicit_hidden_location is not None
            or world is None
            or world.data is not None
            or world.task is None
        ):
            world = None
        if (task := self._world_state_task) is not None and not task.done():
            if world is self._waiting_for_world and not task.cancelling():
                return
            # The SDK shields other consumers; only stop this entity's waiter.
            if not task.cancelling():
                task.cancel()
        self._waiting_for_world = world
        if world is not None:
            self._world_state_task = (
                self.user.account.config_entry.async_create_background_task(
                    self.hass,
                    self._async_write_after_world(world),
                    "Update VRChat location after world metadata",
                    eager_start=False,
                )
            )

    async def _async_write_after_world(self, world: VRChatWorldData) -> None:
        try:
            await world.get_data()
            if (
                self._vrchat_added
                and not self.user.removing
                and world is self._waiting_for_world
            ):
                self.async_write_ha_state()
        except Exception:
            _LOGGER.warning("Unable to update VRChat world metadata")

    @property
    def available(self):
        """Available."""
        return self.user.account.available

    @property
    def device_info(self):
        """Device info."""
        return self.user.device_info

    @cached_property
    def unique_id(self):
        """Unique ID."""
        return f"{DOMAIN}.{self.entity_description.key}.{next(iter(self.device_info['identifiers']))[1]}"

    @cached_property
    def translation_key(self):
        """Return a translation key without changing the entity's unique ID."""
        return {
            "currentAvatarImage": "current_avatar_image",
            "locationImage": "location_image",
            "statusDescription": "status_description",
        }.get(self.entity_description.key, self.entity_description.key)

    @property
    def icon(self):
        """Return icon from icon map. Fallback to default implementation if not found."""
        if (
            self.icon_map is not None
            and (icon := self.icon_map.get(self.vrchat_user_data_state)) is not None
        ):
            return icon
        return super().icon

    @classmethod
    def get_raw_state_from_user_data(cls, user_data: User, key: str | None = None):
        """Get raw state from user data."""
        if key is None:
            key = cls.entity_description.key
        if key in user_data:
            return user_data.get(key)
        presence = user_data.get("presence")
        return presence.get(key) if isinstance(presence, Mapping) else None

    @classmethod
    def get_state_from_user_data(cls, user_data: User, key: str | None = None):
        """Get state from user data."""
        state = cls.get_raw_state_from_user_data(user_data, key)
        if isinstance(state, str):
            return process_vrchat_string(state)
        return state

    @property
    def vrchat_user_data_state(self):
        """The state."""
        return self.get_state_from_user_data(self.user.data)

    def vrchat_user_world_data_get[T](self, key: str, default: T | None = None):
        """Get from user world data."""
        if (world := self.user.world or self.user.destination_world) is not None and (
            data := world.data
        ) is not None:
            return data.get(key, default)
        return default

    @classmethod
    def should_add(cls, user: VRChatUserDataCoordinator) -> bool:
        """Determine whether this entity should be added."""
        return (
            (user.is_current_user and cls.should_add_for_current_user)
            or (user.is_not_current_user and cls.should_add_for_non_current_user)
        ) and cls.should_add_based_on_user_data(user.data)

    @classmethod
    def should_add_based_on_user_data(cls, user_data):
        """Determine whether this entity should be added based on user data."""
        return cls.get_state_from_user_data(user_data) is not None

    @classmethod
    def _register_vrchat_user_data_entity_subclass(cls, platform: str):
        vrchat_user_data_entity_classes_map.setdefault(platform, []).append(cls)


vrchat_user_data_entity_classes_map: dict[str, list[type[VRChatUserDataEntity]]] = {}


class VRChatUserLocationEntityMixin:
    """VRChat user location data entity mixin."""

    subscribe_to_world_update = True

    @property
    def explicit_hidden_location(self) -> str | None:
        """Return an explicit private or offline state instead of stale metadata."""
        location = self.get_state_from_user_data(self.user.data, "location")
        if location in (
            VRChatSpecialLocationString.PRIVATE,
            VRChatSpecialLocationString.OFFLINE,
        ):
            return location
        return None

    @classmethod
    def should_add_based_on_user_data(cls, user_data):
        """Should always add user location data."""
        return True

    async def async_update(self):
        """Wait for world data update task if necessary."""

        if self.explicit_hidden_location is not None:
            return
        world: VRChatWorldData | None = self.user.world or self.user.destination_world

        if world is None:
            return
        if world.data is not None:
            return
        if world.task is not None:
            await world.get_data()
