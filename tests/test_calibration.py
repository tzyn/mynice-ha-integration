"""Tests for explicitly initiated automatic gate calibration."""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from _loader import (  # noqa: E402
    HomeAssistantError, api, button, calibration, const, coordinator, select, sensor,
)


class CalibrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.door = {"mac": "A", "device_id": "1", "automation_id": 1, "creds": {"user": "u"}}
        hass = MagicMock()
        hass.async_create_task.side_effect = lambda coro, name: asyncio.create_task(coro)
        self.hub = coordinator.NiceHub(hass, MagicMock(), None, [self.door])
        self.hub._client = MagicMock()
        self.hub._client.connected = True
        self.hub._client.has_session.return_value = True
        self.hub._client.send_change = AsyncMock()
        self.hub._client.send_t4_change = AsyncMock()
        self.hub._t4_allowed["A"] = {"1": (1 << 5) | (1 << 6)}
        self.hub._set_available("A", True)
        self.hub._publish_obstructions("A", {"1": False})
        self.hub._publish("A", {"1": "closed"})

    async def asyncTearDown(self):
        tasks = list(self.hub._calibration_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def publish(self, *statuses):
        for status in statuses:
            self.hub._publish("A", {"1": status})

    async def start(self):
        await self.hub.async_start_calibration(self.door)
        return self.hub._calibration_tasks[1]

    async def test_complete_calibration_all_and_single(self):
        commands = []

        async def change(_mac, action):
            commands.append(action)
            self.publish(*(("opening", "open") if action == "open" else ("closing", "closed")))

        async def t4(_mac, _device, code):
            commands.append(code)
            self.publish("opening", "open")

        self.hub._client.send_change.side_effect = change
        self.hub._client.send_t4_change.side_effect = t4
        task = await self.start()
        await asyncio.wait_for(task, 2)
        self.assertEqual(commands, ["open", "close", 5, "close", 6])
        self.assertEqual(self.hub.calibration_status_for(1), "completed")
        for action in ("full_open", "partial_open_1", "partial_open_2"):
            self.assertGreater(self.hub.calibration_time_for(1, action), 0)
        self.assertIsNone(self.hub.calibration_time_for(1, "partial_open_3"))
        self.hub.select_calibration(self.door, "partial_open_1")
        self.publish("closed")
        commands.clear()
        task = await self.start()
        await asyncio.wait_for(task, 2)
        self.assertEqual(commands, ["open", "close", 5])
        self.assertIsNone(self.hub.calibration_time_for(1, "partial_open_2"))

    async def test_preflight_refuses_unavailable_unsafe_or_unsupported(self):
        for reason in ("obstruction", "unknown", "open", "unsupported", "offline", "other_device"):
            with self.subTest(reason=reason):
                self.door["device_id"] = "2" if reason == "other_device" else "1"
                self.hub._available[1] = reason != "offline"
                self.hub._states[1] = "open" if reason == "open" else "closed"
                self.hub._obstructions[1] = {"obstruction": True, "unknown": None}.get(reason, False)
                self.hub._t4_allowed["A"] = {"1": 0 if reason == "unsupported" else (1 << 5)}
                with self.assertRaises(api.NiceApiError):
                    await self.hub.async_start_calibration(self.door)
        self.hub._client.send_change.assert_not_awaited()

    async def test_stopped_during_partial_aborts_without_saving_or_further_commands(self):
        self.hub.restore_calibration_time(1, "partial_open_1", 8)

        async def change(_mac, action):
            self.publish(*(("opening", "open") if action == "open" else ("closing", "closed")))

        async def t4(_mac, _device, _code):
            self.publish("opening", "stopped")

        self.hub._client.send_change.side_effect = change
        self.hub._client.send_t4_change.side_effect = t4
        task = await self.start()
        await asyncio.wait_for(task, 2)
        self.assertEqual(self.hub.calibration_status_for(1), "failed")
        self.assertEqual(self.hub.calibration_error_for(1), "The gate reported stopped")
        self.assertEqual(self.hub.calibration_time_for(1, "partial_open_1"), 8)
        self.assertEqual(self.hub._client.send_change.await_count, 2)
        self.assertEqual(self.hub._client.send_t4_change.await_count, 1)
        self.assertIsNone(self.hub.position_estimate_for(1))

    async def test_manual_partial_stopped_discards_observation(self):
        clock = [0.0]
        with patch.object(coordinator, "monotonic", side_effect=lambda: clock[0]):
            await self.hub.async_t4_action(self.door, "partial_open_1")
            clock[0] = 1
            self.publish("opening")
            clock[0] = 6
            self.publish("stopped")
        self.assertIsNone(self.hub.calibration_time_for(1, "partial_open_1"))
        self.assertIsNone(self.hub.position_estimate_for(1))

    async def test_other_automation_command_interrupts_shared_accessory(self):
        other = {**self.door, "automation_id": 2, "device_id": "2"}
        self.hub._route["A"]["2"] = 2
        started = asyncio.Event()

        async def change(_mac, action):
            if action == "open":
                self.publish("opening")
                started.set()

        self.hub._client.send_change.side_effect = change
        task = await self.start()
        await asyncio.wait_for(started.wait(), 2)
        self.assertFalse(self.hub.calibration_ready_for(other))
        await self.hub.async_door_action(other, "stop")
        await asyncio.wait_for(task, 2)
        self.assertEqual(self.hub.calibration_status_for(1), "failed")
        self.hub._client.send_t4_change.assert_not_awaited()

    async def test_interruption_aborts_without_further_automatic_commands(self):
        for interruption in ("stop", "obstruction", "disconnect", "stopped"):
            with self.subTest(interruption=interruption):
                self.setUp()
                commands = []
                moving = asyncio.Event()

                async def change(_mac, action):
                    commands.append(action)
                    if action == "open":
                        self.publish("opening")
                        moving.set()

                self.hub._client.send_change.side_effect = change
                self.hub.restore_calibration_time(1, "full_open", 12.0)
                task = await self.start()
                await asyncio.wait_for(moving.wait(), 2)
                if interruption == "stop":
                    await self.hub.async_door_action(self.door, "stop")
                elif interruption == "obstruction":
                    self.hub._publish_obstructions("A", {"1": True})
                elif interruption == "disconnect":
                    self.hub._set_available("A", False)
                else:
                    self.publish("stopped")
                await asyncio.wait_for(task, 2)
                self.assertEqual(commands, ["open", "stop"] if interruption == "stop" else ["open"])
                self.hub._client.send_t4_change.assert_not_awaited()
                self.assertEqual(self.hub.calibration_status_for(1), "failed")
                self.assertIsNotNone(self.hub.calibration_error_for(1))
                self.assertEqual(self.hub.calibration_time_for(1, "full_open"), 12.0)

    async def test_timeout_and_unexpected_direction_abort(self):
        for unexpected in (None, "opposite_direction", "unobserved_open"):
            self.setUp()

            async def change(_mac, _action):
                if unexpected == "opposite_direction":
                    self.publish("opening", "closing")
                elif unexpected == "unobserved_open":
                    self.publish("open")

            self.hub._client.send_change.side_effect = change
            with patch.object(calibration, "START_TIMEOUT", 0.02):
                task = await self.start()
                await asyncio.wait_for(task, 2)
            self.assertEqual(self.hub.calibration_status_for(1), "failed")
            self.hub._client.send_t4_change.assert_not_awaited()
            self.assertEqual(self.hub._client.send_change.await_count, 1)

    async def test_obstruction_while_send_is_pending_prevents_next_command(self):
        sent = asyncio.Event()

        async def change(_mac, action):
            if action == "open":
                self.publish("opening")
                sent.set()
                await asyncio.Event().wait()

        self.hub._client.send_change.side_effect = change
        task = await self.start()
        await asyncio.wait_for(sent.wait(), 2)
        self.hub._publish_obstructions("A", {"1": True})
        await asyncio.wait_for(task, 2)
        self.assertEqual(self.hub.calibration_status_for(1), "failed")
        self.assertEqual(self.hub._client.send_change.await_count, 1)
        self.hub._client.send_t4_change.assert_not_awaited()

    async def test_send_timeout_does_not_dispatch_further_commands(self):
        async def change(_mac, _action):
            await asyncio.Event().wait()

        self.hub._client.send_change.side_effect = change
        with patch.object(calibration, "START_TIMEOUT", 0.02):
            task = await self.start()
            await asyncio.wait_for(task, 2)
        self.assertEqual(self.hub.calibration_status_for(1), "failed")
        self.assertEqual(self.hub.calibration_error_for(1), "Timed out sending a gate command")
        self.hub._client.send_t4_change.assert_not_awaited()

    async def test_shutdown_cancels_active_calibration(self):
        started = asyncio.Event()

        async def change(_mac, action):
            if action == "open":
                self.publish("opening")
                started.set()

        self.hub._client.send_change.side_effect = change
        self.hub._client.close = AsyncMock()
        await self.start()
        await asyncio.wait_for(started.wait(), 2)
        await self.hub.async_stop()
        self.assertFalse(self.hub._calibration_tasks)
        self.assertEqual(self.hub.calibration_status_for(1), "failed")
        self.hub._client.send_t4_change.assert_not_awaited()

    async def test_selection_restricts_partial_estimation(self):
        self.hub.select_calibration(self.door, "partial_open_1")
        await self.hub.async_t4_action(self.door, "partial_open_2")
        self.publish("opening", "open")
        self.assertIsNone(self.hub.position_estimate_for(1))
        await self.hub.async_t4_action(self.door, "partial_open_1")
        self.publish("opening", "open")
        self.assertEqual(self.hub.position_estimate_for(1), "partially_open")
        self.hub.restore_calibration_selection(self.door, "partial_open_3")
        self.assertEqual(self.hub.calibration_selection_for(self.door), "partial_open_3")
        self.assertEqual(self.hub.calibration_actions_for(self.door), [])
        self.assertFalse(self.hub.calibration_ready_for(self.door))

    async def test_manual_cycles_record_each_action_and_preserve_other_times(self):
        self.hub.select_calibration(self.door, "partial_open_1")
        clock = [0.0]
        with patch.object(coordinator, "monotonic", side_effect=lambda: clock[0]):
            for action, elapsed in (
                ("open", 10), ("partial_open_1", 4), ("partial_open_2", 7), ("open", 12),
            ):
                self.publish("closed")
                if action == "open":
                    await self.hub.async_door_action(self.door, action)
                else:
                    await self.hub.async_t4_action(self.door, action)
                clock[0] += 1
                self.publish("opening")
                clock[0] += elapsed
                self.publish("open")
        self.assertEqual(self.hub.calibration_time_for(1, "full_open"), 12)
        self.assertEqual(self.hub.calibration_time_for(1, "partial_open_1"), 4)
        self.assertEqual(self.hub.calibration_time_for(1, "partial_open_2"), 7)
        self.assertIsNone(self.hub.calibration_time_for(1, "partial_open_3"))
        self.assertEqual(self.hub.calibration_status_for(1), "idle")

    async def test_manual_observations_require_complete_uninterrupted_closed_cycle(self):
        for interruption in ("not_closed", "stop", "stopped", "obstruction", "disconnect",
                             "opposite", "unobserved_open", "start_timeout", "timeout",
                             "other_command", "other_automation"):
            with self.subTest(interruption=interruption):
                self.setUp()
                self.hub.restore_calibration_time(1, "full_open", 12)
                clock = [0.0]
                with patch.object(coordinator, "monotonic", side_effect=lambda: clock[0]):
                    if interruption == "not_closed":
                        self.publish("open")
                    await self.hub.async_door_action(self.door, "open")
                    clock[0] = 31 if interruption == "start_timeout" else 1
                    if interruption != "unobserved_open":
                        self.publish("opening")
                    if interruption == "stop":
                        await self.hub.async_door_action(self.door, "stop")
                    elif interruption == "stopped":
                        self.publish("stopped")
                    elif interruption == "obstruction":
                        self.hub._publish_obstructions("A", {"1": True})
                    elif interruption == "disconnect":
                        self.hub._set_available("A", False)
                    elif interruption == "opposite":
                        self.publish("closing")
                    elif interruption == "other_command":
                        await self.hub.async_door_action(self.door, "close")
                    elif interruption == "other_automation":
                        other = {**self.door, "automation_id": 2, "device_id": "2"}
                        self.hub._route["A"]["2"] = 2
                        await self.hub.async_door_action(other, "stop")
                    clock[0] = 602 if interruption == "timeout" else max(clock[0] + 1, 10)
                    self.publish("open")
                self.assertEqual(self.hub.calibration_time_for(1, "full_open"), 12)

    async def test_manual_events_before_send_completion_and_send_failure(self):
        clock = [0.0]

        async def change(_mac, _action):
            clock[0] = 1
            self.publish("opening")
            clock[0] = 8
            self.publish("open")
            self.assertIsNone(self.hub.calibration_time_for(1, "full_open"))
            raise api.NiceApiError("send failed")

        self.hub._client.send_change.side_effect = change
        with patch.object(coordinator, "monotonic", side_effect=lambda: clock[0]):
            with self.assertRaises(api.NiceApiError):
                await self.hub.async_door_action(self.door, "open")
            self.assertIsNone(self.hub.calibration_time_for(1, "full_open"))
            self.publish("closed")
            self.hub._client.send_change.side_effect = None

            async def successful_change(_mac, _action):
                clock[0] += 1
                self.publish("opening")
                clock[0] += 7
                self.publish("open")

            self.hub._client.send_change.side_effect = successful_change
            await self.hub.async_door_action(self.door, "open")
        self.assertEqual(self.hub.calibration_time_for(1, "full_open"), 7)
        self.hub.restore_calibration_time(1, "full_open", 25)
        self.assertEqual(self.hub.calibration_time_for(1, "full_open"), 7)

    async def test_untracked_movement_and_unknown_obstruction(self):
        clock = [0.0]
        with patch.object(coordinator, "monotonic", side_effect=lambda: clock[0]):
            self.publish("opening")
            clock[0] = 5
            self.publish("open")
            self.assertIsNone(self.hub.calibration_time_for(1, "full_open"))
            self.publish("closed")
            self.hub._publish_obstructions("A", {"1": None})
            await self.hub.async_door_action(self.door, "open")
            clock[0] = 6
            self.publish("opening")
            clock[0] = 11
            self.publish("open")
        self.assertEqual(self.hub.calibration_time_for(1, "full_open"), 5)

    async def test_failed_automatic_run_does_not_save_intermediate_opening(self):
        self.hub.restore_calibration_time(1, "full_open", 12)

        async def change(_mac, action):
            self.publish(*(("opening", "open") if action == "open" else ("stopped",)))

        self.hub._client.send_change.side_effect = change
        task = await self.start()
        await asyncio.wait_for(task, 2)
        self.assertEqual(self.hub.calibration_status_for(1), "failed")
        self.assertEqual(self.hub.calibration_time_for(1, "full_open"), 12)

    async def test_remote_open_t4_command_from_home_assistant_is_observed(self):
        self.hub._t4_allowed["A"]["1"] |= 1 << 3
        clock = [0.0]
        with patch.object(coordinator, "monotonic", side_effect=lambda: clock[0]):
            await self.hub.async_t4_action(self.door, "remote_open")
            clock[0] = 1
            self.publish("opening")
            clock[0] = 8
            self.publish("open")
        self.assertEqual(self.hub.calibration_time_for(1, "full_open"), 7)


class CalibrationEntityTests(unittest.IsolatedAsyncioTestCase):
    async def test_time_sensor_restores_and_reads_values(self):
        hub = MagicMock()
        hub.calibration_time_for.return_value = 10.5
        entity = sensor.NiceCalibrationTimeSensor(
            hub, {"mac": "A", "automation_id": 1}, "partial_open_1"
        )
        entity.hass = MagicMock()
        entity.async_on_remove = MagicMock()
        entity.async_get_last_sensor_data = AsyncMock(return_value=SimpleNamespace(native_value=10.5))
        with patch.object(sensor, "async_dispatcher_connect"):
            await entity.async_added_to_hass()
        hub.restore_calibration_time.assert_called_once_with(1, "partial_open_1", 10.5)
        self.assertEqual(entity.native_value, 10.5)
        self.assertEqual(entity._attr_native_unit_of_measurement, "s")

    async def test_button_and_select_use_hub_and_report_errors(self):
        hub = MagicMock()
        door = {"mac": "A", "automation_id": 1}
        hub.async_start_calibration = AsyncMock()
        hub.calibration_ready_for.return_value = True
        entity = button.NiceCalibrationButton(hub, door)
        self.assertTrue(entity.available)
        await entity.async_press()
        hub.async_start_calibration.assert_awaited_once_with(door)
        hub.async_start_calibration.side_effect = api.NiceApiError("not safe")
        with self.assertRaises(HomeAssistantError):
            await entity.async_press()
        selector = select.NiceCalibrationSelect(hub, door)
        selector.hass = MagicMock()
        selector.async_on_remove = MagicMock()
        selector.async_get_last_state = AsyncMock(return_value=SimpleNamespace(state="partial_open_1"))
        with patch.object(select, "async_dispatcher_connect"):
            await selector.async_added_to_hass()
        hub.restore_calibration_selection.assert_called_once_with(door, "partial_open_1")
        await selector.async_select_option("partial_open_1")
        hub.select_calibration.assert_called_once_with(door, "partial_open_1")
