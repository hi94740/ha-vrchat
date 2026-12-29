"""Keep the authenticated client's complete cookie state during setup."""

import asyncio
from copy import copy
from threading import Event as ThreadEvent
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from vrchatapi.exceptions import UnauthorizedException
from vrchatapi.highlevel import (
    TwoFactorAuthChallenge,
    TwoFactorAuthRequired,
    VRChatAPI,
)

from custom_components.vrchat import config_flow as config_flow_module
from custom_components.vrchat.config_flow import VRChatConfigFlow
from custom_components.vrchat.coordinator import VRChatAccountDataCoordinator

CURRENT_USER = {"id": "usr_test", "username": "test-user"}


def prepare_flow(monkeypatch: pytest.MonkeyPatch, api: VRChatAPI):
    """Exercise setup persistence while replacing only Home Assistant services."""
    flow = VRChatConfigFlow()
    flow.hass = SimpleNamespace()
    flow.context = {}
    flow._api = api
    store = SimpleNamespace(async_save=AsyncMock())
    monkeypatch.setattr(
        config_flow_module, "get_vrchat_auth_cookie_store", lambda *_: store
    )
    monkeypatch.setattr(config_flow_module, "InitialCurrentUserData", {})
    monkeypatch.setattr(flow, "async_set_unique_id", AsyncMock())
    monkeypatch.setattr(flow, "_abort_if_unique_id_configured", MagicMock())
    monkeypatch.setattr(flow, "async_create_entry", MagicMock(return_value={}))
    return flow, store


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial", "updates", "removed", "expected"),
    [
        pytest.param({}, {"auth": "new"}, (), {"auth": "new"}, id="first-login"),
        pytest.param(
            {"auth": "old", "twoFactorAuth": "totp"},
            {},
            (),
            {"auth": "old", "twoFactorAuth": "totp"},
            id="valid-cookie-no-set-cookie",
        ),
        pytest.param(
            {"auth": "manual"}, {}, (), {"auth": "manual"}, id="manual-first-save"
        ),
        pytest.param(
            {"auth": "old", "twoFactorAuth": "totp"},
            {"auth": "new"},
            (),
            {"auth": "new", "twoFactorAuth": "totp"},
            id="rotate-auth-retain-2fa",
        ),
        pytest.param(
            {"auth": "old", "twoFactorAuth": "totp"},
            {"twoFactorAuth": "new-totp"},
            (),
            {"auth": "old", "twoFactorAuth": "new-totp"},
            id="rotate-2fa-retain-auth",
        ),
        pytest.param(
            {"auth": "old", "twoFactorAuth": "totp"},
            {},
            ("twoFactorAuth",),
            {"auth": "old"},
            id="deleted-cookie-not-restored",
        ),
        pytest.param({"auth": "old"}, {}, ("auth",), {}, id="empty-jar-not-restored"),
        pytest.param(
            {"auth": "old"}, {"auth": ""}, (), {}, id="empty-value-not-restored"
        ),
    ],
)
async def test_setup_saves_cookie_jar_after_authentication(
    monkeypatch: pytest.MonkeyPatch,
    initial: dict[str, str],
    updates: dict[str, str],
    removed: tuple[str, ...],
    expected: dict[str, str],
) -> None:
    """Use old cookies for the request and persist the resulting complete jar."""
    api = VRChatAPI({"username": "test-user", "password": "dummy"}, initial)
    flow, store = prepare_flow(monkeypatch, api)
    before = api.cookie

    async def authenticate():
        assert api.cookie == initial
        # The SDK transport merges response cookies before returning user data.
        jar = api.api_client.rest_client.cookie_jar
        for cookie in list(jar):
            if cookie.name in removed:
                jar.clear(cookie.domain, cookie.path, cookie.name)
            elif cookie.name in updates and not updates[cookie.name]:
                empty_cookie = copy(cookie)
                empty_cookie.value = ""
                jar.set_cookie(empty_cookie)
        api.cookie = updates
        return CURRENT_USER

    monkeypatch.setattr(api, "get_current_user", AsyncMock(side_effect=authenticate))
    try:
        assert await flow.authenticate() == {}
        store.async_save.assert_awaited_once_with(expected)
        assert before == initial
        assert flow.api is None
        assert config_flow_module.InitialCurrentUserData == {"usr_test": CURRENT_USER}
        flow.async_create_entry.assert_called_once_with(
            title="test-user", data=api.config
        )
    finally:
        await flow.close_api()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("challenge", "step", "field", "verify_method"),
    [
        (TwoFactorAuthChallenge.TOTP, "async_step_2fa", "2fa_code", "verify2_fa"),
        (
            TwoFactorAuthChallenge.EMAIL_OTP,
            "async_step_email_2fa",
            "email_2fa_code",
            "verify2_fa_email_code",
        ),
    ],
)
@pytest.mark.parametrize("rotate_after_2fa", [False, True])
async def test_two_factor_flow_keeps_and_updates_session_cookies(
    monkeypatch: pytest.MonkeyPatch,
    challenge: TwoFactorAuthChallenge,
    step: str,
    field: str,
    verify_method: str,
    rotate_after_2fa: bool,
) -> None:
    """Challenge, verification, and final user request share one cookie jar."""
    api = VRChatAPI({"username": "test-user", "password": "dummy"})
    flow, store = prepare_flow(monkeypatch, api)

    async def request_challenge():
        api.cookie = {"auth": "challenge"}
        raise TwoFactorAuthRequired(challenge)

    async def verify(_code):
        assert api.cookie == {"auth": "challenge"}
        api.cookie = {"twoFactorAuth": "verified"}

    async def authenticated_user():
        assert api.cookie == {"auth": "challenge", "twoFactorAuth": "verified"}
        if rotate_after_2fa:
            api.cookie = {"auth": "authenticated"}
        return CURRENT_USER

    monkeypatch.setattr(
        api, "get_current_user", AsyncMock(side_effect=request_challenge)
    )
    try:
        with pytest.raises(TwoFactorAuthRequired):
            await flow.authenticate()
        store.async_save.assert_not_awaited()
        assert flow.api is api
        monkeypatch.setattr(api, verify_method, AsyncMock(side_effect=verify))
        monkeypatch.setattr(
            api, "get_current_user", AsyncMock(side_effect=authenticated_user)
        )
        assert await getattr(flow, step)({field: "123456"}) == {}
        store.async_save.assert_awaited_once_with(
            {
                "auth": "authenticated" if rotate_after_2fa else "challenge",
                "twoFactorAuth": "verified",
            }
        )
        assert flow.api is None
    finally:
        await flow.close_api()


@pytest.mark.asyncio
async def test_failed_authentication_does_not_save_cookies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do not replace stored credentials before authentication succeeds."""
    api = VRChatAPI(cookie={"auth": "old"})
    flow, store = prepare_flow(monkeypatch, api)
    monkeypatch.setattr(
        api,
        "get_current_user",
        AsyncMock(side_effect=UnauthorizedException(status=401)),
    )
    try:
        with pytest.raises(UnauthorizedException):
            await flow.authenticate()
        store.async_save.assert_not_awaited()
        assert flow.api is api
        assert api.cookie == {"auth": "old"}
    finally:
        await flow.close_api()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("previous", "initial", "updates"),
    [
        pytest.param({"auth": "same"}, {"auth": "same"}, {}, id="same-session"),
        pytest.param(
            {"auth": "same", "twoFactorAuth": "old-2fa"},
            {"auth": "same", "twoFactorAuth": "new-2fa"},
            {},
            id="same-session-different-2fa",
        ),
        pytest.param({"auth": "old"}, {"auth": "new"}, {}, id="new-session"),
        pytest.param(
            {"auth": "old"},
            {"auth": "old"},
            {"auth": "rotated"},
            id="auth-rotates-during-user-request",
        ),
        pytest.param({}, {"auth": "new"}, {}, id="no-previous-auth"),
        pytest.param({"auth": "old"}, {}, {}, id="no-new-auth"),
        pytest.param({}, {}, {}, id="neither-session-known"),
        pytest.param({"auth": "old"}, {"auth": ""}, {}, id="empty-new-auth"),
    ],
)
@pytest.mark.parametrize("password_login", [False, True])
async def test_reconfigure_closes_without_logging_out_sessions(
    monkeypatch: pytest.MonkeyPatch,
    previous: dict[str, str],
    initial: dict[str, str],
    updates: dict[str, str],
    password_login: bool,
) -> None:
    """Release old clients without invalidating a reused or unknown session."""
    old_api = VRChatAPI(cookie=previous)
    logout = AsyncMock()
    monkeypatch.setattr(old_api, "logout", logout)
    copy_previous_api = MagicMock()
    monkeypatch.setattr(old_api, "copy", copy_previous_api)
    close_previous = AsyncMock(side_effect=old_api.close)
    entry = SimpleNamespace(
        entry_id="entry",
        setup_lock=asyncio.Lock(),
        data={"password": "dummy"} if password_login else {},
        runtime_data=SimpleNamespace(api=old_api, close=close_previous),
    )
    api = VRChatAPI({"username": "test-user", "password": "dummy"}, initial)
    flow, store = prepare_flow(monkeypatch, api)
    flow.context = {"entry_id": "entry"}
    flow.hass.config_entries = SimpleNamespace(async_get_known_entry=lambda _: entry)
    monkeypatch.setattr(flow, "_abort_if_unique_id_mismatch", MagicMock())
    reload_entry = MagicMock(return_value={})
    monkeypatch.setattr(flow, "async_update_reload_and_abort", reload_entry)

    async def authenticated_user():
        api.cookie = updates
        return CURRENT_USER

    monkeypatch.setattr(
        api, "get_current_user", AsyncMock(side_effect=authenticated_user)
    )
    try:
        assert await flow.authenticate() == {}
        store.async_save.assert_awaited_once_with(api.cookie)
        close_previous.assert_awaited_once()
        copy_previous_api.assert_not_called()
        logout.assert_not_awaited()
        reload_entry.assert_called_once_with(entry, title="test-user", data=api.config)
    finally:
        await flow.close_api()
        await old_api.close()


def prepare_runtime_handoff(monkeypatch: pytest.MonkeyPatch):
    """Wire a real coordinator to a config flow sharing the same fake store."""
    api = VRChatAPI(cookie={"auth": "new"})
    flow, store = prepare_flow(monkeypatch, api)
    monkeypatch.setattr(api, "get_current_user", AsyncMock(return_value=CURRENT_USER))
    runtime = object.__new__(VRChatAccountDataCoordinator)
    runtime.cookie_store = store
    runtime.auto_restart = True
    runtime.users = {}
    runtime._auth_task = None
    runtime._cookie_save_tasks = set()
    runtime._close_task = None
    runtime.client = SimpleNamespace(close=AsyncMock())
    entry = SimpleNamespace(
        entry_id="entry", setup_lock=asyncio.Lock(), data={}, runtime_data=runtime
    )
    flow.context = {"entry_id": "entry"}
    flow.hass.config_entries = SimpleNamespace(async_get_known_entry=lambda _: entry)
    monkeypatch.setattr(flow, "_abort_if_unique_id_mismatch", MagicMock())
    reload_entry = MagicMock(return_value={})
    monkeypatch.setattr(flow, "async_update_reload_and_abort", reload_entry)
    flow.hass.recovery_tasks = []

    def schedule_recovery(coro):
        task = asyncio.create_task(coro)
        flow.hass.recovery_tasks.append(task)
        return task

    flow.hass.async_create_task = schedule_recovery
    flow.hass.config_entries.async_reload = AsyncMock(return_value=True)
    return flow, store, runtime, reload_entry


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [RuntimeError("fixture close failure"), asyncio.CancelledError()]
)
async def test_failed_or_cancelled_client_close_can_be_retried(
    monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    """Recovery reload can retry a failed shared teardown task."""
    flow, _, runtime, _ = prepare_runtime_handoff(monkeypatch)
    runtime.client.close.side_effect = [error, None]

    with pytest.raises(type(error)):
        await runtime.close()
    assert runtime._close_task is None

    await runtime.close()
    assert runtime.client.close.await_count == 2
    assert runtime._close_task.done()
    assert not runtime.auto_restart
    await flow.close_api()


@pytest.mark.asyncio
async def test_reconfigure_waits_for_old_writes_and_blocks_late_callbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An old service request cannot overwrite credentials after the handoff."""
    flow, store, runtime, reload_entry = prepare_runtime_handoff(monkeypatch)
    old_write_started = asyncio.Event()
    release_old_write = asyncio.Event()
    old_client_closed = asyncio.Event()
    writes = []

    async def save(cookie):
        if cookie == {"auth": "old"}:
            old_write_started.set()
            await release_old_write.wait()
        writes.append(cookie.copy())

    store.async_save.side_effect = save
    runtime.client.close.side_effect = lambda: old_client_closed.set()
    old_api = SimpleNamespace(cookie={"auth": "old"})
    old_writer = asyncio.create_task(runtime._save_cookie(old_api))
    await old_write_started.wait()
    setup = asyncio.create_task(flow.authenticate())
    await old_client_closed.wait()
    assert not setup.done()
    assert not writes
    release_old_write.set()
    await old_writer
    assert await setup == {}
    assert writes == [{"auth": "old"}, {"auth": "new"}]
    reload_entry.assert_called_once()

    # This models a service-triggered recovery finishing after SDK close().
    await runtime._save_cookie(old_api)
    assert writes == [{"auth": "old"}, {"auth": "new"}]
    assert not runtime._cookie_save_tasks


@pytest.mark.asyncio
async def test_cancelled_old_callback_finishes_its_store_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation cannot orphan an older disk write behind a newer save."""
    flow, store, runtime, _ = prepare_runtime_handoff(monkeypatch)
    started = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()
    writes = []

    async def save(cookie):
        started.set()
        await release.wait()
        writes.append(cookie.copy())

    store.async_save.side_effect = save
    runtime.client.close.side_effect = lambda: closed.set()
    old_writer = asyncio.create_task(
        runtime._save_cookie(SimpleNamespace(cookie={"auth": "old"}))
    )
    await started.wait()
    old_writer.cancel()
    close_task = asyncio.create_task(runtime.close())
    await closed.wait()
    assert not old_writer.done()
    assert not close_task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await old_writer
    await close_task
    assert writes == [{"auth": "old"}]
    assert not runtime._cookie_save_tasks
    await flow.close_api()


@pytest.mark.asyncio
async def test_reconfigure_close_failure_does_not_commit_new_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do not publish new credentials when the old client failed to stop."""
    flow, store, runtime, reload_entry = prepare_runtime_handoff(monkeypatch)
    runtime.client.close.side_effect = RuntimeError("fixture close failure")

    with pytest.raises(RuntimeError, match="fixture close failure"):
        await flow.authenticate()

    store.async_save.assert_not_awaited()
    reload_entry.assert_not_called()
    assert not config_flow_module.InitialCurrentUserData
    await runtime._save_cookie(SimpleNamespace(cookie={"auth": "old"}))
    store.async_save.assert_not_awaited()
    assert flow.api is None
    await asyncio.gather(*flow.hass.recovery_tasks)
    flow.hass.config_entries.async_reload.assert_awaited_once_with("entry")


@pytest.mark.asyncio
async def test_parallel_close_and_repeated_cancel_wait_for_executor_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second close/cancel must not orphan an already-running disk worker."""
    flow, store, runtime, _ = prepare_runtime_handoff(monkeypatch)
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    closed = asyncio.Event()
    release = ThreadEvent()
    writes = []

    def disk_write(cookie):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(timeout=10)
        writes.append(cookie.copy())

    async def save(cookie):
        await asyncio.to_thread(disk_write, cookie)

    store.async_save.side_effect = save
    runtime.client.close.side_effect = lambda: closed.set()
    writer = asyncio.create_task(
        runtime._save_cookie(SimpleNamespace(cookie={"auth": "old"}))
    )
    await started.wait()
    writer.cancel()
    await asyncio.sleep(0)
    writer.cancel()
    first_close = asyncio.create_task(runtime.close())
    second_close = asyncio.create_task(runtime.close())
    try:
        await closed.wait()
        assert not writer.done()
        assert not first_close.done()
        assert not second_close.done()
        assert not writes
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await writer
    await asyncio.gather(first_close, second_close)
    runtime.client.close.assert_awaited_once()
    assert writes == [{"auth": "old"}]
    assert not runtime._cookie_save_tasks
    await flow.close_api()


@pytest.mark.asyncio
async def test_parallel_close_cancels_authentication_only_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shared teardown cannot repeatedly cancel an authentication writer."""
    flow, store, runtime, _ = prepare_runtime_handoff(monkeypatch)
    started = asyncio.Event()
    release = asyncio.Event()

    async def save(_):
        started.set()
        await release.wait()

    store.async_save.side_effect = save
    writer = asyncio.create_task(
        runtime._save_cookie(SimpleNamespace(cookie={"auth": "old"}))
    )
    runtime._auth_task = writer
    await started.wait()
    first_close = asyncio.create_task(runtime.close())
    async with asyncio.timeout(5):
        while not writer.cancelling():
            await asyncio.sleep(0)
    second_close = asyncio.create_task(runtime.close())
    try:
        await asyncio.sleep(0)
        assert writer.cancelling() == 1
        assert not first_close.done()
        assert not second_close.done()
        runtime.client.close.assert_not_awaited()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await writer
    await asyncio.gather(first_close, second_close)
    runtime.client.close.assert_awaited_once()
    assert not runtime._cookie_save_tasks
    await flow.close_api()


@pytest.mark.asyncio
async def test_reconfigure_save_failure_reloads_previous_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stopped existing entry must recover when the new save fails."""
    flow, store, runtime, reload_entry = prepare_runtime_handoff(monkeypatch)
    store.async_save.side_effect = RuntimeError("fixture save failure")

    with pytest.raises(RuntimeError, match="fixture save failure"):
        await flow.authenticate()

    runtime.client.close.assert_awaited_once()
    reload_entry.assert_not_called()
    assert not config_flow_module.InitialCurrentUserData
    await asyncio.gather(*flow.hass.recovery_tasks)
    flow.hass.config_entries.async_reload.assert_awaited_once_with("entry")


@pytest.mark.asyncio
async def test_cancelled_final_save_finishes_before_recovery_reload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do not race recovery startup against an interrupted credential write."""
    flow, store, runtime, reload_entry = prepare_runtime_handoff(monkeypatch)
    started = asyncio.Event()
    release = asyncio.Event()
    writes = []

    async def save(cookie):
        started.set()
        await release.wait()
        writes.append(cookie.copy())

    store.async_save.side_effect = save
    setup = asyncio.create_task(flow.authenticate())
    await started.wait()
    setup.cancel()
    await asyncio.sleep(0)
    setup.cancel()
    await asyncio.sleep(0)
    assert not setup.done()
    flow.hass.config_entries.async_reload.assert_not_awaited()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await setup
    await asyncio.gather(*flow.hass.recovery_tasks)
    runtime.client.close.assert_awaited_once()
    assert writes == [{"auth": "new"}]
    reload_entry.assert_not_called()
    assert not config_flow_module.InitialCurrentUserData
    flow.hass.config_entries.async_reload.assert_awaited_once_with("entry")


@pytest.mark.asyncio
async def test_reconfigure_closes_runtime_selected_under_setup_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concurrent HA reload cannot introduce a writer beyond the handoff."""
    flow, store, previous_runtime, _ = prepare_runtime_handoff(monkeypatch)
    entry = flow.entry
    await entry.setup_lock.acquire()
    authenticated = asyncio.Event()

    async def get_user():
        authenticated.set()
        return CURRENT_USER

    monkeypatch.setattr(flow.api, "get_current_user", AsyncMock(side_effect=get_user))
    setup = asyncio.create_task(flow.authenticate())
    await authenticated.wait()
    await asyncio.sleep(0)
    assert not setup.done()
    replacement = SimpleNamespace(close=AsyncMock())
    entry.runtime_data = replacement
    entry.setup_lock.release()
    assert await setup == {}
    previous_runtime.client.close.assert_not_awaited()
    replacement.close.assert_awaited_once()
    store.async_save.assert_awaited_once_with({"auth": "new"})


@pytest.mark.asyncio
async def test_cancelled_reconfigure_drains_old_writes_without_committing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finish stopping old callbacks, but do not commit an interrupted flow."""
    flow, store, runtime, reload_entry = prepare_runtime_handoff(monkeypatch)
    started = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()
    writes = []

    async def save(cookie):
        started.set()
        await release.wait()
        writes.append(cookie.copy())

    store.async_save.side_effect = save
    runtime.client.close.side_effect = lambda: closed.set()
    old_writer = asyncio.create_task(
        runtime._save_cookie(SimpleNamespace(cookie={"auth": "old"}))
    )
    await started.wait()
    setup = asyncio.create_task(flow.authenticate())
    await closed.wait()
    setup.cancel()
    await asyncio.sleep(0)
    assert not setup.done()
    release.set()
    await old_writer
    with pytest.raises(asyncio.CancelledError):
        await setup
    assert writes == [{"auth": "old"}]
    reload_entry.assert_not_called()
    assert not config_flow_module.InitialCurrentUserData
    assert not runtime._cookie_save_tasks
    assert flow.api is None

    await asyncio.gather(*flow.hass.recovery_tasks)
    flow.hass.config_entries.async_reload.assert_awaited_once_with("entry")


@pytest.mark.parametrize("existing_entry", [False, True])
@pytest.mark.parametrize("invalid_submission", [False, True])
async def test_cookie_form_masks_and_never_suggests_secrets(
    monkeypatch: pytest.MonkeyPatch, existing_entry: bool, invalid_submission: bool
) -> None:
    """HA's serialized form must never contain stored or just-submitted cookies."""
    import json

    import vrchatapi.exceptions
    from homeassistant.helpers.data_entry_flow import FlowManagerIndexView

    sent = {"auth": "submitted-auth", "twoFactorAuth": "submitted-2fa"}
    stored = {"auth": "stored-auth", "twoFactorAuth": "stored-2fa"}
    flow = VRChatConfigFlow()
    monkeypatch.setattr(
        VRChatConfigFlow,
        "entry",
        property(
            lambda _: (
                SimpleNamespace(
                    data={},
                    runtime_data=SimpleNamespace(api=SimpleNamespace(cookie=stored)),
                )
                if existing_entry
                else None
            )
        ),
    )
    authenticate = AsyncMock(
        side_effect=vrchatapi.exceptions.ApiException(reason="bad")
    )
    monkeypatch.setattr(flow, "authenticate", authenticate)

    try:
        result = await flow.async_step_enter_cookies(
            sent.copy() if invalid_submission else None
        )
        assert result["errors"] == ({"base": "unknown"} if invalid_submission else None)
        if invalid_submission:
            assert flow.api.cookie == sent
        serialized = FlowManagerIndexView(None)._prepare_result_json(result)[
            "data_schema"
        ]
        fields = {field["name"]: field for field in serialized}
        for key in sent:
            assert fields[key]["selector"]["text"]["type"] == "password"
            assert fields[key]["required"] == (key == "auth")
        assert all(
            secret not in json.dumps(serialized)
            for secret in [*sent.values(), *stored.values()]
        )
    finally:
        await flow.close_api()


@pytest.mark.parametrize(
    ("step", "form", "status", "key"),
    [
        ("login", {"username": "user", "password": "password"}, 401, "invalid_auth"),
        ("login", {"username": "user", "password": "password"}, 429, "rate_limited"),
        ("2fa", {"2fa_code": "000000"}, 400, "invalid_2fa"),
        ("email_2fa", {"email_2fa_code": "000000"}, 422, "invalid_2fa"),
        ("enter_cookies", {"auth": "dummy"}, 401, "invalid_cookie"),
        ("enter_cookies", {"auth": "dummy"}, 503, "cannot_connect"),
    ],
)
async def test_auth_errors_render_only_localized_keys(
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    form: dict[str, str],
    status: int,
    key: str,
) -> None:
    """Never expose API reason strings in the form."""
    import json
    from pathlib import Path

    from vrchatapi.exceptions import ApiException

    error = ApiException(status=status, reason="raw server detail")
    flow = VRChatConfigFlow()
    flow.context = {}
    api = SimpleNamespace(
        close=AsyncMock(),
        verify2_fa=AsyncMock(side_effect=error),
        verify2_fa_email_code=AsyncMock(side_effect=error),
    )
    monkeypatch.setattr(config_flow_module, "VRChatAPI", lambda *_a, **_kw: api)
    monkeypatch.setattr(flow, "authenticate", AsyncMock(side_effect=error))
    await flow.set_api(api)
    try:
        assert (await getattr(flow, f"async_step_{step}")(form))["errors"] == {
            "base": key
        }
        translations = Path(config_flow_module.__file__).parent / "translations"
        for lang in ("en", "zh-Hans"):
            strings = json.loads((translations / f"{lang}.json").read_text())
            assert strings["config"]["error"][key]
    finally:
        await flow.close_api()
