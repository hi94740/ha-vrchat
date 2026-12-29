"""Config flow for the VRChat integration."""

import asyncio
from typing import Any, Final
from urllib.parse import urlsplit

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_OPTIONS, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntityFilterSelectorConfig,
    EntitySelector,
    EntitySelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from vrchatapi.highlevel import (
    TwoFactorAuthChallenge,
    TwoFactorAuthRequired,
    VRChatAPI,
)
from vrchatapi.highlevel.types import CurrentUser

from .api_errors import API_ERRORS, is_auth_error, is_connection_error, status_code
from .const import (
    CONF_2FA_CODE,
    CONF_2FA_CODE_ENTITY,
    CONF_COOKIE_2FA,
    CONF_COOKIE_AUTH,
    CONF_EMAIL_2FA_CODE,
    CONF_PROXY,
    DOMAIN,
    USER_AGENT,
)
from .coordinator import VRChatConfigEntry
from .store import (
    InitialCurrentUserData,
    VRChatAuthCookie,
    VRChatConfigData,
    get_vrchat_auth_cookie_store,
)
from .utils import async_finish_task, get_totp_code

CONF_CLEAR_SAVED_PROXY: Final = "clear_saved_proxy"


def _auth_error_key(
    error: Exception, *, method: str = "login"
) -> str:
    """Return a translated key, never a server-provided message."""
    status = status_code(error)
    if status == 429:
        return "rate_limited"
    if method == "2fa" and status in (400, 401, 403, 422):
        return "invalid_2fa"
    if is_auth_error(error):
        return "invalid_cookie" if method == "cookie" else "invalid_auth"
    if is_connection_error(error):
        return "cannot_connect"
    return "unknown"


class VRChatConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for VRChat."""

    VERSION = 1

    @property
    def api(self) -> VRChatAPI | None:
        """Current API object."""
        return getattr(self, "_api", None)

    async def close_api(self):
        """Close current API object."""
        if (api := self.api) is not None:
            self._api = None
            await async_finish_task(asyncio.create_task(api.close()))

    @callback
    def async_remove(self) -> None:
        """Close a temporary API session if setup or 2FA is cancelled."""
        if self.api is not None:
            self.hass.async_create_task(self.close_api())

    async def set_api(self, api):
        """Set current API object."""
        await self.close_api()
        self._api = api

    @property
    def entry(self) -> VRChatConfigEntry | None:
        """Config entry if in reauth or reconfigure flow."""
        entry_id = self.context.get("entry_id")
        return (
            self.hass.config_entries.async_get_known_entry(entry_id)
            if entry_id is not None
            else None
        )

    async def async_step_user(self, _=None) -> ConfigFlowResult:
        """Handle the initial step."""
        return await self.async_step_choose_auth_method()

    async def async_step_reauth(self, _=None):
        """Handle reauthentication."""
        return await self.async_step_choose_auth_method()

    async def async_step_reconfigure(self, _=None):
        """Handle reconfigure."""
        return await self.async_step_choose_auth_method()

    async def async_step_choose_auth_method(self, _=None) -> ConfigFlowResult:
        """Step to choose authentication method."""
        return self.async_show_menu(
            step_id="choose_auth_method", menu_options=["login", "enter_cookies"]
        )

    async def async_step_login(
        self, form_data: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step to login with username, password, and potentially 2FA code."""
        config: VRChatConfigData | None = None
        errors: dict[str, str] | None = None

        entry = self.entry
        stored = entry.data if entry is not None else {}
        if form_data is not None:
            config = remove_options_from_dict(form_data)
            config.update(restore_proxy(form_data.get(CONF_OPTIONS, {}), stored))
            if not config.get(CONF_PASSWORD):
                if (
                    config.get(CONF_USERNAME) == stored.get(CONF_USERNAME)
                    and stored.get(CONF_PASSWORD)
                ):
                    config[CONF_PASSWORD] = stored[CONF_PASSWORD]
                else:
                    errors = {CONF_PASSWORD: "password_required"}

            if errors is None:
                try:
                    await self.set_api(VRChatAPI(config, user_agent=USER_AGENT))
                    return await self.authenticate()
                except TwoFactorAuthRequired as error:
                    if error.challenge is TwoFactorAuthChallenge.EMAIL_OTP:
                        return await self.async_step_email_2fa()
                    if error.challenge is TwoFactorAuthChallenge.TOTP:
                        if CONF_2FA_CODE_ENTITY not in config:
                            return await self.async_step_2fa()
                        if (code := get_totp_code(
                            self.hass, config[CONF_2FA_CODE_ENTITY]
                        )) is None:
                            return await self.async_step_2fa(
                                initial_error="auto_2fa_not_ready"
                            )
                    else:
                        errors = {"base": "invalid_auth"}
                except API_ERRORS as error:
                    errors = {"base": _auth_error_key(error)}
                if errors is None:
                    method = "2fa"
                    try:
                        await self.api.verify2_fa(code)
                        method = "login"
                        return await self.authenticate()
                    except API_ERRORS as error:
                        errors = {"base": _auth_error_key(error, method=method)}

        if config is None:
            config = stored
        password_optional = bool(
            stored.get(CONF_PASSWORD)
            and config.get(CONF_USERNAME) == stored.get(CONF_USERNAME)
        )

        return self.async_show_form(
            step_id="login",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_USERNAME,
                        description={"suggested_value": config.get(CONF_USERNAME)},
                    ): TextSelector(
                        TextSelectorConfig(
                            type=TextSelectorType.EMAIL, autocomplete="username"
                        )
                    ),
                    (vol.Optional if password_optional else vol.Required)(
                        CONF_PASSWORD
                    ): TextSelector(
                        TextSelectorConfig(
                            type=TextSelectorType.PASSWORD,
                            autocomplete="current-password",
                        )
                    ),
                    vol.Optional(CONF_OPTIONS): section(
                        vol.Schema(
                            {
                                vol.Optional(
                                    CONF_2FA_CODE_ENTITY,
                                    description={
                                        "suggested_value": config.get(
                                            CONF_2FA_CODE_ENTITY
                                        )
                                    },
                                ): EntitySelector(
                                    EntitySelectorConfig(
                                        filter=EntityFilterSelectorConfig(
                                            domain=["sensor", "input_text"]
                                        )
                                    )
                                ),
                                **schema_proxy(
                                    suggested_value=config.get(CONF_PROXY),
                                    stored_proxy=stored.get(CONF_PROXY),
                                ),
                            }
                        )
                    ),
                }
            ),
            errors=errors,
            description_placeholders={
                "account_conversion_url": (
                    "https://help.vrchat.com/hc/en-us/articles/"
                    "360062659053-I-want-to-turn-my-platform-account-through-"
                    "Steam-Meta-Pico-or-Viveport-into-a-VRChat-account"
                ),
                "otp_url": "https://www.home-assistant.io/integrations/otp/",
                "input_text_url": "https://www.home-assistant.io/integrations/input_text/",
            },
        )

    async def async_step_email_2fa(
        self, form_data: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Verify email 2FA code."""
        errors: dict[str, str] | None = None

        if form_data is not None:
            method = "2fa"
            try:
                code = form_data[CONF_EMAIL_2FA_CODE]
                await self.api.verify2_fa_email_code(code)
                method = "login"
                return await self.authenticate()
            except API_ERRORS as error:
                errors = {"base": _auth_error_key(error, method=method)}

        return self.async_show_form(
            step_id="email_2fa",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_EMAIL_2FA_CODE): selector_2fa_code,
                }
            ),
            errors=errors,
        )

    async def async_step_2fa(
        self,
        form_data: dict[str, Any] | None = None,
        *,
        initial_error: str | None = None,
    ) -> ConfigFlowResult:
        """Verify 2FA code."""
        errors = {"base": initial_error} if initial_error else None

        if form_data is not None:
            method = "2fa"
            try:
                code = form_data[CONF_2FA_CODE]
                await self.api.verify2_fa(code)
                method = "login"
                return await self.authenticate()
            except API_ERRORS as error:
                errors = {"base": _auth_error_key(error, method=method)}

        return self.async_show_form(
            step_id="2fa",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_2FA_CODE): selector_2fa_code,
                }
            ),
            errors=errors,
        )

    async def async_step_enter_cookies(
        self, form_data: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step to manually enter auth cookies."""
        options: VRChatConfigData | None = None
        errors: dict[str, str] | None = None

        entry = self.entry
        stored = entry.data if entry is not None else {}
        if form_data is not None:
            options = restore_proxy(form_data.get(CONF_OPTIONS, {}), stored)
            cookie = remove_options_from_dict(form_data)

            try:
                await self.set_api(VRChatAPI(options, cookie, user_agent=USER_AGENT))
                return await self.authenticate()
            except API_ERRORS as error:
                errors = {"base": _auth_error_key(error, method="cookie")}

        if options is None:
            options = {CONF_PROXY: stored.get(CONF_PROXY)}

        return self.async_show_form(
            step_id="enter_cookies",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_COOKIE_AUTH): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                    vol.Optional(CONF_COOKIE_2FA): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                    vol.Optional(CONF_OPTIONS): section(
                        vol.Schema(
                            schema_proxy(
                                suggested_value=options.get(CONF_PROXY),
                                stored_proxy=stored.get(CONF_PROXY),
                            )
                        )
                    ),
                }
            ),
            errors=errors,
        )

    async def authenticate(self):
        """Authenticate and complete setup with configs stored in self.api."""
        api = self.api
        current_user = await api.get_current_user()
        # The request used the existing cookies. Save the complete updated jar,
        # including any server-side rotations or removals, before closing it.
        return await self.complete_setup(api.config, api.cookie, current_user)

    async def complete_setup(
        self,
        config: VRChatConfigData,
        cookie: VRChatAuthCookie,
        current_user: CurrentUser,
    ):
        """Final steps to complete setup."""

        await self.close_api()

        await self.async_set_unique_id(current_user["id"], raise_on_progress=True)

        entry = self.entry
        if entry is None:
            self._abort_if_unique_id_configured()
        else:
            self._abort_if_unique_id_mismatch()

        async def save_authenticated_cookie():
            store = get_vrchat_auth_cookie_store(self.hass, current_user["id"])
            await async_finish_task(asyncio.create_task(store.async_save(cookie)))
            InitialCurrentUserData[current_user["id"]] = current_user

        if entry is None:
            await save_authenticated_cookie()
            return self.async_create_entry(title=current_user["username"], data=config)

        # Serialize with HA setup/reload, and inspect the current runtime only
        # after obtaining the lock so another reload cannot replace our writer.
        async with entry.setup_lock:
            stopping_runtime = False
            try:
                if (runtime := getattr(entry, "runtime_data", None)) is not None:
                    stopping_runtime = True
                    # Cookie values cannot prove two server sessions differ.
                    # Close local clients without revoking either session.
                    await async_finish_task(asyncio.create_task(runtime.close()))
                await save_authenticated_cookie()
                return self.async_update_reload_and_abort(
                    entry, title=current_user["username"], data=config
                )
            except BaseException:
                InitialCurrentUserData.pop(current_user["id"], None)
                if stopping_runtime:
                    # Keep the old config and recover its stopped runtime. The
                    # scheduled reload acquires setup_lock after this block exits.
                    self.hass.async_create_task(
                        self.hass.config_entries.async_reload(entry.entry_id)
                    )
                raise


class CannotConnect(HomeAssistantError):
    """Error to indicate we cannot connect."""


class InvalidAuth(HomeAssistantError):
    """Error to indicate there is invalid auth."""


def remove_options_from_dict(d: dict):
    """Remove `options` from a dict. Returns a copy."""
    d = d.copy()
    d.pop(CONF_OPTIONS, None)
    return d


selector_2fa_code: Final = TextSelector(
    TextSelectorConfig(type=TextSelectorType.TEL, autocomplete="one-time-code")
)


def proxy_is_sensitive(proxy: str | None) -> bool:
    """Do not suggest a proxy with credentials or arbitrary private URL parts."""
    if not proxy:
        return False
    try:
        url = urlsplit(proxy)
        return bool(
            url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
            or url.path not in ("", "/")
            or not url.hostname
        )
    except ValueError:
        return True


def restore_proxy(options: dict[str, Any], stored: dict[str, Any]) -> dict[str, Any]:
    """Keep a hidden saved proxy when blank, unless explicitly cleared."""
    options = options.copy()
    clear_saved = options.pop(CONF_CLEAR_SAVED_PROXY, False)
    if not options.get(CONF_PROXY):
        options.pop(CONF_PROXY, None)
        if not clear_saved and proxy_is_sensitive(stored.get(CONF_PROXY)):
            options[CONF_PROXY] = stored[CONF_PROXY]
    return options


def schema_proxy(
    suggested_value: str | None = None, stored_proxy: str | None = None
):
    """Suggest only non-sensitive proxy addresses."""
    fields = {
        vol.Optional(
            CONF_PROXY,
            description={
                "suggested_value": (
                    None if proxy_is_sensitive(suggested_value) else suggested_value
                )
            },
        ): TextSelector(TextSelectorConfig(type=TextSelectorType.URL))
    }
    if proxy_is_sensitive(stored_proxy):
        fields[vol.Optional(CONF_CLEAR_SAVED_PROXY, default=False)] = BooleanSelector()
    return fields
