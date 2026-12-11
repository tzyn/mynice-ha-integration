"""Explicit command execution for Nice accessories."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import NiceApiError
from .const import DOMAIN, SIGNAL_AVAILABLE, SIGNAL_COMMAND, SIGNAL_T4
from .coordinator import NiceHub


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up an execute button for each controllable automation."""
    hub: NiceHub = hass.data[DOMAIN][entry.entry_id]
    doors = {
        door["automation_id"]: door
        for door in hub.doors if door.get("mac") and door.get("creds")
    }
    async_add_entities(NiceExecuteButton(hub, door) for door in doors.values())


class NiceExecuteButton(ButtonEntity):
    """Execute the explicitly selected command."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "execute_command"

    def __init__(self, hub: NiceHub, door: dict) -> None:
        self._hub = hub
        self._door = door
        self._attr_unique_id = f"{DOMAIN}_{door['automation_id']}_execute_command"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, door["mac"])})

    async def async_added_to_hass(self) -> None:
        for signal in (
            SIGNAL_T4.format(self._hub.entry.entry_id),
            SIGNAL_AVAILABLE.format(self._door["automation_id"]),
            SIGNAL_COMMAND.format(self._door["automation_id"]),
        ):
            self.async_on_remove(async_dispatcher_connect(self.hass, signal, self._update))

    @callback
    def _update(self, *_args) -> None:
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return (
            self._hub.available_for(self._door["automation_id"])
            and self._hub.selected_command_for(self._door) is not None
        )

    async def async_press(self) -> None:
        try:
            await self._hub.async_execute_command(self._door)
        except NiceApiError as err:
            raise HomeAssistantError(f"Command failed: {err}") from err
