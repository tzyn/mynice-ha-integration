"""Command selection for Nice accessories."""
from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .api import NiceApiError
from .const import DOMAIN, SIGNAL_CALIBRATION, SIGNAL_COMMAND, SIGNAL_T4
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
    async_add_entities(NiceCommandSelect(hub, door) for door in doors.values())
    async_add_entities(NiceCalibrationSelect(hub, door) for door in doors.values())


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


class NiceCalibrationSelect(SelectEntity, RestoreEntity):
    """Choose which partial-opening commands are calibrated and classified."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "calibration_partial"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, hub: NiceHub, door: dict) -> None:
        self._hub = hub
        self._door = door
        self._attr_unique_id = f"{DOMAIN}_{door['automation_id']}_calibration_partial"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, door["mac"])})

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        state = await self.async_get_last_state()
        if state is not None:
            self._hub.restore_calibration_selection(self._door, state.state)
        for signal in (
            SIGNAL_T4.format(self._hub.entry.entry_id),
            SIGNAL_CALIBRATION.format(self._door["automation_id"]),
        ):
            self.async_on_remove(async_dispatcher_connect(self.hass, signal, self._update))

    @callback
    def _update(self, *_args) -> None:
        self.async_write_ha_state()

    @property
    def options(self) -> list[str]:
        options = self._hub.calibration_options_for(self._door)
        selection = self._hub.calibration_selection_for(self._door)
        if selection not in options:
            return [*options, selection]
        return options

    @property
    def current_option(self) -> str | None:
        return self._hub.calibration_selection_for(self._door)

    @property
    def extra_state_attributes(self) -> dict:
        return {
            "selection_supported": (
                self._hub.calibration_selection_for(self._door)
                in self._hub.calibration_options_for(self._door)
            )
        }

    async def async_select_option(self, option: str) -> None:
        try:
            self._hub.select_calibration(self._door, option)
        except NiceApiError as err:
            raise HomeAssistantError(f"Calibration selection failed: {err}") from err
