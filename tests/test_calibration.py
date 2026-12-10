"""Tests for explicitly initiated full-opening calibration."""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from _loader import HomeAssistantError, api, button, calibration, coordinator, sensor  # noqa: E402


class CalibrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.door = {"mac": "A", "device_id": "1", "automation_id": 1, "creds": {"user": "u"}}
        hass = MagicMock()
        hass.async_create_task.side_effect = lambda coro, name: asyncio.create_task(coro)
        self.hub = coordinator.NiceHub(hass, MagicMock(data={}), None, [self.door])
        self.hub._client = MagicMock()
        self.hub._client.connected = True
        self.hub._client.has_session.return_value = True
        self.hub._client.send_change = AsyncMock()
        self.hub._client.send_t4_change = AsyncMock()
        self.hub._set_available("A", True)
        self.hub._publish_obstructions("A", {"1": False})
        self.publish("closed")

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
        self.assertEqual(self.hub.calibration_status_for(1), "running")
        return self.hub._calibration_tasks[1]

    async def test_full_calibration_opens_and_closes_without_t4(self):
        commands = []
        clock = [0.0]
        self.assertIsNone(self.hub.calibration_closing_time_for(1))

        async def change(_mac, action):
            commands.append(action)
            clock[0] += 1
            self.publish("opening" if action == "open" else "closing")
            clock[0] += 10 if action == "open" else 15
            self.publish("open" if action == "open" else "closed")

        self.hub._client.send_change.side_effect = change
        with patch.object(calibration, "monotonic", side_effect=lambda: clock[0]):
            task = await self.start()
            await asyncio.wait_for(task, 2)
        self.assertEqual(commands, ["open", "close"])
        self.hub._client.send_t4_change.assert_not_awaited()
        self.assertEqual(self.hub.calibration_status_for(1), "valid")
        self.assertEqual(self.hub.calibration_time_for(1), 10)
        self.assertEqual(self.hub.calibration_closing_time_for(1), 15)
        self.hub.restore_calibration_closing_time(1, 25)
        self.assertEqual(self.hub.calibration_closing_time_for(1), 15)
        self.assertEqual(self.hub.state_for(1), "closed")

    async def test_validation_checks_both_times_and_persists_invalid_until_recalibrated(self):
        self.hub.restore_calibration_time(1, 20)
        self.hub.restore_calibration_closing_time(1, 40)
        self.hub.hass.config_entries.async_update_entry.side_effect = (
            lambda entry, *, data: setattr(entry, "data", data)
        )
        clock = [0.0]
        with patch.object(coordinator, "monotonic", side_effect=lambda: clock[0]):
            await self.hub.async_door_action(self.door, "open")
            clock[0] = 1
            self.publish("opening")
            clock[0] = 21
            self.publish("open")
            clock[0] = 200
            self.publish("closing")
            clock[0] = 243
            self.publish("closed")
        self.assertEqual(self.hub.calibration_status_for(1), "invalid")
        self.assertIn("closing", self.hub.calibration_error_for(1))
        self.assertIn("43.0s", self.hub.calibration_error_for(1))
        self.assertIsNone(self.hub.position_estimate_for(1))
        self.assertEqual(self.hub.calibration_time_for(1), 20)
        self.assertEqual(self.hub.calibration_closing_time_for(1), 40)

        restarted = coordinator.NiceHub(
            self.hub.hass, self.hub.entry, None, [self.door]
        )
        restarted.restore_calibration_time(1, 20)
        restarted.restore_calibration_closing_time(1, 40)
        restarted._set_available("A", True)
        restarted._publish("A", {"1": "closed"})
        self.assertEqual(restarted.calibration_status_for(1), "invalid")
        self.assertIn("closing", restarted.calibration_error_for(1))
        self.assertIsNone(restarted.position_estimate_for(1))
        restarted._publish_obstructions("A", {"1": False})
        with patch.object(
            restarted, "_calibration_move",
            new=AsyncMock(side_effect=calibration.CalibrationError("interrupted")),
        ):
            await restarted.async_start_calibration(self.door)
            self.assertEqual(restarted.calibration_status_for(1), "running")
            await asyncio.wait_for(restarted._calibration_tasks[1], 2)
        self.assertEqual(restarted.calibration_status_for(1), "invalid")
        self.assertIsNone(restarted.position_estimate_for(1))

        with patch.object(self.hub, "_calibration_move", new=AsyncMock(side_effect=[25, 45])):
            task = await self.start()
            await asyncio.wait_for(task, 2)
        self.assertEqual(self.hub.calibration_status_for(1), "valid")
        self.assertEqual(self.hub.calibration_time_for(1), 25)
        self.assertEqual(self.hub.calibration_closing_time_for(1), 45)
        self.assertEqual(self.hub.position_estimate_for(1), "closed")
        self.assertEqual(self.hub.entry.data["invalid_calibrations"], {})
        restored = coordinator.NiceHub(self.hub.hass, self.hub.entry, None, [self.door])
        restored.restore_calibration_time(1, 25)
        restored._publish("A", {"1": "closed"})
        self.assertEqual(restored.calibration_status_for(1), "valid")
        self.assertEqual(restored.position_estimate_for(1), "closed")

    async def test_validation_threshold_and_explicit_close(self):
        for opening, closing, expected in ((19, 42, "valid"), (21.1, 40, "invalid"),
                                           (20, 37.9, "invalid")):
            with self.subTest(opening=opening, closing=closing):
                self.setUp()
                self.hub.restore_calibration_time(1, 20)
                self.hub.restore_calibration_closing_time(1, 40)
                clock = [0.0]
                with patch.object(coordinator, "monotonic", side_effect=lambda: clock[0]):
                    await self.hub.async_door_action(self.door, "open")
                    clock[0] = 1
                    self.publish("opening")
                    clock[0] += opening
                    self.publish("open")
                    await self.hub.async_door_action(self.door, "close")
                    clock[0] += 5
                    self.publish("closing")
                    clock[0] += closing
                    self.publish("closed")
                self.assertEqual(self.hub.calibration_status_for(1), expected)

    async def test_validation_ignores_unqualified_or_interrupted_cycles(self):
        for interruption in ("remote", "stopped", "obstruction", "disconnect", "stop_command",
                             "delayed_start"):
            with self.subTest(interruption=interruption):
                self.setUp()
                self.hub.restore_calibration_time(1, 20)
                self.hub.restore_calibration_closing_time(1, 40)
                clock = [0.0]
                with patch.object(coordinator, "monotonic", side_effect=lambda: clock[0]):
                    if interruption != "remote":
                        await self.hub.async_door_action(self.door, "open")
                    clock[0] = 31 if interruption == "delayed_start" else 1
                    self.publish("opening")
                    if interruption == "stopped":
                        self.publish("stopped")
                    elif interruption == "obstruction":
                        self.hub._publish_obstructions("A", {"1": True})
                        self.hub._publish_obstructions("A", {"1": False})
                    elif interruption == "disconnect":
                        self.hub._set_available("A", False)
                        self.hub._set_available("A", True)
                    elif interruption == "stop_command":
                        await self.hub.async_door_action(self.door, "stop")
                    clock[0] = 11
                    self.publish("open")
                    clock[0] = 12
                    self.publish("closing")
                    clock[0] = 22
                    self.publish("closed")
                self.assertNotEqual(self.hub.calibration_status_for(1), "invalid")
                self.assertFalse(self.hub._validation_runs)

    async def test_events_during_open_send_require_success(self):
        for succeeds in (False, True):
            with self.subTest(succeeds=succeeds):
                self.setUp()
                self.hub.restore_calibration_time(1, 20)
                self.hub.restore_calibration_closing_time(1, 40)
                clock = [0.0]

                async def change(_mac, _action):
                    for timestamp, state in ((1, "opening"), (11, "open"),
                                             (12, "closing"), (22, "closed")):
                        clock[0] = timestamp
                        self.publish(state)
                    self.assertNotEqual(self.hub.calibration_status_for(1), "invalid")
                    if not succeeds:
                        raise api.NiceApiError("send failed")

                self.hub._client.send_change.side_effect = change
                with patch.object(coordinator, "monotonic", side_effect=lambda: clock[0]):
                    if succeeds:
                        await self.hub.async_door_action(self.door, "open")
                    else:
                        with self.assertRaises(api.NiceApiError):
                            await self.hub.async_door_action(self.door, "open")
                self.assertEqual(
                    self.hub.calibration_status_for(1), "invalid" if succeeds else "valid"
                )
                self.assertFalse(self.hub._validation_runs)

    async def test_failed_close_send_cannot_validate_events_received_during_send(self):
        self.hub.restore_calibration_time(1, 20)
        self.hub.restore_calibration_closing_time(1, 40)
        clock = [0.0]
        with patch.object(coordinator, "monotonic", side_effect=lambda: clock[0]):
            await self.hub.async_door_action(self.door, "open")
            clock[0] = 1
            self.publish("opening")
            clock[0] = 11
            self.publish("open")

            async def fail_close(_mac, _action):
                clock[0] = 12
                self.publish("closing")
                clock[0] = 22
                self.publish("closed")
                self.assertNotEqual(self.hub.calibration_status_for(1), "invalid")
                raise api.NiceApiError("send failed")

            self.hub._client.send_change.side_effect = fail_close
            with self.assertRaises(api.NiceApiError):
                await self.hub.async_door_action(self.door, "close")
        self.assertNotEqual(self.hub.calibration_status_for(1), "invalid")
        self.assertFalse(self.hub._validation_runs)

    async def test_preflight_refuses_unsafe_or_unavailable(self):
        for reason in ("obstruction", "unknown", "open", "offline", "other_device"):
            with self.subTest(reason=reason):
                self.door["device_id"] = "2" if reason == "other_device" else "1"
                self.hub._available[1] = reason != "offline"
                self.hub._states[1] = "open" if reason == "open" else "closed"
                self.hub._obstructions[1] = {"obstruction": True, "unknown": None}.get(reason, False)
                with self.assertRaises(api.NiceApiError):
                    await self.hub.async_start_calibration(self.door)
        self.hub._client.send_change.assert_not_awaited()

    async def test_interruption_aborts_and_preserves_reference(self):
        for interruption in ("stop", "obstruction", "unknown", "disconnect", "stopped", "other_device"):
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
                self.hub.restore_calibration_time(1, 12.0)
                task = await self.start()
                await asyncio.wait_for(moving.wait(), 2)
                if interruption == "stop":
                    await self.hub.async_door_action(self.door, "stop")
                elif interruption == "obstruction":
                    self.hub._publish_obstructions("A", {"1": True})
                elif interruption == "unknown":
                    self.hub._publish_obstructions("A", {"1": None})
                elif interruption == "disconnect":
                    self.hub._set_available("A", False)
                elif interruption == "other_device":
                    other = {**self.door, "automation_id": 2, "device_id": "2"}
                    self.hub._route["A"]["2"] = 2
                    await self.hub.async_door_action(other, "stop")
                else:
                    self.publish("stopped")
                await asyncio.wait_for(task, 2)
                self.assertEqual(commands, ["open", "stop"] if interruption in ("stop", "other_device")
                                 else ["open"])
                self.assertEqual(self.hub.calibration_status_for(1), "valid")
                self.assertIsNotNone(self.hub.calibration_error_for(1))
                self.assertEqual(self.hub.calibration_time_for(1), 12)

    async def test_failure_during_closing_preserves_reference(self):
        self.hub.restore_calibration_time(1, 12)
        self.hub.restore_calibration_closing_time(1, 18)

        async def change(_mac, action):
            self.publish(*(("opening", "open") if action == "open" else ("closing", "stopped")))

        self.hub._client.send_change.side_effect = change
        task = await self.start()
        await asyncio.wait_for(task, 2)
        self.assertEqual(self.hub.calibration_status_for(1), "valid")
        self.assertIsNotNone(self.hub.calibration_error_for(1))
        self.assertEqual(self.hub.calibration_time_for(1), 12)
        self.assertEqual(self.hub.calibration_closing_time_for(1), 18)

    async def test_unexpected_direction_and_no_movement_abort(self):
        for unexpected in (None, "opposite", "unobserved_open"):
            with self.subTest(unexpected=unexpected):
                self.setUp()

                async def change(_mac, _action):
                    if unexpected == "opposite":
                        self.publish("opening", "closing")
                    elif unexpected == "unobserved_open":
                        self.publish("open")

                self.hub._client.send_change.side_effect = change
                with patch.object(calibration, "START_TIMEOUT", 0.02):
                    task = await self.start()
                    await asyncio.wait_for(task, 2)
                self.assertEqual(self.hub.calibration_status_for(1), "uncalibrated")
                self.assertIsNotNone(self.hub.calibration_error_for(1))
                self.assertEqual(self.hub._client.send_change.await_count, 1)

    async def test_pending_send_interruption_and_timeout(self):
        for interruption in ("obstruction", "timeout"):
            with self.subTest(interruption=interruption):
                self.setUp()
                sent = asyncio.Event()

                async def change(_mac, _action):
                    sent.set()
                    await asyncio.Event().wait()

                self.hub._client.send_change.side_effect = change
                with patch.object(calibration, "START_TIMEOUT", 0.05):
                    task = await self.start()
                    await asyncio.wait_for(sent.wait(), 2)
                    if interruption == "obstruction":
                        self.hub._publish_obstructions("A", {"1": True})
                    await asyncio.wait_for(task, 2)
                self.assertEqual(self.hub.calibration_status_for(1), "uncalibrated")
                self.assertIsNotNone(self.hub.calibration_error_for(1))
                self.assertEqual(self.hub._client.send_change.await_count, 1)

    async def test_shutdown_cancels_active_calibration(self):
        started = asyncio.Event()

        async def change(_mac, _action):
            self.publish("opening")
            started.set()

        self.hub._client.send_change.side_effect = change
        self.hub._client.close = AsyncMock()
        await self.start()
        await asyncio.wait_for(started.wait(), 2)
        await self.hub.async_stop()
        self.assertEqual(self.hub.calibration_status_for(1), "uncalibrated")
        self.assertIsNotNone(self.hub.calibration_error_for(1))
        self.assertFalse(self.hub._calibration_tasks)


class CalibrationEntityTests(unittest.IsolatedAsyncioTestCase):
    async def test_closing_sensor_restores_and_reads_values(self):
        hub = MagicMock()
        hub.calibration_closing_time_for.return_value = 15.5
        entity = sensor.NiceCalibrationTimeSensor(hub, {"mac": "A", "automation_id": 1}, "closing")
        entity.hass = MagicMock()
        entity.async_on_remove = MagicMock()
        entity.async_get_last_sensor_data = AsyncMock(return_value=SimpleNamespace(native_value=15.5))
        with patch.object(sensor, "async_dispatcher_connect"):
            await entity.async_added_to_hass()
        hub.restore_calibration_closing_time.assert_called_once_with(1, 15.5)
        self.assertEqual(entity.native_value, 15.5)
        self.assertEqual(entity._attr_unique_id, "mynice_1_calibration_full_closing_time")
        self.assertEqual(entity._attr_native_unit_of_measurement, "s")

    async def test_closing_sensor_rejects_invalid_saved_duration(self):
        for value in (0, 601, float("nan")):
            with self.subTest(value=value):
                hub = MagicMock()
                entity = sensor.NiceCalibrationTimeSensor(hub, {"mac": "A", "automation_id": 1}, "closing")
                entity.hass = MagicMock()
                entity.async_on_remove = MagicMock()
                entity.async_get_last_sensor_data = AsyncMock(return_value=SimpleNamespace(native_value=value))
                with patch.object(sensor, "async_dispatcher_connect"):
                    await entity.async_added_to_hass()
                hub.restore_calibration_closing_time.assert_not_called()

    async def test_reference_sensor_restores_and_reads_values(self):
        hub = MagicMock()
        hub.calibration_time_for.return_value = 10.5
        entity = sensor.NiceCalibrationTimeSensor(hub, {"mac": "A", "automation_id": 1})
        entity.hass = MagicMock()
        entity.async_on_remove = MagicMock()
        entity.async_get_last_sensor_data = AsyncMock(return_value=SimpleNamespace(native_value=10.5))
        with patch.object(sensor, "async_dispatcher_connect"):
            await entity.async_added_to_hass()
        hub.restore_calibration_time.assert_called_once_with(1, 10.5)
        self.assertEqual(entity.native_value, 10.5)

    async def test_calibration_button_reports_errors(self):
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
