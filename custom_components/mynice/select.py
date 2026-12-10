"""Command selection for Nice accessories."""
from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import NiceApiError
from .const import DOMAIN, SIGNAL_COMMAND, SIGNAL_T4
from .coordinator import NiceHub


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up one command selector for each controllable automation."""
    hub: NiceHub = hass.data[DOMAIN][entry.entry_id]
    doors = {
        door["automation_id"]: door
        for door in hub.doors if door.get("mac") and door.get("creds")
    }
    registry = er.async_get(hass)
    obsolete = {f"{DOMAIN}_{automation_id}_calibration_partial" for automation_id in doors}
    for registered in er.async_entries_for_config_entry(registry, entry.entry_id):
        if registered.domain == "select" and registered.platform == DOMAIN and registered.unique_id in obsolete:
            registry.async_remove(registered.entity_id)
    async_add_entities(NiceCommandSelect(hub, door) for door in doors.values())


class NiceCommandSelect(SelectEntity):
    """Select a command without sending it."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "command"

    def __init__(self, hub: NiceHub, door: dict) -> None:
        self._hub = hub
        self._door = door
        self._attr_unique_id = f"{DOMAIN}_{door['automation_id']}_command"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, door["mac"])})

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_T4.format(self._hub.entry.entry_id), self._update
            )
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_COMMAND.format(self._door["automation_id"]), self._update
            )
        )

    @callback
    def _update(self, *_args) -> None:
        self.async_write_ha_state()

    @property
    def options(self) -> list[str]:
        return self._hub.command_options_for(self._door)

    @property
    def current_option(self) -> str | None:
        return self._hub.selected_command_for(self._door)

    async def async_select_option(self, option: str) -> None:
        try:
            self._hub.select_command(self._door, option)
        except NiceApiError as err:
            raise HomeAssistantError(f"Command selection failed: {err}") from err
