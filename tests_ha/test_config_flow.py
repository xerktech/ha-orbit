"""Config flow, with the REST login mocked."""

from __future__ import annotations

import json

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.orbit_gdo.const import DOMAIN
from custom_components.orbit_gdo.orbitclient import const

from .conftest import ACC, EMAIL, PASSWORD


async def _start(hass: HomeAssistant):
    return await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})


async def test_user_step_creates_entry_keyed_by_account(
    hass: HomeAssistant, aioclient_mock
) -> None:
    aioclient_mock.post(
        const.API_URL,
        params={"cmd": const.CMD_LOGIN},
        text=json.dumps({"result": 0, "acc_no": ACC}),
    )
    result = await _start(hass)
    assert result["type"] is FlowResultType.FORM

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": f" {EMAIL} ", "password": PASSWORD}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == EMAIL
    assert result["data"] == {"email": EMAIL, "password": PASSWORD}
    assert result["result"].unique_id == ACC


async def test_user_step_reports_bad_credentials(
    hass: HomeAssistant, aioclient_mock
) -> None:
    aioclient_mock.post(
        const.API_URL,
        params={"cmd": const.CMD_LOGIN},
        text=json.dumps({"result": 11, "message": "login name not found"}),
    )
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": EMAIL, "password": PASSWORD}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
