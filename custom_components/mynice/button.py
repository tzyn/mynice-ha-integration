"""Manual reconnect and command controls for Nice accessories."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import NiceApiError
from .const import (
    DOMAIN, SIGNAL_AVAILABLE, SIGNAL_CALIBRATION, SIGNAL_COMMAND, SIGNAL_OBSTRUCTION,
    SIGNAL_STATE, SIGNAL_T4,
)
from .coordinator import NiceHub


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up reconnect and execute buttons."""
    hub: NiceHub = hass.data[DOMAIN][entry.entry_id]
    doors = {
        door["automation_id"]: door
        for door in hub.doors if door.get("mac") and door.get("creds")
    }
    macs = dict.fromkeys(door["mac"] for door in doors.values())
    async_add_entities(NiceReconnectButton(hub, mac) for mac in macs)
    async_add_entities(NiceExecuteButton(hub, door) for door in doors.values())
    async_add_entities(NiceCalibrationButton(hub, door) for door in doors.values())


class NiceReconnectButton(ButtonEntity):
    """Reconnect the shared account session."""

    _attr_has_entity_name = True
    _attr_translation_key = "reconnect"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:connection"

    def __init__(self, hub: NiceHub, mac: str) -> None:
        self._hub = hub
        self._attr_unique_id = f"{DOMAIN}_{mac}_reconnect"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, mac)})

    async def async_press(self) -> None:
        """Request a reconnect without waiting for the result."""
        try:
            await self._hub.async_reconnect()
        except NiceApiError as err:
            raise HomeAssistantError(f"Reconnect failed: {err}") from err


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
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_T4.format(self._hub.entry.entry_id), self._update
            )
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_AVAILABLE.format(self._door["automation_id"]), self._update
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


class NiceCalibrationButton(ButtonEntity):
    """Start an explicitly requested calibration sequence."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "calibrate"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, hub: NiceHub, door: dict) -> None:
        self._hub = hub
        self._door = door
        self._attr_unique_id = f"{DOMAIN}_{door['automation_id']}_calibrate"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, door["mac"])})

    async def async_added_to_hass(self) -> None:
        automation_id = self._door["automation_id"]
        for signal in (
            SIGNAL_T4.format(self._hub.entry.entry_id),
            SIGNAL_AVAILABLE.format(automation_id),
            SIGNAL_STATE.format(automation_id),
            SIGNAL_OBSTRUCTION.format(automation_id),
            SIGNAL_CALIBRATION.format(automation_id),
        ):
            self.async_on_remove(async_dispatcher_connect(self.hass, signal, self._update))

    @callback
    def _update(self, *_args) -> None:
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return self._hub.calibration_ready_for(self._door)

    async def async_press(self) -> None:
        try:
            await self._hub.async_start_calibration(self._door)
        except NiceApiError as err:
            raise HomeAssistantError(f"Calibration could not start: {err}") from err
