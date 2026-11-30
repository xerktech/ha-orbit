"""Sensors for Orbit hubs: door position, and Wi-Fi signal (diagnostic)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import SIGNAL_STRENGTH_DECIBELS_MILLIWATT, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import OrbitConfigEntry, OrbitDataUpdateCoordinator
from .entity import OrbitEntity, async_add_entities_when_present
from .orbitclient import DoorState, OrbitDevice


@dataclass(frozen=True, kw_only=True)
class OrbitSensorDescription(SensorEntityDescription):
    """Describes an Orbit sensor."""

    value_fn: Callable[[OrbitDevice], int | str | None]
    exists_fn: Callable[[OrbitDevice], bool]


#: The cover's state can't tell "fully open" from "stopped part-way" (both are
#: `open`); this sensor names all five positions the hub reports.
_DOOR_POSITION: dict[DoorState, str] = {
    DoorState.CLOSED: "closed",
    DoorState.OPEN: "open",
    DoorState.STOPPED: "partially_open",
    DoorState.OPENING: "opening",
    DoorState.CLOSING: "closing",
}

SENSORS: tuple[OrbitSensorDescription, ...] = (
    OrbitSensorDescription(
        key="door_position",
        translation_key="door_position",
        device_class=SensorDeviceClass.ENUM,
        options=list(_DOOR_POSITION.values()),
        value_fn=lambda d: _DOOR_POSITION.get(d.door_state),
        exists_fn=lambda _d: True,
    ),
    OrbitSensorDescription(
        key="wifi_rssi",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda d: d.wifi_rssi,
        exists_fn=lambda d: d.wifi_rssi is not None,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OrbitConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities_when_present(entry, async_add_entities, SENSORS, OrbitSensor)


class OrbitSensor(OrbitEntity, SensorEntity):
    """A sensor derived from a device attribute."""

    entity_description: OrbitSensorDescription

    def __init__(
        self,
        coordinator: OrbitDataUpdateCoordinator,
        device_id: str,
        description: OrbitSensorDescription,
    ) -> None:
        super().__init__(coordinator, device_id)
        self.entity_description = description
        self._attr_unique_id = f"{device_id}_{description.key}"

    @property
    def native_value(self) -> int | str | None:
        device = self.device
        if device is None:
            return None
        return self.entity_description.value_fn(device)
