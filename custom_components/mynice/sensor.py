"""Connection diagnostics for Nice accessories."""
from __future__ import annotations

from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SIGNAL_CONNECTION
from .coordinator import NiceHub


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up one connection sensor per controllable accessory."""
    hub: NiceHub = hass.data[DOMAIN][entry.entry_id]
    doors = {door["mac"]: door for door in hub.doors if door.get("mac") and door.get("creds")}
    async_add_entities(NiceConnectionSensor(hub, mac) for mac in doors)


class NiceConnectionSensor(SensorEntity):
    """Show the currently active connection route for an accessory."""

    _attr_has_entity_name = True
    _attr_translation_key = "connection"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["local", "cloud", "disconnected"]
    _attr_should_poll = False

    def __init__(self, hub: NiceHub, mac: str) -> None:
        self._hub = hub
        self._mac = mac
        self._attr_unique_id = f"{DOMAIN}_{mac}_connection"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, mac)})

    async def async_added_to_hass(self) -> None:
        """Subscribe to connection changes."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_CONNECTION.format(self._mac), self._handle_connection
            )
        )

    @callback
    def _handle_connection(self) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> str:
        return self._hub.connection_for(self._mac)

    @property
    def extra_state_attributes(self) -> dict:
        return {
            key: value.isoformat() if isinstance(value, datetime) else value
            for key, value in self._hub.diagnostics_for(self._mac).items()
        }
