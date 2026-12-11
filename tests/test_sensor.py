"""The diagnostic connection sensor and the command log line."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from _loader import COMPONENT, binary_sensor, const, coordinator, sensor  # noqa: E402

DOOR = {"automation_id": 7, "device_id": "1", "mac": "gate-mac",
        "creds": {"user": "u", "password": "00", "controller": "c"}}


class ConnectionSensorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.hub = coordinator.NiceHub(MagicMock(), MagicMock(), None, [DOOR])
        self.entity = sensor.NiceConnectionSensor(self.hub, DOOR)

    def test_it_is_a_diagnostic_entity_of_the_gate_device(self):
        self.assertEqual(self.entity._attr_unique_id, "mynice_7_connection")
        self.assertEqual(self.entity._attr_entity_category, "diagnostic")
        self.assertEqual(self.entity._attr_device_info["identifiers"], {("mynice", "gate-mac")})

    def test_reports_the_path_in_use_or_disconnected(self):
        self.assertEqual(self.entity.native_value, "disconnected")
        for mode in ("local", "cloud"):
            self.hub.mode = mode
            self.hub._available[7] = True
            self.assertEqual(self.entity.native_value, mode)
        self.hub._available[7] = False
        self.assertEqual(self.entity.native_value, "disconnected")
        self.assertIn(self.entity.native_value, self.entity._attr_options)


class GateSensorTests(unittest.IsolatedAsyncioTestCase):
    async def test_reported_gate_state_setup_updates_and_availability(self):
        hub = MagicMock()
        hub.doors = [DOOR, DOOR, {**DOOR, "automation_id": 8, "creds": None}]
        hass = MagicMock()
        hass.data = {const.DOMAIN: {"entry": hub}}
        added = []
        await sensor.async_setup_entry(hass, MagicMock(entry_id="entry"), added.extend)
        reported = [entity for entity in added if isinstance(entity, sensor.NiceReportedGateStateSensor)]
        self.assertEqual(len(reported), 1)
        entity = reported[0]
        self.assertEqual(entity._attr_unique_id, "mynice_7_reported_gate_state")
        self.assertEqual(entity._attr_device_info["identifiers"], {(const.DOMAIN, "gate-mac")})
        entity.hass = hass
        entity.async_on_remove = MagicMock()
        entity.async_write_ha_state = MagicMock()
        with patch.object(sensor, "async_dispatcher_connect") as connect:
            await entity.async_added_to_hass()
            self.assertEqual([call.args[1] for call in connect.call_args_list],
                             [const.SIGNAL_STATE.format(7), const.SIGNAL_AVAILABLE.format(7)])
            for value in (None, "closed", "opening", "open", "closing", "stopped", "unexpected"):
                hub.state_for.return_value = value
                connect.call_args_list[0].args[2](value)
                self.assertEqual(entity.native_value, value)
            hub.available_for.return_value = False
            connect.call_args_list[1].args[2](False)
            self.assertFalse(entity.available)

    async def test_obstruction_sensor_setup_updates_and_availability(self):
        hub = MagicMock()
        hub.doors = [DOOR, DOOR, {**DOOR, "automation_id": 8, "creds": None}]
        hass = MagicMock()
        hass.data = {const.DOMAIN: {"entry": hub}}
        added = []
        await binary_sensor.async_setup_entry(hass, MagicMock(entry_id="entry"), added.extend)
        self.assertEqual(len(added), 1)
        entity = added[0]
        self.assertEqual(entity._attr_unique_id, "mynice_7_obstruction")
        self.assertEqual(entity._attr_device_info["identifiers"], {(const.DOMAIN, "gate-mac")})
        self.assertEqual(entity._attr_device_class, "problem")
        entity.hass = hass
        entity.async_on_remove = MagicMock()
        entity.async_write_ha_state = MagicMock()
        with patch.object(binary_sensor, "async_dispatcher_connect") as connect:
            await entity.async_added_to_hass()
            self.assertEqual([call.args[1] for call in connect.call_args_list],
                             [const.SIGNAL_OBSTRUCTION.format(7), const.SIGNAL_AVAILABLE.format(7)])
            for value in (None, False, True):
                hub.obstruction_for.return_value = value
                connect.call_args_list[0].args[2]()
                self.assertIs(entity.is_on, value)
            hub.available_for.return_value = False
            connect.call_args_list[1].args[2](False)
            self.assertFalse(entity.available)

    def test_gate_sensor_translations(self):
        for path in (COMPONENT / "strings.json", COMPONENT / "translations/en.json",
                     COMPONENT / "translations/sk.json"):
            translations = json.loads(path.read_text())["entity"]
            self.assertEqual(set(translations["sensor"]["reported_gate_state"]["state"]),
                             {"open", "closed", "opening", "closing", "stopped"})
            self.assertIn("name", translations["binary_sensor"]["obstruction"])
            self.assertEqual(set(translations["binary_sensor"]["obstruction"]["state"]),
                             {"on", "off"})
        for path in (COMPONENT / "strings.json", COMPONENT / "translations/en.json"):
            states = json.loads(path.read_text())["entity"]["binary_sensor"]["obstruction"]["state"]
            self.assertEqual(states, {"on": "Blocked", "off": "Clear"})


class CommandLogTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_command_logs_the_path_it_uses(self):
        hub = coordinator.NiceHub(MagicMock(), MagicMock(), None, [DOOR])
        hub.mode = "local"
        hub._client = MagicMock()
        hub._client.send_change = AsyncMock()
        with self.assertLogs("mynice_under_test.coordinator", "DEBUG") as logs:
            await hub.async_door_action(DOOR, "open")
        self.assertIn("sending open to gate-mac via the local path", logs.output[0])


if __name__ == "__main__":
    unittest.main()
