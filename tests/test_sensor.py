"""Tests for connection diagnostic sensors."""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from _loader import const, sensor  # noqa: E402


class ConnectionSensorTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_sensor_per_controllable_accessory(self):
        hub = MagicMock()
        hub.doors = [
            {"mac": "A", "creds": {"user": "u"}},
            {"mac": "A", "creds": {"user": "u"}},
            {"mac": "B", "creds": {"user": "u"}},
            {"mac": "C", "creds": None},
        ]
        hass = MagicMock()
        hass.data = {const.DOMAIN: {"entry": hub}}
        entry = MagicMock(entry_id="entry")
        added = []
        await sensor.async_setup_entry(hass, entry, lambda entities: added.extend(entities))
        self.assertEqual([entity._attr_unique_id for entity in added],
                         ["mynice_A_connection", "mynice_B_connection"])
        self.assertEqual(added[0]._attr_device_info["identifiers"], {(const.DOMAIN, "A")})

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
