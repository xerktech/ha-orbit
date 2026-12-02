"""Set-up, unload and platforms, end to end over the real MQTT transport."""

from __future__ import annotations

import asyncio
import json
from functools import partial
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)

from custom_components.orbit_gdo.orbitclient import OrbitClient

from .conftest import ACC, EMAIL, HUB, PASSWORD, paho_threads


async def _wait_for(predicate) -> None:
    """Poll until true: pushes arrive via paho's thread, not an awaitable."""
    async with asyncio.timeout(10):
        while not predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.05)


async def test_setup_creates_every_platform_and_unload_disconnects(
    hass: HomeAssistant, cloud, mock_entry
) -> None:
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    assert mock_entry.state is ConfigEntryState.LOADED
    assert mock_entry.runtime_data.client.is_connected
    assert len(paho_threads()) == 1

    registry = er.async_get(hass)
    entries = er.async_entries_for_config_entry(registry, mock_entry.entry_id)
    platforms = {entry.domain for entry in entries}
    assert platforms == {"cover", "light", "button", "binary_sensor", "sensor"}

    cover = hass.states.get("cover.single_door")
    assert cover is not None
    assert cover.state == "closed"

    await hass.config_entries.async_unload(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_entry.state is ConfigEntryState.NOT_LOADED
    assert paho_threads() == []


async def test_commands_and_pushes_round_trip(
    hass: HomeAssistant, cloud, mock_entry
) -> None:
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    await hass.services.async_call(
        "light", "turn_on", {"entity_id": "light.single_door_light"}, blocking=True
    )
    [command] = await hass.async_add_executor_job(cloud.wait_for_commands, 1)
    assert command["data"]["hub_id"] == HUB["hub_id"]
    assert command["data"]["desired"]["mdev"]["ctrlgdo"]["cmd"] == 3

    # Opening presses the toggle and waits for the hub to report the result.
    opening = hass.async_create_task(
        hass.services.async_call(
            "cover", "open_cover", {"entity_id": "cover.single_door"}, blocking=True
        )
    )
    commands = await hass.async_add_executor_job(cloud.wait_for_commands, 2)
    assert commands[1]["data"]["desired"]["mdev"]["ctrlgdo"]["cmd"] == 0
    cloud.push({"mdev": {"door": 0}})
    async with asyncio.timeout(10):
        await opening
    await _wait_for(lambda: hass.states.get("cover.single_door").state == "opening")

    cloud.push({"mdev": {"door": 1}})
    await _wait_for(lambda: hass.states.get("cover.single_door").state == "open")

    await hass.config_entries.async_unload(mock_entry.entry_id)
    await hass.async_block_till_done()


async def test_setup_failure_disconnects_mqtt(
    hass: HomeAssistant, cloud, mock_entry
) -> None:
    """The MQTT session opens before the device list times out; it must close."""
    cloud.answer_get = False
    mock_entry.add_to_hass(hass)
    with patch(
        "custom_components.orbit_gdo.OrbitClient", partial(OrbitClient, timeout=1)
    ):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()

    assert mock_entry.state is ConfigEntryState.SETUP_RETRY
    assert paho_threads() == []


async def test_broker_refusing_credentials_starts_reauth(
    hass: HomeAssistant, cloud, mock_entry
) -> None:
    """REST login passes but the broker refuses the password: reauth, no retry loop."""
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_entry, data={"email": EMAIL, "password": "not-" + PASSWORD}
    )
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    assert mock_entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]
    assert paho_threads() == []


async def test_diagnostics_redact_every_identifier(
    hass: HomeAssistant, hass_client, cloud, mock_entry
) -> None:
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert await async_setup_component(hass, "diagnostics", {})

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, mock_entry)
    dumped = json.dumps(diagnostics)

    assert diagnostics["mqtt_connected"] is True
    assert diagnostics["devices"][0]["door_state"] == "closed"
    secrets = {
        EMAIL,
        PASSWORD,
        ACC,
        HUB["hub_id"],
        HUB["timezone_id"],
        HUB["reported"]["mdev"]["ssid"],
    }
    leaked = {secret for secret in secrets if secret in dumped}
    assert not leaked, f"diagnostics leak {leaked}"

    await hass.config_entries.async_unload(mock_entry.entry_id)
    await hass.async_block_till_done()
