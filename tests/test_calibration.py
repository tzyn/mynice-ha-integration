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
        self.hub = coordinator.NiceHub(hass, MagicMock(), None, [self.door])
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
        return self.hub._calibration_tasks[1]

    async def test_full_calibration_opens_and_closes_without_t4(self):
        commands = []

        async def change(_mac, action):
            commands.append(action)
            self.publish(*(("opening", "open") if action == "open" else ("closing", "closed")))

        self.hub._client.send_change.side_effect = change
        task = await self.start()
        await asyncio.wait_for(task, 2)
        self.assertEqual(commands, ["open", "close"])
        self.hub._client.send_t4_change.assert_not_awaited()
        self.assertEqual(self.hub.calibration_status_for(1), "completed")
        self.assertGreater(self.hub.calibration_time_for(1), 0)
        self.assertEqual(self.hub.state_for(1), "closed")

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
                self.assertEqual(self.hub.calibration_status_for(1), "failed")
                self.assertEqual(self.hub.calibration_time_for(1), 12)

    async def test_failure_during_closing_preserves_reference(self):
        self.hub.restore_calibration_time(1, 12)

        async def change(_mac, action):
            self.publish(*(("opening", "open") if action == "open" else ("closing", "stopped")))

        self.hub._client.send_change.side_effect = change
        task = await self.start()
        await asyncio.wait_for(task, 2)
        self.assertEqual(self.hub.calibration_status_for(1), "failed")
        self.assertEqual(self.hub.calibration_time_for(1), 12)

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
                self.assertEqual(self.hub.calibration_status_for(1), "failed")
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
                self.assertEqual(self.hub.calibration_status_for(1), "failed")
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
        self.assertEqual(self.hub.calibration_status_for(1), "failed")
        self.assertFalse(self.hub._calibration_tasks)


class CalibrationEntityTests(unittest.IsolatedAsyncioTestCase):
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
