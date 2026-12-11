"""Obstruction sensors for Nice accessories."""
from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SIGNAL_AVAILABLE, SIGNAL_OBSTRUCTION
from .coordinator import NiceHub


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up one obstruction sensor per controllable automation."""
    hub: NiceHub = hass.data[DOMAIN][entry.entry_id]
    doors = {
        door["automation_id"]: door
        for door in hub.doors if door.get("mac") and door.get("creds")
    }
    async_add_entities(NiceObstructionSensor(hub, door) for door in doors.values())


class NiceObstructionSensor(BinarySensorEntity):
    """Show obstruction state reported by the controller."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_translation_key = "obstruction"

    def __init__(self, hub: NiceHub, door: dict) -> None:
        self._hub = hub
        self._automation_id = door["automation_id"]
        self._attr_unique_id = f"{DOMAIN}_{self._automation_id}_obstruction"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, door["mac"])})

    async def async_added_to_hass(self) -> None:
        for signal in (SIGNAL_OBSTRUCTION, SIGNAL_AVAILABLE):
            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass, signal.format(self._automation_id), self._update
                )
            )

    @callback
    def _update(self, *_args) -> None:
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return self._hub.available_for(self._automation_id)

    @property
    def is_on(self) -> bool | None:
        return self._hub.obstruction_for(self._automation_id)
