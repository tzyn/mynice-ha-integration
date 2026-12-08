"""Tests for command-based gate-state estimates."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from _loader import HomeAssistantError, api, const, coordinator, dispatch, number, position, sensor  # noqa: E402


class PositionEstimateTests(unittest.TestCase):
    def setUp(self):
        self.estimate = position.GatePositionEstimate()

    def test_requires_command_and_observed_movement(self):
        for status in ("closed", "opening", "open", "stopped"):
            self.estimate.update(status, 1)
            self.assertIsNone(self.estimate.value)
        generation = self.estimate.begin("full", 2, False)
        self.estimate.finish(generation, True)
        self.estimate.update("open", 3)
        self.assertIsNone(self.estimate.value)
        self.estimate.update("opening", 4)
        self.estimate.update("open", 5)
        self.assertEqual(self.estimate.value, "fully_open")
        self.estimate.update("closing", 6)
        self.assertIsNone(self.estimate.value)

    def test_partial_and_optional_full_time(self):
        self.estimate.set_minimum_opening_time(10)
        for target, duration, status, expected in (
            ("full", 9, "open", None),
            ("full", 10, "open", "fully_open"),
            ("full", 11, "stopped", None),
            ("partial", 1, "stopped", None),
            ("partial", 1, "open", "partially_open"),
        ):
            generation = self.estimate.begin(target, 0, False)
            self.estimate.finish(generation, True)
            self.estimate.update("opening", 1)
            self.estimate.update(status, 1 + duration)
            self.assertEqual(self.estimate.value, expected)

    def test_interruption_failure_and_stale_command_clear_estimate(self):
        for interrupt in ("obstruction", "closing", "stop", "disconnect", "timeout"):
            estimate = position.GatePositionEstimate()
            generation = estimate.begin("full", 0, False)
            estimate.finish(generation, True)
            if interrupt != "timeout":
                estimate.update("opening", 1)
            if interrupt == "obstruction":
                estimate.obstruction(True)
            elif interrupt == "closing":
                estimate.update("closing", 2)
            elif interrupt == "stop":
                estimate.begin(None, 2, False)
            elif interrupt == "disconnect":
                estimate.reset()
            else:
                estimate.update("opening", position.START_TIMEOUT + 1)
            estimate.update("open", 10)
            self.assertIsNone(estimate.value, interrupt)

    def test_events_during_send_and_overlapping_commands(self):
        first = self.estimate.begin("full", 0, False)
        self.estimate.update("opening", 1)
        self.estimate.update("open", 2)
        self.assertIsNone(self.estimate.value)
        self.estimate.finish(first, True)
        self.assertEqual(self.estimate.value, "fully_open")
        first = self.estimate.begin("full", 3, False)
        second = self.estimate.begin("partial", 4, False)
        self.estimate.finish(first, False)
        self.estimate.update("opening", 5)
        self.estimate.update("open", 6)
        self.estimate.finish(second, True)
        self.assertEqual(self.estimate.value, "partially_open")
        failed = self.estimate.begin("full", 7, False)
        self.estimate.update("opening", 8)
        self.estimate.update("open", 9)
        self.estimate.finish(failed, False)
        self.assertIsNone(self.estimate.value)

    def test_stopped_invalidates_partial_estimate_and_pending_command(self):
        generation = self.estimate.begin("partial", 0, False)
        self.estimate.finish(generation, True)
        self.estimate.update("opening", 1)
        self.estimate.update("open", 2)
        self.assertEqual(self.estimate.value, "partially_open")
        self.estimate.update("stopped", 3)
        self.assertIsNone(self.estimate.value)
        generation = self.estimate.begin("partial", 4, False)
        self.estimate.finish(generation, True)
        self.estimate.update("stopped", 5)
        self.estimate.update("opening", 6)
        self.estimate.update("open", 7)
        self.assertIsNone(self.estimate.value)

    def test_repeated_terminal_does_not_extend_opening_time(self):
        self.estimate.set_minimum_opening_time(10)
        generation = self.estimate.begin("full", 0, False)
        self.estimate.update("opening", 1)
        self.estimate.update("open", 5)
        self.estimate.update("open", 15)
        self.estimate.finish(generation, True)
        self.assertIsNone(self.estimate.value)


class PositionEntityTests(unittest.IsolatedAsyncioTestCase):
    async def test_calibration_setup_restore_and_validation(self):
        door = {"mac": "A", "automation_id": 1, "creds": {"user": "u"}}
        hub = MagicMock()
        hub.doors = [door, door, {"mac": "B", "automation_id": 2, "creds": None}]
        hass = MagicMock()
        hass.data = {const.DOMAIN: {"entry": hub}}
        added = []
        await number.async_setup_entry(
            hass, MagicMock(entry_id="entry"), lambda entities: added.extend(entities)
        )
        self.assertEqual(len(added), 1)
        entity = added[0]
        self.assertEqual(entity._attr_unique_id, "mynice_1_minimum_opening_time")
        self.assertEqual(entity._attr_device_info["identifiers"], {(const.DOMAIN, "A")})
        entity.async_get_last_number_data = AsyncMock(return_value=SimpleNamespace(native_value=25.5))
        entity.async_write_ha_state = MagicMock()
        await entity.async_added_to_hass()
        hub.set_minimum_opening_time.assert_called_once_with(1, 25.5)
        self.assertEqual(entity._attr_native_value, 25.5)
        await entity.async_set_native_value(30)
        self.assertEqual(entity._attr_native_value, 30)
        hub.set_minimum_opening_time.assert_called_with(1, 30)
        for invalid in (-1, 601, float("nan"), float("inf")):
            with self.assertRaises(HomeAssistantError):
                await entity.async_set_native_value(invalid)
        self.assertEqual(entity._attr_native_value, 30)
        await entity.async_set_native_value(0)
        self.assertEqual(entity._attr_native_value, 0)

    async def test_sensor_reads_hub_and_subscribes(self):
        hub = MagicMock()
        door = {"mac": "A", "automation_id": 1, "creds": {"user": "u"}}
        hub.doors = [door, door]
        hub.available_for.return_value = True
        hub.position_estimate_for.return_value = None
        hass = MagicMock()
        hass.data = {const.DOMAIN: {"entry": hub}}
        added = []
        await sensor.async_setup_entry(
            hass, MagicMock(entry_id="entry"), lambda entities: added.extend(entities)
        )
        estimates = [entity for entity in added if isinstance(entity, sensor.NicePositionEstimateSensor)]
        self.assertEqual(len(estimates), 1)
        entity = estimates[0]
        self.assertEqual(entity._attr_unique_id, "mynice_1_estimated_gate_state")
        entity.hass = hass
        entity.async_on_remove = MagicMock()
        entity.async_write_ha_state = MagicMock()
        with patch.object(sensor, "async_dispatcher_connect") as connect:
            await entity.async_added_to_hass()
            self.assertEqual([call.args[1] for call in connect.call_args_list], [
                const.SIGNAL_POSITION_ESTIMATE.format(1), const.SIGNAL_AVAILABLE.format(1)
            ])
            self.assertIsNone(entity.native_value)
            hub.position_estimate_for.return_value = "partially_open"
            connect.call_args_list[0].args[2]()
            self.assertEqual(entity.native_value, "partially_open")
            hub.available_for.return_value = False
            connect.call_args_list[1].args[2](False)
            self.assertFalse(entity.available)
            self.assertEqual(entity.async_write_ha_state.call_count, 2)

    async def test_hub_tracks_independently_and_invalidates_on_disconnect(self):
        doors = [
            {"mac": "A", "device_id": "1", "automation_id": 1, "creds": {"user": "u"}},
            {"mac": "A", "device_id": "2", "automation_id": 2, "creds": {"user": "u"}},
        ]
        hub = coordinator.NiceHub(MagicMock(), MagicMock(), None, doors)
        hub._client = MagicMock()
        hub._client.connected = True
        hub._client.has_session.return_value = True
        hub._client.send_change = AsyncMock()
        hub._client.send_t4_change = AsyncMock()
        hub._t4_allowed["A"] = {"2": 1 << 5}
        await hub.async_door_action(doors[0], "open")
        await hub.async_t4_action(doors[1], "partial_open_1")
        hub._publish("A", {"1": "opening", "2": "opening"})
        hub._publish("A", {"1": "open", "2": "open"})
        self.assertEqual(hub.position_estimate_for(1), "fully_open")
        self.assertEqual(hub.position_estimate_for(2), "partially_open")
        dispatch.assert_any_call(hub.hass, const.SIGNAL_POSITION_ESTIMATE.format(1))
        hub._client.send_change.side_effect = api.NiceApiError("send failed")
        with self.assertRaises(api.NiceApiError):
            await hub.async_door_action(doors[0], "open")
        self.assertIsNone(hub.position_estimate_for(1))
        self.assertEqual(hub.position_estimate_for(2), "partially_open")
        hub._set_available("A", False)
        self.assertIsNone(hub.position_estimate_for(1))
        self.assertIsNone(hub.position_estimate_for(2))

    async def test_remote_open_stop_and_non_motion_command(self):
        door = {"mac": "A", "device_id": "1", "automation_id": 1, "creds": {"user": "u"}}
        hub = coordinator.NiceHub(MagicMock(), MagicMock(), None, [door])
        hub._client = MagicMock()
        hub._client.connected = True
        hub._client.has_session.return_value = True
        hub._client.send_change = AsyncMock()
        hub._client.send_t4_change = AsyncMock()
        hub._t4_allowed["A"] = {"1": (1 << 3) | (1 << 17)}
        await hub.async_t4_action(door, "remote_open")
        hub._publish("A", {"1": "opening"})
        hub._publish("A", {"1": "open"})
        self.assertEqual(hub.position_estimate_for(1), "fully_open")
        await hub.async_t4_action(door, "courtesy_light_timer")
        self.assertEqual(hub.position_estimate_for(1), "fully_open")
        await hub.async_door_action(door, "stop")
        self.assertIsNone(hub.position_estimate_for(1))
