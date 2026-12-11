"""The diagnostic connection sensor and the command log line."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).parent))
from _loader import coordinator, sensor  # noqa: E402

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
