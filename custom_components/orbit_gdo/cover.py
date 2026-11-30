"""Garage door cover platform for Orbit."""

from __future__ import annotations

from typing import Any

from homeassistant.components.cover import (
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import OrbitConfigEntry, OrbitDataUpdateCoordinator
from .entity import OrbitEntity, OrbitPresence, async_add_entities_when_present
from .orbitclient import DoorState, OrbitError

# Unlimited: an open/close can take several watched presses, and stop must
# not queue behind one. orbitclient serialises the presses themselves.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OrbitConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up one cover per Orbit hub, including hubs added to the account later."""
    async_add_entities_when_present(
        entry,
        async_add_entities,
        (OrbitPresence(key="door", exists_fn=lambda _device: True),),
        lambda coordinator, device_id, _desc: OrbitCover(coordinator, device_id),
    )


class OrbitCover(OrbitEntity, CoverEntity):
    """A single Orbit garage door.

    The hardware only has a toggle "button press"; orbitclient drives open,
    close and stop with as many presses as it takes, watching the reported
    state after each one.
    """

    _attr_device_class = CoverDeviceClass.GARAGE
    _attr_name = None  # The device name is the cover name.

    def __init__(self, coordinator: OrbitDataUpdateCoordinator, device_id: str) -> None:
        super().__init__(coordinator, device_id)
        self._attr_unique_id = device_id

    @property
    def is_closed(self) -> bool | None:
        device = self.device
        if device is None or device.door_state is DoorState.UNKNOWN:
            return None
        return device.door_state is DoorState.CLOSED

    @property
    def is_opening(self) -> bool:
        return bool(self.device and self.device.door_state is DoorState.OPENING)

    @property
    def is_closing(self) -> bool:
        return bool(self.device and self.device.door_state is DoorState.CLOSING)

    @property
    def supported_features(self) -> CoverEntityFeature:
        """Offer only the direction one press will move a stopped door.

        The hub's single toggle reverses a stopped door's last direction, so
        the other direction would first drive the door the wrong way. Home
        Assistant has no "disabled" state for one arrow, so it is left out
        (and hidden) until the door moves again. With the direction unknown
        (after a restart or a gap), both stay and open/close drive the door
        there with several presses.
        """
        features = CoverEntityFeature.STOP
        direction = self.coordinator.client.press_direction(self._device_id)
        if direction is not DoorState.CLOSING:
            features |= CoverEntityFeature.OPEN
        if direction is not DoorState.OPENING:
            features |= CoverEntityFeature.CLOSE
        return features

    @property
    def current_cover_position(self) -> int | None:
        """0/100 at the ends; 50 for a door stopped part-way (real position unknown).

        Without a position, Home Assistant treats any not-closed door as fully
        open and disables "open" - so a door stopped part-way could only be
        closed. Reporting it as part-way enables both directions.
        """
        device = self.device
        if device is None:
            return None
        return {DoorState.CLOSED: 0, DoorState.OPEN: 100, DoorState.STOPPED: 50}.get(
            device.door_state
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        device = self.device
        if device is None:
            return None
        return {"partially_open": device.door_state is DoorState.STOPPED}

    async def async_open_cover(self, **kwargs: Any) -> None:
        await self._command(self.coordinator.client.async_open_door)

    async def async_close_cover(self, **kwargs: Any) -> None:
        await self._command(self.coordinator.client.async_close_door)

    async def async_stop_cover(self, **kwargs: Any) -> None:
        await self._command(self.coordinator.client.async_stop_door)

    async def _command(self, func) -> None:
        try:
            await func(self._device_id)
        except OrbitError as err:
            raise HomeAssistantError(f"Orbit: {err}") from err
        # No refresh needed: the hub pushes state changes within ~1s.
