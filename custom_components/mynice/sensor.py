"""Diagnostic sensor: which path Home Assistant uses to reach the gate."""
from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SIGNAL_AVAILABLE
from .coordinator import MODE_CLOUD, MODE_LOCAL, NiceHub

DISCONNECTED = "disconnected"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add one connection sensor next to every controllable gate."""
    hub: NiceHub = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        NiceConnectionSensor(hub, door) for door in hub.doors if door.get("creds")
    )


class NiceConnectionSensor(SensorEntity):
    """local / cloud / disconnected. Always available, so outages show in history."""

    _attr_has_entity_name = True
    _attr_translation_key = "connection"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [MODE_LOCAL, MODE_CLOUD, DISCONNECTED]
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, hub: NiceHub, door: dict) -> None:
        self._hub = hub
        self._automation_id = door["automation_id"]
        self._attr_unique_id = f"{DOMAIN}_{self._automation_id}_connection"
        # same identifiers as the cover, so both belong to one device
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, door["mac"])})

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_AVAILABLE.format(self._automation_id),
                self._handle_available,
            )
        )

    @callback
    def _handle_available(self, _available: bool) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> str:
        if self._hub.available_for(self._automation_id) and self._hub.mode:
            return self._hub.mode
        return DISCONNECTED
