"""Do not send stored or submitted secrets back in serialized config forms."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.helpers.data_entry_flow import FlowManagerIndexView
from vrchatapi.exceptions import ApiException

from custom_components.vrchat import config_flow as flow_module
from custom_components.vrchat.config_flow import VRChatConfigFlow

STORED = {
    "username": "fixture-user",
    "password": "fixture-stored-password",
    "proxy": "http://fixture-proxy-user:fixture-proxy-secret@proxy.example:8080",
}


def prepare_flow(monkeypatch, stored=None, status=401):
    flow = VRChatConfigFlow()
    flow.context = {}
    monkeypatch.setattr(
        VRChatConfigFlow,
        "entry",
        property(lambda _: SimpleNamespace(data=stored) if stored is not None else None),
    )
    api = SimpleNamespace(close=AsyncMock())
    constructor = MagicMock(return_value=api)
    monkeypatch.setattr(flow_module, "VRChatAPI", constructor)
    monkeypatch.setattr(flow, "authenticate", AsyncMock(side_effect=ApiException(status=status)))
    return flow, constructor, api


def fields(result):
    return FlowManagerIndexView(None)._prepare_result_json(result)["data_schema"]


@pytest.mark.parametrize("stored", [None, STORED])
@pytest.mark.parametrize("submit", [False, True])
async def test_login_form_omits_secret_suggestions(monkeypatch, stored, submit):
    flow, constructor, _ = prepare_flow(monkeypatch, stored)
    form = {
        "username": "fixture-user",
        "password": "fixture-submitted-password",
        "options": {"proxy": "http://submitted:fixture-submitted-proxy@proxy.example:8080"},
    }
    try:
        data = fields(await flow.async_step_login(form if submit else None))
        for secret in ("fixture-stored-password", "fixture-proxy-user", "fixture-proxy-secret",
                       "fixture-submitted-password", "fixture-submitted-proxy"):
            assert secret not in json.dumps(data)
        password = next(field for field in data if field["name"] == "password")
        assert password["selector"]["text"]["type"] == "password"
        assert password["required"] == (stored is None)
        if submit:
            constructor.assert_called_once()
            assert constructor.call_args.args[0]["password"] == form["password"]
    finally:
        await flow.close_api()


@pytest.mark.parametrize("username,submitted,expected", [
    ("fixture-user", None, STORED["password"]),
    ("fixture-user", "", STORED["password"]),
    ("fixture-user", "new-secret", "new-secret"),
    ("other-user", None, None),
    ("other-user", "new-secret", "new-secret"),
])
async def test_saved_password_reused_only_for_same_username(monkeypatch, username, submitted, expected):
    flow, constructor, _ = prepare_flow(monkeypatch, STORED)
    form = {"username": username}
    if submitted is not None:
        form["password"] = submitted
    try:
        result = await flow.async_step_login(form)
        if expected is not None:
            assert constructor.call_args.args[0]["password"] == expected
        else:
            constructor.assert_not_called()
            assert result["errors"] == {"password": "password_required"}
            assert next(field for field in fields(result) if field["name"] == "password")["required"]
    finally:
        await flow.close_api()


@pytest.mark.parametrize("step,form", [
    ("2fa", {"2fa_code": "123654"}),
    ("email_2fa", {"email_2fa_code": "123654"}),
])
async def test_failed_otp_is_never_suggested(monkeypatch, step, form):
    flow, _, api = prepare_flow(monkeypatch)
    api.verify2_fa = AsyncMock(side_effect=ApiException(status=401))
    api.verify2_fa_email_code = AsyncMock(side_effect=ApiException(status=401))
    await flow.set_api(api)
    try:
        result = await getattr(flow, f"async_step_{step}")(form)
        assert result["errors"] == {"base": "invalid_2fa"}
        assert "123654" not in json.dumps(fields(result))
    finally:
        await flow.close_api()


@pytest.mark.parametrize("step,form", [
    ("login", {"username": "fixture-user", "password": "new-secret"}),
    ("enter_cookies", {"auth": "fixture-cookie"}),
])
@pytest.mark.parametrize("options,expected", [
    ({}, STORED["proxy"]),
    ({"proxy": ""}, STORED["proxy"]),
    ({"clear_saved_proxy": True}, None),
    ({"proxy": "http://new.example:8080"}, "http://new.example:8080"),
])
async def test_hidden_proxy_is_preserved_or_explicitly_cleared(monkeypatch, step, form, options, expected):
    flow, constructor, _ = prepare_flow(monkeypatch, STORED)
    try:
        result = await getattr(flow, f"async_step_{step}")({**form, "options": options})
        assert constructor.call_args.args[0].get("proxy") == expected
        assert "clear_saved_proxy" not in constructor.call_args.args[0]
        assert "fixture-proxy-secret" not in json.dumps(fields(result))
    finally:
        await flow.close_api()


@pytest.mark.parametrize("step", ["login", "enter_cookies"])
async def test_plain_proxy_is_suggested(monkeypatch, step):
    flow, _, _ = prepare_flow(monkeypatch, {"proxy": "http://proxy.example:8080"})
    assert "http://proxy.example:8080" in json.dumps(fields(await getattr(flow, f"async_step_{step}")()))
