"""Optional minimum opening time for estimated gate state."""
from __future__ import annotations

import logging

from homeassistant.components.number import NumberMode, RestoreNumber
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import NiceHub
from .position import MAX_OPENING_TIME, MIN_OPENING_TIME, valid_opening_time

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up one minimum opening time per controllable automation."""
    hub: NiceHub = hass.data[DOMAIN][entry.entry_id]
    doors = {
        door["automation_id"]: door
        for door in hub.doors if door.get("mac") and door.get("creds")
    }
    async_add_entities(NiceOpeningTime(hub, door) for door in doors.values())


class NiceOpeningTime(RestoreNumber):
    """Store the optional minimum time for a full opening."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "minimum_opening_time"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_native_min_value = MIN_OPENING_TIME
    _attr_native_max_value = MAX_OPENING_TIME
    _attr_native_step = 0.1
    _attr_mode = NumberMode.BOX
    _attr_native_value: float | None = 0.0

    def __init__(self, hub: NiceHub, door: dict) -> None:
        self._hub = hub
        self._automation_id = door["automation_id"]
        self._attr_unique_id = f"{DOMAIN}_{self._automation_id}_minimum_opening_time"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, door["mac"])})

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        data = await self.async_get_last_number_data()
        if data is not None and data.native_value is not None:
            if valid_opening_time(data.native_value):
                self._apply(data.native_value)
            else:
                _LOGGER.warning("Nice: invalid saved opening time for automation %s", self._automation_id)

    def _apply(self, value: float) -> None:
        self._hub.set_minimum_opening_time(self._automation_id, value)
        self._attr_native_value = value

    async def async_set_native_value(self, value: float) -> None:
        if not valid_opening_time(value):
            raise HomeAssistantError("Minimum opening time must be between 0 and 600 seconds")
        self._apply(value)
        self.async_write_ha_state()
