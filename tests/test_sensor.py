"""Tests for connection diagnostic sensors."""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timezone
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from _loader import COMPONENT, binary_sensor, const, coordinator, sensor  # noqa: E402


class ConnectionSensorTests(unittest.IsolatedAsyncioTestCase):
    async def test_reported_gate_status_preserves_raw_state_and_availability(self):
        hub = MagicMock()
        door = {"mac": "A", "automation_id": 1, "creds": {"user": "u"}}
        hub.doors = [door, door]
        hass = MagicMock()
        hass.data = {const.DOMAIN: {"entry": hub}}
        added = []
        await sensor.async_setup_entry(
            hass, MagicMock(entry_id="entry"), lambda entities: added.extend(entities)
        )
        reported = [entity for entity in added if isinstance(entity, sensor.NiceReportedGateStatusSensor)]
        self.assertEqual(len(reported), 1)
        entity = reported[0]
        entity.hass = hass
        entity.async_on_remove = MagicMock()
        entity.async_write_ha_state = MagicMock()
        with patch.object(sensor, "async_dispatcher_connect") as connect:
            await entity.async_added_to_hass()
            self.assertEqual([call.args[1] for call in connect.call_args_list], [
                const.SIGNAL_STATE.format(1), const.SIGNAL_AVAILABLE.format(1)
            ])
            for value in (None, "opening", "stopped", "open", "closed", "closing", "stopping", "other"):
                hub.state_for.return_value = value
                connect.call_args_list[0].args[2](value)
                self.assertEqual(entity.native_value, value)
            hub.available_for.return_value = False
            connect.call_args_list[1].args[2](False)
            self.assertFalse(entity.available)
            hub.available_for.return_value = True
            connect.call_args_list[1].args[2](True)
            self.assertTrue(entity.available)

    async def test_obstruction_sensor_setup_state_and_signals(self):
        hub = MagicMock()
        door = {"mac": "A", "automation_id": 1, "creds": {"user": "u"}}
        hub.doors = [door, door, {"mac": "B", "automation_id": 2, "creds": None}]
        hub.obstruction_for.return_value = None
        hub.available_for.return_value = True
        hass = MagicMock()
        hass.data = {const.DOMAIN: {"entry": hub}}
        added = []
        await binary_sensor.async_setup_entry(
            hass, MagicMock(entry_id="entry"), lambda entities: added.extend(entities)
        )
        self.assertEqual(len(added), 1)
        entity = added[0]
        self.assertEqual(entity._attr_unique_id, "mynice_1_obstruction")
        self.assertEqual(entity._attr_device_info["identifiers"], {(const.DOMAIN, "A")})
        self.assertEqual(entity._attr_device_class, "problem")
        self.assertIsNone(entity.is_on)
        self.assertTrue(entity.available)
        entity.hass = hass
        entity.async_on_remove = MagicMock()
        entity.async_write_ha_state = MagicMock()
        with patch.object(binary_sensor, "async_dispatcher_connect") as connect:
            await entity.async_added_to_hass()
            self.assertEqual(
                [call.args[1] for call in connect.call_args_list],
                [const.SIGNAL_OBSTRUCTION.format(1), const.SIGNAL_AVAILABLE.format(1)],
            )
            hub.obstruction_for.return_value = True
            connect.call_args_list[0].args[2]()
            self.assertTrue(entity.is_on)
            hub.available_for.return_value = False
            connect.call_args_list[1].args[2](False)
            self.assertFalse(entity.available)
            self.assertEqual(entity.async_write_ha_state.call_count, 2)

    async def test_diagnostics_are_created_once_per_controllable_accessory(self):
        hub = MagicMock()
        hub.doors = [
            {"mac": "A", "automation_id": 1, "creds": {"user": "u"}},
            {"mac": "A", "automation_id": 1, "creds": {"user": "u"}},
            {"mac": "B", "automation_id": 2, "creds": {"user": "u"}},
            {"mac": "C", "automation_id": 3, "creds": None},
        ]
        hass = MagicMock()
        hass.data = {const.DOMAIN: {"entry": hub}}
        entry = MagicMock(entry_id="entry")
        added = []
        await sensor.async_setup_entry(hass, entry, lambda entities: added.extend(entities))
        real_hub = coordinator.NiceHub(MagicMock(), MagicMock(), None, [])
        self.assertEqual(
            set(sensor.DIAGNOSTIC_KEYS),
            set(real_hub.diagnostics_for("A")) - {"last_status_received"},
        )
        for mac in ("A", "B"):
            entities = [entity for entity in added if getattr(entity, "_mac", None) == mac]
            self.assertEqual(len(entities), 1 + len(sensor.DIAGNOSTIC_KEYS))
            self.assertEqual(
                {entity._attr_unique_id for entity in entities},
                {f"mynice_{mac}_{key}" for key in ("connection", *sensor.DIAGNOSTIC_KEYS)},
            )
            self.assertTrue(all(
                entity._attr_device_info["identifiers"] == {(const.DOMAIN, mac)}
                for entity in entities
            ))
        self.assertFalse(any(getattr(entity, "_mac", None) == "C" for entity in added))

    async def test_obsolete_status_sensor_is_removed_from_registry(self):
        hub = MagicMock()
        hub.doors = [{"mac": "A", "automation_id": 1, "creds": {"user": "u"}}]
        hass = MagicMock()
        hass.data = {const.DOMAIN: {"entry": hub}}
        registry = MagicMock()
        entries = [
            MagicMock(domain="sensor", platform=const.DOMAIN,
                      unique_id="mynice_A_last_status_received", entity_id="sensor.renamed"),
            MagicMock(domain="sensor", platform=const.DOMAIN,
                      unique_id="mynice_A_connected_since", entity_id="sensor.keep"),
            MagicMock(domain="sensor", platform="other",
                      unique_id="mynice_A_last_status_received", entity_id="sensor.other"),
        ]
        with patch.object(sensor.er, "async_get", return_value=registry), patch.object(
            sensor.er, "async_entries_for_config_entry", return_value=entries
        ):
            await sensor.async_setup_entry(
                hass, MagicMock(entry_id="entry"), lambda entities: list(entities)
            )
        registry.async_remove.assert_called_once_with("sensor.renamed")

    async def test_calibration_time_ids_are_migrated(self):
        hub = MagicMock()
        hub.doors = [{"mac": "A", "automation_id": 1, "creds": {"user": "u"}}]
        hass = MagicMock()
        hass.data = {const.DOMAIN: {"entry": hub}}
        registry = MagicMock()
        entries = [
            MagicMock(domain="sensor", platform=const.DOMAIN,
                      unique_id="mynice_1_calibration_full_reference", entity_id="sensor.old_open"),
            MagicMock(domain="sensor", platform=const.DOMAIN,
                      unique_id="mynice_1_calibration_closing_time", entity_id="sensor.old_close"),
            MagicMock(domain="sensor", platform="other",
                      unique_id="mynice_1_calibration_full_reference", entity_id="sensor.other"),
        ]
        with patch.object(sensor.er, "async_get", return_value=registry), patch.object(
            sensor.er, "async_entries_for_config_entry", return_value=entries
        ):
            await sensor.async_setup_entry(
                hass, MagicMock(entry_id="entry"), lambda entities: list(entities)
            )
        self.assertEqual(registry.async_update_entity.call_count, 2)
        registry.async_update_entity.assert_any_call(
            "sensor.old_open",
            new_unique_id="mynice_1_calibration_full_opening_time",
            new_entity_id="sensor.mynice_1_full_opening_time_calibrated",
        )
        registry.async_update_entity.assert_any_call(
            "sensor.old_close",
            new_unique_id="mynice_1_calibration_full_closing_time",
            new_entity_id="sensor.mynice_1_full_closing_time_calibrated",
        )
        registry.async_remove.assert_not_called()

    async def test_calibration_id_conflict_is_reported(self):
        hub = MagicMock()
        hub.doors = [{"mac": "A", "automation_id": 1, "creds": {"user": "u"}}]
        hass = MagicMock()
        hass.data = {const.DOMAIN: {"entry": hub}}
        registry = MagicMock()
        registry.async_update_entity.side_effect = ValueError("Entity with this ID is already registered")
        entry = MagicMock(domain="sensor", platform=const.DOMAIN,
                          unique_id="mynice_1_calibration_full_reference", entity_id="sensor.old")
        with patch.object(sensor.er, "async_get", return_value=registry), patch.object(
            sensor.er, "async_entries_for_config_entry", return_value=[entry]
        ):
            with self.assertRaisesRegex(ValueError, "already registered"):
                await sensor.async_setup_entry(
                    hass, MagicMock(entry_id="entry"), lambda entities: list(entities)
                )
        registry.async_remove.assert_not_called()

    async def test_sensor_reads_status_and_subscribes_to_updates(self):
        hub = MagicMock()
        hub.connection_for.return_value = "disconnected"
        timestamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
        hub.diagnostics_for.return_value = {"last_status_received": timestamp}
        entity = sensor.NiceConnectionSensor(hub, "A")
        entity.hass = MagicMock()
        entity.async_on_remove = MagicMock()
        entity.async_write_ha_state = MagicMock()
        with patch.object(sensor, "async_dispatcher_connect") as connect:
            await entity.async_added_to_hass()
            self.assertEqual(connect.call_args.args[1], const.SIGNAL_CONNECTION.format("A"))
            self.assertEqual(entity.native_value, "disconnected")
            self.assertEqual(entity.extra_state_attributes,
                             {"last_status_received": timestamp.isoformat()})
            hub.diagnostics_for.assert_called_with("A")
            hub.connection_for.return_value = "local"
            connect.call_args.args[2]()
            entity.async_write_ha_state.assert_called_once()
            self.assertEqual(entity.native_value, "local")

    async def test_diagnostic_entities_publish_typed_values_and_updates(self):
        hub = MagicMock()
        timestamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
        hub.diagnostics_for.return_value = {
            "connected_since": timestamp,
            "session_duration_seconds": 30,
            "last_local_result": None,
        }
        status = sensor.NiceDiagnosticSensor(hub, "A", "connected_since")
        duration = sensor.NiceDiagnosticSensor(hub, "A", "session_duration_seconds")
        result = sensor.NiceDiagnosticSensor(hub, "A", "last_local_result")
        self.assertEqual(status.native_value, timestamp)
        self.assertEqual(status._attr_device_class, "timestamp")
        self.assertEqual(duration.native_value, 30)
        self.assertEqual(duration._attr_native_unit_of_measurement, "s")
        self.assertIsNone(result.native_value)
        status.hass = MagicMock()
        status.async_on_remove = MagicMock()
        status.async_write_ha_state = MagicMock()
        with patch.object(sensor, "async_dispatcher_connect") as connect:
            await status.async_added_to_hass()
            self.assertEqual(connect.call_args.args[1], const.SIGNAL_CONNECTION.format("A"))
            hub.diagnostics_for.return_value["connected_since"] = None
            connect.call_args.args[2]()
            status.async_write_ha_state.assert_called_once()
            self.assertIsNone(status.native_value)

    def test_all_diagnostics_have_translations(self):
        for path in (COMPONENT / "strings.json", COMPONENT / "translations/en.json",
                     COMPONENT / "translations/sk.json"):
            translations = json.loads(path.read_text())["entity"]["sensor"]
            self.assertEqual(set(translations["reported_gate_status"]["state"]), {
                "open", "closed", "opening", "closing", "stopping", "stopped",
            })
            for key in sensor.DIAGNOSTIC_KEYS:
                self.assertIn("name", translations[key])
                if key in sensor.ENUM_OPTIONS:
                    self.assertEqual(set(translations[key]["state"]),
                                     set(sensor.ENUM_OPTIONS[key]))
