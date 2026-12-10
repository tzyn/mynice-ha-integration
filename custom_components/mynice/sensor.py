"""Connection diagnostics for Nice accessories."""
from __future__ import annotations

from datetime import datetime
import logging
from typing import Literal

from homeassistant.components.sensor import RestoreSensor, SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    DOMAIN, SIGNAL_AVAILABLE, SIGNAL_CALIBRATION, SIGNAL_CONNECTION, SIGNAL_POSITION_ESTIMATE,
    SIGNAL_STATE,
)
from .coordinator import NiceHub
from .position import valid_opening_time

_LOGGER = logging.getLogger(__name__)
DIAGNOSTIC_KEYS = (
    "local_ip",
    "t4_capabilities",
    "local_control",
    "connected_since",
    "session_duration_seconds",
    "last_disconnect_at",
    "last_disconnect_reason",
    "suspected_app_takeovers",
    "next_reconnect",
    "retry_delay_seconds",
    "last_local_attempt",
    "last_local_result",
    "last_local_failure_at",
    "last_local_failure",
    "consecutive_local_failures",
    "next_local_retry",
    "last_cloud_api_success",
    "last_cloud_api_error_at",
    "last_cloud_api_error",
    "cloud_token_expires",
)
TIMESTAMP_KEYS = frozenset({
    "connected_since",
    "last_disconnect_at",
    "next_reconnect",
    "last_local_attempt",
    "last_local_failure_at",
    "next_local_retry",
    "last_cloud_api_success",
    "last_cloud_api_error_at",
    "cloud_token_expires",
})
DURATION_KEYS = frozenset({"session_duration_seconds", "retry_delay_seconds"})
ENUM_OPTIONS = {
    "t4_capabilities": ["unknown", "reported"],
    "local_control": ["enabled", "multiple_accessories", "not_configured"],
    "last_local_result": ["in_progress", "connected", "failed"],
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up connection and diagnostic sensors for each accessory."""
    hub: NiceHub = hass.data[DOMAIN][entry.entry_id]
    automation_doors = {
        door["automation_id"]: door
        for door in hub.doors if door.get("mac") and door.get("creds")
    }
    obsolete_times = {
        f"{DOMAIN}_{automation_id}_calibration_{action}"
        for automation_id in automation_doors
        for action in ("full_open", "partial_open_1", "partial_open_2", "partial_open_3")
    }
    renamed_times = {
        f"{DOMAIN}_{automation_id}_{old_key}": (
            f"{DOMAIN}_{automation_id}_calibration_full_{direction}_time",
            f"sensor.{DOMAIN}_{automation_id}_full_{direction}_time_calibrated",
        )
        for automation_id in automation_doors
        for old_key, direction in (
            ("calibration_full_reference", "opening"),
            ("calibration_closing_time", "closing"),
        )
    }
    registry = er.async_get(hass)
    for registered in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (
            registered.domain == "sensor"
            and registered.platform == DOMAIN
            and (
                registered.unique_id in obsolete_times
                or (
                    registered.unique_id.startswith(f"{DOMAIN}_")
                    and registered.unique_id.endswith("_last_status_received")
                )
            )
        ):
            registry.async_remove(registered.entity_id)
        elif (
            registered.domain == "sensor"
            and registered.platform == DOMAIN
            and registered.unique_id in renamed_times
        ):
            unique_id, entity_id = renamed_times[registered.unique_id]
            registry.async_update_entity(
                registered.entity_id, new_unique_id=unique_id, new_entity_id=entity_id
            )
    doors = {door["mac"]: door for door in hub.doors if door.get("mac") and door.get("creds")}
    async_add_entities(
        entity
        for mac in doors
        for entity in (
            NiceConnectionSensor(hub, mac),
            *(NiceDiagnosticSensor(hub, mac, key) for key in DIAGNOSTIC_KEYS),
        )
    )
    async_add_entities(NicePositionEstimateSensor(hub, door) for door in automation_doors.values())
    async_add_entities(
        entity
        for door in automation_doors.values()
        for entity in (
            NiceReportedGateStatusSensor(hub, door),
            NiceCalibrationStatusSensor(hub, door),
            NiceCalibrationTimeSensor(hub, door),
            NiceCalibrationTimeSensor(hub, door, "closing"),
        )
    )


class NiceReportedGateStatusSensor(SensorEntity):
    """Expose the controller status without the cover's open/stopped mapping."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "reported_gate_status"

    def __init__(self, hub: NiceHub, door: dict) -> None:
        self._hub = hub
        self._automation_id = door["automation_id"]
        self._attr_unique_id = f"{DOMAIN}_{self._automation_id}_reported_gate_status"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, door["mac"])})

    async def async_added_to_hass(self) -> None:
        for signal in (SIGNAL_STATE, SIGNAL_AVAILABLE):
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
    def native_value(self) -> str | None:
        return self._hub.state_for(self._automation_id)


class NicePositionEstimateSensor(SensorEntity):
    """Classify a gate's position using commands and observed movement."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "estimated_gate_state"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["partially_open", "fully_open"]

    def __init__(self, hub: NiceHub, door: dict) -> None:
        self._hub = hub
        self._automation_id = door["automation_id"]
        self._attr_unique_id = f"{DOMAIN}_{self._automation_id}_estimated_gate_state"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, door["mac"])})

    async def async_added_to_hass(self) -> None:
        for signal in (SIGNAL_POSITION_ESTIMATE, SIGNAL_AVAILABLE):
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
    def native_value(self) -> str | None:
        return self._hub.position_estimate_for(self._automation_id)


class NiceCalibrationStatusSensor(SensorEntity):
    """Report calibration progress and failures."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "calibration_status"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["idle", "running", "completed", "failed"]

    def __init__(self, hub: NiceHub, door: dict) -> None:
        self._hub = hub
        self._automation_id = door["automation_id"]
        self._attr_unique_id = f"{DOMAIN}_{self._automation_id}_calibration_status"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, door["mac"])})

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_CALIBRATION.format(self._automation_id), self._update
            )
        )

    @callback
    def _update(self, *_args) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> str:
        return self._hub.calibration_status_for(self._automation_id)

    @property
    def extra_state_attributes(self) -> dict:
        return {"error": self._hub.calibration_error_for(self._automation_id)}


class NiceCalibrationTimeSensor(RestoreSensor):
    """Show and restore a measured calibration time."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_suggested_display_precision = 1

    def __init__(
        self, hub: NiceHub, door: dict, direction: Literal["opening", "closing"] = "opening"
    ) -> None:
        self._hub = hub
        self._automation_id = door["automation_id"]
        self._direction = direction
        key = f"calibration_full_{direction}_time"
        self._attr_translation_key = key
        self._attr_unique_id = f"{DOMAIN}_{self._automation_id}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, door["mac"])})

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        data = await self.async_get_last_sensor_data()
        if data is not None and data.native_value is not None:
            value = data.native_value
            if isinstance(value, (int, float)) and valid_opening_time(value):
                if self._direction == "opening":
                    self._hub.restore_calibration_time(self._automation_id, float(value))
                else:
                    self._hub.restore_calibration_closing_time(self._automation_id, float(value))
            else:
                _LOGGER.warning("Nice: invalid saved calibration time for automation %s", self._automation_id)
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_CALIBRATION.format(self._automation_id), self._update
            )
        )

    @callback
    def _update(self, *_args) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> float | None:
        if self._direction == "opening":
            return self._hub.calibration_time_for(self._automation_id)
        return self._hub.calibration_closing_time_for(self._automation_id)


class NiceConnectionEntity(SensorEntity):
    """A diagnostic entity associated with a Nice accessory."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, hub: NiceHub, mac: str, key: str) -> None:
        self._hub = hub
        self._mac = mac
        self._attr_unique_id = f"{DOMAIN}_{mac}_{key}"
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


class NiceConnectionSensor(NiceConnectionEntity):
    """Show the currently active connection route for an accessory."""

    _attr_translation_key = "connection"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["local", "cloud", "disconnected"]

    def __init__(self, hub: NiceHub, mac: str) -> None:
        super().__init__(hub, mac, "connection")

    @property
    def native_value(self) -> str:
        return self._hub.connection_for(self._mac)

    @property
    def extra_state_attributes(self) -> dict:
        return {
            key: value.isoformat() if isinstance(value, datetime) else value
            for key, value in self._hub.diagnostics_for(self._mac).items()
        }


class NiceDiagnosticSensor(NiceConnectionEntity):
    """Expose one diagnostic value in the device overview."""

    def __init__(self, hub: NiceHub, mac: str, key: str) -> None:
        super().__init__(hub, mac, key)
        self._key = key
        self._attr_translation_key = key
        if key in TIMESTAMP_KEYS:
            self._attr_device_class = SensorDeviceClass.TIMESTAMP
        elif key in DURATION_KEYS:
            self._attr_device_class = SensorDeviceClass.DURATION
            self._attr_native_unit_of_measurement = UnitOfTime.SECONDS
        elif key in ENUM_OPTIONS:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = ENUM_OPTIONS[key]

    @property
    def native_value(self) -> datetime | str | int | float | None:
        return self._hub.diagnostics_for(self._mac)[self._key]
