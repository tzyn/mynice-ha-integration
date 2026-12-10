"""Tests for timing-based gate-state estimates."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from _loader import HomeAssistantError, api, const, coordinator, number, position, select, sensor  # noqa: E402


class PositionEstimateTests(unittest.TestCase):
    def setUp(self):
        self.estimate = position.GatePositionEstimate()

    def cycle(self, duration):
        self.estimate.update("closed", 0, False)
        self.estimate.update("opening", 1, False)
        self.estimate.update("open", 1 + duration, False)

    def test_requires_calibration_and_observed_closed_to_open(self):
        self.cycle(20)
        self.assertEqual(self.estimate.value, "uncalibrated")
        self.estimate.set_reference(20)
        self.assertIsNone(self.estimate.value)
        self.estimate.update("opening", 30, False)
        self.estimate.update("open", 50, False)
        self.assertIsNone(self.estimate.value)
        self.cycle(20)
        self.assertEqual(self.estimate.value, "fully_open")

    def test_closed_and_uncalibrated_follow_reported_state(self):
        self.assertEqual(self.estimate.value, "uncalibrated")
        self.estimate.update("closed", 0, True)
        self.assertEqual(self.estimate.value, "uncalibrated")
        self.estimate.set_threshold(90)
        self.assertEqual(self.estimate.value, "uncalibrated")
        generation = self.estimate.begin_command()
        self.assertEqual(self.estimate.value, "uncalibrated")
        self.estimate.finish_command(generation, False)
        self.assertEqual(self.estimate.value, "uncalibrated")
        self.estimate.update("opening", 1, False)
        self.assertEqual(self.estimate.value, "uncalibrated")
        self.estimate.update("open", 2, False)
        self.assertEqual(self.estimate.value, "uncalibrated")
        self.estimate.update("stopped", 3, False)
        self.assertEqual(self.estimate.value, "uncalibrated")
        self.estimate.update("closed", 4, False)
        self.estimate.set_reference(20)
        self.assertEqual(self.estimate.value, "closed")
        self.estimate.reset()
        self.assertIsNone(self.estimate.value)

    def test_default_and_adjusted_threshold_boundaries(self):
        self.estimate.set_reference(20)
        for duration, expected in ((18.99, "partially_open"), (19, "fully_open"),
                                   (20, "fully_open"), (21, "fully_open")):
            self.cycle(duration)
            self.assertEqual(self.estimate.value, expected)
        self.estimate.set_threshold(80)
        for duration, expected in ((15.99, "partially_open"), (16, "fully_open")):
            self.cycle(duration)
            self.assertEqual(self.estimate.value, expected)
        for invalid in (0, 101, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                self.estimate.set_threshold(invalid)

    def test_stopped_opening_is_classified_using_elapsed_time(self):
        self.estimate.set_reference(20)
        for duration, expected in ((18.99, "partially_open"), (19, "fully_open")):
            with self.subTest(duration=duration):
                self.estimate.update("closed", 0, False)
                self.estimate.update("opening", 1, False)
                self.assertEqual(self.estimate.value, "opening")
                self.estimate.update("stopping", 2, False)
                self.assertEqual(self.estimate.value, "opening")
                self.estimate.update("stopped", 1 + duration, False)
                self.assertEqual(self.estimate.value, expected)
                self.estimate.update("stopped", 30, False)
                self.assertEqual(self.estimate.value, expected)

    def test_stopped_closing_requires_a_known_fully_open_start(self):
        self.estimate.set_reference(20)
        self.cycle(20)
        self.estimate.update("closing", 30, False)
        self.assertEqual(self.estimate.value, "closing")
        self.estimate.update("stopping", 31, False)
        self.assertEqual(self.estimate.value, "closing")
        self.estimate.update("stopped", 32, False)
        self.assertEqual(self.estimate.value, "partially_open")
        self.estimate.update("closed", 33, False)
        self.assertEqual(self.estimate.value, "closed")

        self.cycle(10)
        self.estimate.update("closing", 40, False)
        self.assertEqual(self.estimate.value, "closing")
        self.estimate.update("stopped", 41, False)
        self.assertIsNone(self.estimate.value)
        self.estimate.reset()
        self.estimate.update("closing", 50, False)
        self.assertEqual(self.estimate.value, "closing")
        self.estimate.update("stopped", 51, False)
        self.assertIsNone(self.estimate.value)

    def test_stopped_position_is_unknown_after_unobserved_or_obstructed_movement(self):
        self.estimate.set_reference(20)
        self.estimate.update("opening", 1, False)
        self.assertEqual(self.estimate.value, "opening")
        self.estimate.update("stopped", 10, False)
        self.assertIsNone(self.estimate.value)
        self.estimate.update("closed", 11, False)
        self.estimate.update("opening", 12, False)
        self.estimate.update("opening", 13, True)
        self.estimate.update("stopped", 14, False)
        self.assertIsNone(self.estimate.value)

    def test_step_command_can_stop_an_observed_opening(self):
        self.estimate.set_reference(20)
        self.estimate.update("closed", 0, False)
        self.estimate.update("opening", 1, False)
        generation = self.estimate.begin_command("step_by_step")
        self.estimate.update("stopped", 10, False)
        self.assertIsNone(self.estimate.value)
        self.estimate.finish_command(generation, True)
        self.assertEqual(self.estimate.value, "partially_open")

    def test_step_command_can_close_from_estimated_fully_open(self):
        self.estimate.set_reference(20)
        self.cycle(20)
        generation = self.estimate.begin_command("step_by_step")
        self.estimate.finish_command(generation, True)
        self.estimate.update("closing", 30, False)
        self.estimate.update("stopped", 31, False)
        self.assertEqual(self.estimate.value, "partially_open")

    def test_interruption_and_missing_events_remain_unknown(self):
        self.estimate.set_reference(20)
        for interrupt in ("closing", "closed"):
            self.estimate.update("closed", 0, False)
            self.estimate.update("opening", 1, False)
            self.estimate.update(interrupt, 3, False)
            self.estimate.update("open", 10, False)
            self.assertIsNone(self.estimate.value, interrupt)
        for interrupt in ("obstruction", "disconnect"):
            self.estimate.update("closed", 0, False)
            self.estimate.update("opening", 1, False)
            if interrupt == "obstruction":
                self.estimate.update("opening", 2, True)
            else:
                self.estimate.reset()
            self.estimate.update("open", 10, False)
            self.assertIsNone(self.estimate.value, interrupt)
        self.cycle(601)
        self.assertIsNone(self.estimate.value)

    def test_events_during_send_require_success_and_preserve_first_open_time(self):
        self.estimate.set_reference(20)
        self.estimate.update("closed", 0, False)
        generation = self.estimate.begin_command()
        self.estimate.update("opening", 1, False)
        self.estimate.update("open", 10, False)
        self.estimate.update("open", 30, False)
        self.assertIsNone(self.estimate.value)
        self.estimate.finish_command(generation, True)
        self.assertEqual(self.estimate.value, "partially_open")
        self.estimate.update("closed", 31, False)
        generation = self.estimate.begin_command()
        self.estimate.update("opening", 32, False)
        self.estimate.update("open", 52, False)
        self.estimate.finish_command(generation, False)
        self.assertIsNone(self.estimate.value)

    def test_old_command_completion_cannot_override_new_command(self):
        self.estimate.set_reference(20)
        self.estimate.update("closed", 0, False)
        first = self.estimate.begin_command()
        second = self.estimate.begin_command()
        self.estimate.finish_command(first, False)
        self.estimate.update("opening", 1, False)
        self.estimate.update("open", 21, False)
        self.estimate.finish_command(second, True)
        self.assertEqual(self.estimate.value, "fully_open")

    def test_reference_and_threshold_changes_keep_observed_closed_state(self):
        self.estimate.update("closed", 0, False)
        self.estimate.set_reference(20)
        self.estimate.set_threshold(95)
        self.estimate.update("opening", 1, False)
        self.estimate.update("open", 20, False)
        self.assertEqual(self.estimate.value, "fully_open")

    def test_calibration_updates_and_disconnect_clear_estimate(self):
        self.estimate.set_reference(20)
        self.cycle(20)
        self.estimate.set_reference(25)
        self.assertIsNone(self.estimate.value)
        self.estimate.update("open", 40, False)
        self.assertIsNone(self.estimate.value)
        self.estimate.reset()
        self.estimate.update("opening", 50, False)
        self.estimate.update("open", 70, False)
        self.assertIsNone(self.estimate.value)


class PositionEntityTests(unittest.IsolatedAsyncioTestCase):
    async def test_obsolete_calibration_entities_are_removed_without_reusing_old_reference(self):
        hub = MagicMock()
        hub.doors = [{"mac": "A", "automation_id": 1, "creds": {"user": "u"}}]
        hass = MagicMock()
        hass.data = {const.DOMAIN: {"entry": hub}}
        entry = MagicMock(entry_id="entry")
        for module, domain, old_ids in (
            (number, "number", ["mynice_1_minimum_opening_time"]),
            (select, "select", ["mynice_1_calibration_partial"]),
            (sensor, "sensor", ["mynice_1_calibration_full_open",
                                "mynice_1_calibration_partial_open_1",
                                "mynice_1_calibration_partial_open_2",
                                "mynice_1_calibration_partial_open_3"]),
        ):
            with self.subTest(domain=domain):
                registry = MagicMock()
                entries = [
                    MagicMock(domain=domain, platform=const.DOMAIN, unique_id=unique_id,
                              entity_id=f"{domain}.{unique_id}")
                    for unique_id in old_ids
                ] + [MagicMock(domain=domain, platform="other", unique_id=old_ids[0],
                               entity_id=f"{domain}.keep")]
                with patch.object(module.er, "async_get", return_value=registry), patch.object(
                    module.er, "async_entries_for_config_entry", return_value=entries
                ):
                    added = []
                    await module.async_setup_entry(hass, entry, lambda entities: added.extend(entities))
                self.assertEqual(
                    {call.args[0] for call in registry.async_remove.call_args_list},
                    {f"{domain}.{unique_id}" for unique_id in old_ids},
                )
                if module is sensor:
                    references = [entity for entity in added if isinstance(entity, sensor.NiceCalibrationTimeSensor)]
                    self.assertEqual({entity._attr_unique_id for entity in references}, {
                        "mynice_1_calibration_full_opening_time", "mynice_1_calibration_full_closing_time",
                    })
                    hub.restore_calibration_time.assert_not_called()

    async def test_threshold_setup_restore_and_validation(self):
        door = {"mac": "A", "automation_id": 1, "creds": {"user": "u"}}
        hub = MagicMock()
        hub.doors = [door, door]
        hass = MagicMock()
        hass.data = {const.DOMAIN: {"entry": hub}}
        added = []
        await number.async_setup_entry(hass, MagicMock(entry_id="entry"), lambda entities: added.extend(entities))
        self.assertEqual(len(added), 1)
        entity = added[0]
        self.assertEqual(entity._attr_native_value, 95)
        self.assertEqual(entity._attr_native_unit_of_measurement, "%")
        entity.async_get_last_number_data = AsyncMock(return_value=SimpleNamespace(native_value=90))
        entity.async_write_ha_state = MagicMock()
        await entity.async_added_to_hass()
        hub.set_opening_threshold.assert_called_once_with(1, 90)
        await entity.async_set_native_value(95)
        hub.set_opening_threshold.assert_called_with(1, 95)
        for invalid in (0, 101, float("nan"), float("inf")):
            with self.assertRaises(HomeAssistantError):
                await entity.async_set_native_value(invalid)
        self.assertEqual(entity._attr_native_value, 95)

    async def test_hub_classifies_remote_and_home_assistant_events(self):
        door = {"mac": "A", "device_id": "1", "automation_id": 1, "creds": {"user": "u"}}
        hub = coordinator.NiceHub(MagicMock(), MagicMock(data={}), None, [door])
        hub._client = MagicMock()
        hub._client.connected = True
        hub._client.has_session.return_value = True
        hub._client.send_change = AsyncMock()
        hub._set_available("A", True)
        hub.restore_calibration_time(1, 20)
        clock = [0.0]
        with patch.object(coordinator, "monotonic", side_effect=lambda: clock[0]):
            hub._publish("A", {"1": "closed"})
            hub._publish("A", {"1": "opening"})
            clock[0] = 10
            hub._publish("A", {"1": "open"})
            self.assertEqual(hub.position_estimate_for(1), "partially_open")
            hub._publish("A", {"1": "closed"})
            await hub.async_door_action(door, "open")
            clock[0] = 11
            hub._publish("A", {"1": "opening"})
            clock[0] = 30
            hub._publish("A", {"1": "open"})
            self.assertEqual(hub.position_estimate_for(1), "fully_open")
            self.assertEqual(hub.calibration_time_for(1), 20)
            hub._publish("A", {"1": "closed"})
            hub._client.send_change.side_effect = api.NiceApiError("failed")
            with self.assertRaises(api.NiceApiError):
                await hub.async_door_action(door, "open")
            hub._publish("A", {"1": "opening"})
            hub._publish("A", {"1": "open"})
            self.assertIsNone(hub.position_estimate_for(1))
            hub._set_available("A", False)
            self.assertIsNone(hub.position_estimate_for(1))

    async def test_home_assistant_stop_preserves_observed_movement(self):
        door = {"mac": "A", "device_id": "1", "automation_id": 1, "creds": {"user": "u"}}
        hub = coordinator.NiceHub(MagicMock(), MagicMock(data={}), None, [door])
        hub._client = MagicMock(connected=True)
        hub._client.has_session.return_value = True
        hub._client.send_change = AsyncMock()
        hub._set_available("A", True)
        hub.restore_calibration_time(1, 20)
        clock = [0.0]
        with patch.object(coordinator, "monotonic", side_effect=lambda: clock[0]):
            hub._publish("A", {"1": "closed"})
            await hub.async_door_action(door, "open")
            clock[0] = 1
            hub._publish("A", {"1": "opening"})
            self.assertEqual(hub.position_estimate_for(1), "opening")

            async def stop(_mac, _action):
                clock[0] += 9
                hub._publish("A", {"1": "stopping"})
                clock[0] += 1
                hub._publish("A", {"1": "stopped"})
                self.assertIsNone(hub.position_estimate_for(1))

            hub._client.send_change.side_effect = stop
            await hub.async_door_action(door, "stop")
            self.assertEqual(hub.position_estimate_for(1), "partially_open")
            self.assertEqual(hub.state_for(1), "stopped")

            hub._client.send_change.side_effect = None
            hub._publish("A", {"1": "closed"})
            clock[0] = 20
            hub._publish("A", {"1": "opening"})
            clock[0] = 40
            hub._publish("A", {"1": "open"})
            self.assertEqual(hub.position_estimate_for(1), "fully_open")
            await hub.async_door_action(door, "close")
            clock[0] = 41
            hub._publish("A", {"1": "closing"})
            self.assertEqual(hub.position_estimate_for(1), "closing")
            hub._client.send_change.side_effect = stop
            await hub.async_door_action(door, "stop")
            self.assertEqual(hub.position_estimate_for(1), "partially_open")

    async def test_failed_stop_does_not_publish_stopped_estimate(self):
        door = {"mac": "A", "device_id": "1", "automation_id": 1, "creds": {"user": "u"}}
        hub = coordinator.NiceHub(MagicMock(), MagicMock(data={}), None, [door])
        hub._client = MagicMock(connected=True)
        hub._client.has_session.return_value = True
        hub._set_available("A", True)
        hub.restore_calibration_time(1, 20)
        clock = [0.0]

        async def fail_stop(_mac, _action):
            clock[0] = 5
            hub._publish("A", {"1": "stopped"})
            raise api.NiceApiError("send failed")

        hub._client.send_change = AsyncMock(side_effect=fail_stop)
        with patch.object(coordinator, "monotonic", side_effect=lambda: clock[0]):
            hub._publish("A", {"1": "closed"})
            clock[0] = 1
            hub._publish("A", {"1": "opening"})
            with self.assertRaises(api.NiceApiError):
                await hub.async_door_action(door, "stop")
        self.assertIsNone(hub.position_estimate_for(1))

    async def test_hub_reports_closed_and_uncalibrated_and_clears_on_disconnect(self):
        door = {"mac": "A", "device_id": "1", "automation_id": 1, "creds": {"user": "u"}}
        hub = coordinator.NiceHub(MagicMock(), MagicMock(data={}), None, [door])
        hub._set_available("A", True)
        self.assertEqual(hub.position_estimate_for(1), "uncalibrated")
        hub._publish("A", {"1": "closed"})
        self.assertEqual(hub.position_estimate_for(1), "uncalibrated")
        hub._publish_obstructions("A", {"1": True})
        self.assertEqual(hub.position_estimate_for(1), "uncalibrated")
        hub._publish_obstructions("A", {"1": False})
        hub._publish("A", {"1": "open"})
        self.assertEqual(hub.position_estimate_for(1), "uncalibrated")
        hub.restore_calibration_time(1, 20)
        self.assertIsNone(hub.position_estimate_for(1))
        hub._publish("A", {"1": "closed"})
        hub._set_available("A", False)
        self.assertIsNone(hub.position_estimate_for(1))
        hub._set_available("A", True)
        self.assertIsNone(hub.position_estimate_for(1))
        hub._publish("A", {"1": "closed"})
        self.assertEqual(hub.position_estimate_for(1), "closed")

    async def test_restored_calibration_does_not_restore_open_estimate(self):
        door = {"mac": "A", "device_id": "1", "automation_id": 1, "creds": {"user": "u"}}
        hub = coordinator.NiceHub(MagicMock(), MagicMock(data={}), None, [door])
        hub._set_available("A", True)
        hub.restore_calibration_time(1, 20)
        hub._publish("A", {"1": "open"})
        self.assertIsNone(hub.position_estimate_for(1))
        hub._publish("A", {"1": "closed"})
        self.assertEqual(hub.position_estimate_for(1), "closed")
        self.assertEqual(hub.calibration_time_for(1), 20)

    async def test_restoring_reference_after_closed_updates_estimate_and_status(self):
        door = {"mac": "A", "device_id": "1", "automation_id": 1, "creds": {"user": "u"}}
        hub = coordinator.NiceHub(MagicMock(), MagicMock(data={}), None, [door])
        hub._set_available("A", True)
        hub._publish("A", {"1": "closed"})
        self.assertEqual(hub.calibration_status_for(1), "uncalibrated")
        self.assertEqual(hub.position_estimate_for(1), "uncalibrated")
        entity = sensor.NiceCalibrationTimeSensor(hub, door)
        entity.hass = hub.hass
        entity.async_on_remove = MagicMock()
        entity.async_get_last_sensor_data = AsyncMock(return_value=SimpleNamespace(native_value=20))
        with patch.object(sensor, "async_dispatcher_connect"), patch.object(
            coordinator, "async_dispatcher_send"
        ) as dispatch:
            await entity.async_added_to_hass()
        self.assertEqual(hub.position_estimate_for(1), "closed")
        self.assertEqual(hub.calibration_status_for(1), "valid")
        dispatch.assert_any_call(hub.hass, const.SIGNAL_POSITION_ESTIMATE.format(1))

    async def test_missing_or_invalid_saved_reference_remains_uncalibrated(self):
        door = {"mac": "A", "device_id": "1", "automation_id": 1, "creds": {"user": "u"}}
        for data in (None, SimpleNamespace(native_value=0)):
            with self.subTest(data=data):
                hub = coordinator.NiceHub(MagicMock(), MagicMock(data={}), None, [door])
                hub._set_available("A", True)
                hub._publish("A", {"1": "closed"})
                entity = sensor.NiceCalibrationTimeSensor(hub, door)
                entity.hass = hub.hass
                entity.async_on_remove = MagicMock()
                entity.async_get_last_sensor_data = AsyncMock(return_value=data)
                with patch.object(sensor, "async_dispatcher_connect"):
                    await entity.async_added_to_hass()
                self.assertEqual(hub.position_estimate_for(1), "uncalibrated")
                self.assertIsNone(hub.calibration_time_for(1))

    async def test_estimate_sensor_subscribes_to_updates(self):
        hub = MagicMock()
        entity = sensor.NicePositionEstimateSensor(hub, {"mac": "A", "automation_id": 1})
        self.assertEqual(
            entity._attr_options,
            ["closed", "uncalibrated", "opening", "closing", "partially_open", "fully_open"],
        )
        entity.hass = MagicMock()
        entity.async_on_remove = MagicMock()
        with patch.object(sensor, "async_dispatcher_connect") as connect:
            await entity.async_added_to_hass()
        self.assertEqual([call.args[1] for call in connect.call_args_list], [
            const.SIGNAL_POSITION_ESTIMATE.format(1), const.SIGNAL_AVAILABLE.format(1)
        ])
