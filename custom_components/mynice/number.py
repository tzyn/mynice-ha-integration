"""Threshold for classifying a measured gate opening."""
from __future__ import annotations

import logging

from homeassistant.components.number import NumberMode, RestoreNumber
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import NiceHub
from .position import DEFAULT_THRESHOLD, valid_threshold

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    hub: NiceHub = hass.data[DOMAIN][entry.entry_id]
    doors = {
        door["automation_id"]: door
        for door in hub.doors if door.get("mac") and door.get("creds")
    }
    registry = er.async_get(hass)
    obsolete = {f"{DOMAIN}_{automation_id}_minimum_opening_time" for automation_id in doors}
    for registered in er.async_entries_for_config_entry(registry, entry.entry_id):
        if registered.domain == "number" and registered.platform == DOMAIN and registered.unique_id in obsolete:
            registry.async_remove(registered.entity_id)
    async_add_entities(NiceOpeningThreshold(hub, door) for door in doors.values())


class NiceOpeningThreshold(RestoreNumber):
    """Store the percentage of the reference needed to estimate fully open."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "opening_threshold"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_native_min_value = 1
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX
    _attr_native_value: float = DEFAULT_THRESHOLD

    def __init__(self, hub: NiceHub, door: dict) -> None:
        self._hub = hub
        self._automation_id = door["automation_id"]
        self._attr_unique_id = f"{DOMAIN}_{self._automation_id}_opening_threshold"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, door["mac"])})

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        data = await self.async_get_last_number_data()
        if data is not None and data.native_value is not None:
            value = data.native_value
            if isinstance(value, (int, float)) and valid_threshold(value):
                self._apply(value)
            else:
                _LOGGER.warning("Nice: invalid saved opening threshold for automation %s", self._automation_id)

    def _apply(self, value: float) -> None:
        self._hub.set_opening_threshold(self._automation_id, value)
        self._attr_native_value = value

    async def async_set_native_value(self, value: float) -> None:
        if not valid_threshold(value):
            raise HomeAssistantError("Opening threshold must be between 1 and 100 percent")
        self._apply(value)
        self.async_write_ha_state()
