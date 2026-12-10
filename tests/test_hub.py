"""NiceHub: local path, cloud fallback, session-error recovery and backoff."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from _loader import api, const, coordinator, dispatch  # noqa: E402
from fake_module import FakeModule  # noqa: E402

LOGGER = "mynice_under_test.coordinator"


def make_door(mod: FakeModule, automation_id: int = 12345) -> dict:
    return {
        "automation_id": automation_id,
        "device_id": "1",
        "name": "Gate",
        "mac": mod.mac,
        "creds": mod.creds(),
    }


def make_hub(doors, host=None, cloud=None, on_doors=None, **kw):
    entry = MagicMock(data={})
    return coordinator.NiceHub(
        MagicMock(), entry, cloud, doors, host=host, on_doors=on_doors, **kw
    )


async def wait_for(predicate, timeout=5.0):
    end = asyncio.get_event_loop().time() + timeout
    while not predicate():
        if asyncio.get_event_loop().time() > end:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.02)


class BackoffTests(unittest.IsolatedAsyncioTestCase):
    """Pure scheduling logic, with the connection attempt mocked out."""

    def setUp(self):
        self.door = {"automation_id": 1, "device_id": "1", "mac": "M", "creds": {"user": "u", "password": "00", "controller": "c"}}
        self.cloud = MagicMock()
        self.cloud.async_discover = AsyncMock(return_value=[self.door])
        self.hub = make_hub([self.door], cloud=self.cloud)
        self.hub._client = MagicMock()
        self.hub._client.close = AsyncMock()
        self.delays: list[float] = []

    def _sleep_until(self, count):
        async def sleep(delay):
            self.delays.append(delay)
            if len(self.delays) >= count:
                self.hub._stopping = True

        return patch.object(coordinator.asyncio, "sleep", side_effect=sleep)

    async def test_network_failures_back_off_exponentially_up_to_300s(self):
        self.hub._connect_and_run = AsyncMock(side_effect=api.NiceApiError("offline"))
        with self._sleep_until(8), self.assertLogs(LOGGER, "WARNING") as logs:
            await self.hub._run()
        self.assertEqual(self.delays, [5, 10, 20, 40, 80, 160, 300, 300])
        self.assertTrue(any("connection lost" in m and "offline" in m for m in logs.output))

    async def test_three_session_errors_in_a_row_pause_for_five_minutes(self):
        self.hub._connect_and_run = AsyncMock(side_effect=api.NiceSessionError("error 3", 3))
        with self._sleep_until(5), self.assertLogs(LOGGER, "WARNING") as logs:
            await self.hub._run()
        self.assertEqual(self.delays, [5, 10, 300, 300, 300])
        self.assertTrue(any("session rejected" in m and "error 3" in m for m in logs.output))

    async def test_credentials_are_refreshed_from_the_cloud_after_a_session_error(self):
        self.hub._connect_and_run = AsyncMock(side_effect=api.NiceSessionError("error 4", 4))
        with self._sleep_until(2), self.assertLogs(LOGGER, "WARNING"):
            await self.hub._run()
        self.assertEqual(self.cloud.async_discover.await_count, 2)

    def _takeover_hub(self, session_age=0.0, **kw):
        """A hub whose every connect works for `session_age` s and is then taken over."""
        hub = make_hub([self.door], cloud=self.cloud, **kw)
        hub._client = MagicMock()
        hub._client.close = AsyncMock()

        async def connect_and_run():
            hub._healthy_session = True  # it worked, then the app connected
            hub._session_started = coordinator.monotonic() - session_age
            raise api.NiceSessionError("error 3", 3)

        hub._connect_and_run = connect_and_run
        self.hub = hub
        return hub

    async def test_takeover_by_the_app_makes_ha_yield_with_doubling_wait(self):
        hub = self._takeover_hub()
        with self._sleep_until(5), self.assertLogs(LOGGER, "WARNING") as logs:
            await hub._run()
        self.assertEqual(self.delays, [60, 120, 240, 300, 300])  # doubling, capped at 300
        self.cloud.async_discover.assert_not_awaited()  # credentials are fine
        self.assertTrue(any("taken over" in m and "MyNice app" in m for m in logs.output))
        self.assertFalse(hub.available_for(1))

    async def test_yield_times_are_configurable(self):
        hub = self._takeover_hub(yield_initial=10, yield_max=40)
        with self._sleep_until(4), self.assertLogs(LOGGER, "WARNING"):
            await hub._run()
        self.assertEqual(self.delays, [10, 20, 40, 40])

    async def test_max_wait_is_never_shorter_than_the_first_wait(self):
        hub = make_hub([self.door], yield_initial=90, yield_max=30)
        self.assertEqual((hub.yield_initial, hub.yield_max), (90.0, 90.0))

    async def test_a_long_lived_session_resets_the_takeover_count(self):
        hub = self._takeover_hub(session_age=700)  # lasted longer than yield_reset (600)
        with self._sleep_until(3), self.assertLogs(LOGGER, "WARNING"):
            await hub._run()
        self.assertEqual(self.delays, [60, 60, 60])

    async def test_yield_reset_is_configurable(self):
        hub = self._takeover_hub(session_age=100, yield_reset=50)
        with self._sleep_until(2), self.assertLogs(LOGGER, "WARNING"):
            await hub._run()
        self.assertEqual(self.delays, [60, 60])

    async def test_options_signature_covers_every_setting(self):
        hub = make_hub([self.door], host="1.2.3.4", yield_initial=5, yield_max=50, yield_reset=500)
        self.assertEqual(hub.options_signature, ("1.2.3.4", 5.0, 50.0, 500.0))

    async def test_healthy_session_resets_the_backoff(self):
        calls = {"n": 0}

        async def connect_and_run():
            calls["n"] += 1
            if calls["n"] == 3:  # third attempt connected, got STATUS, then dropped
                self.hub._net_fail = self.hub._proto_fail = 0
            raise api.NiceApiError("dropped")

        self.hub._connect_and_run = connect_and_run
        with self._sleep_until(4), self.assertLogs(LOGGER, "WARNING"):
            await self.hub._run()
        self.assertEqual(self.delays, [5, 10, 5, 10])

    async def test_unavailable_marked_and_socket_closed_on_every_failure(self):
        self.hub._available[1] = True
        self.hub._connect_and_run = AsyncMock(side_effect=api.NiceApiError("x"))
        with self._sleep_until(1), self.assertLogs(LOGGER, "WARNING"):
            await self.hub._run()
        self.assertFalse(self.hub.available_for(1))
        self.hub._client.close.assert_awaited()

    async def test_connection_status_is_per_accessory(self):
        other = {**self.door, "automation_id": 2, "mac": "other"}
        hub = make_hub([self.door, other])
        hub.mode = "cloud"
        hub._set_available("M", True)
        self.assertEqual(hub.connection_for("M"), "cloud")
        self.assertEqual(hub.connection_for("other"), "disconnected")
        hub._set_available("M", False)
        self.assertEqual(hub.connection_for("M"), "disconnected")

    async def test_diagnostics_follow_disconnect_and_retry(self):
        hub = make_hub([self.door], host="127.0.0.1")
        hub._client = MagicMock()
        hub._client.close = AsyncMock()
        observed = []

        async def fail():
            hub.mode = "local"
            hub._healthy_session = True
            hub._session_started = coordinator.monotonic()
            raise api.NiceSessionError("private response", 3)

        async def sleep(delay):
            observed.append(hub.diagnostics_for("M"))
            hub._stopping = True

        hub._connect_and_run = fail
        with patch.object(coordinator.asyncio, "sleep", side_effect=sleep):
            with self.assertLogs(LOGGER, "WARNING"):
                await hub._run()
        info = observed[0]
        self.assertEqual(info["local_ip"], "127.0.0.1")
        self.assertEqual(info["local_control"], "enabled")
        self.assertEqual(info["last_disconnect_reason"], "session rejected (error 3)")
        self.assertEqual(info["last_local_failure"], "session rejected (error 3)")
        self.assertIsNotNone(info["last_disconnect_at"])
        self.assertIsNotNone(info["last_local_failure_at"])
        self.assertEqual(info["consecutive_local_failures"], 1)
        self.assertEqual(info["suspected_app_takeovers"], 1)
        self.assertEqual(info["retry_delay_seconds"], 60)
        self.assertIsNotNone(info["next_reconnect"])
        self.assertIsNone(hub.next_reconnect)
        self.assertIsNone(hub.retry_delay)

    async def test_cloud_diagnostics_notify_each_accessory(self):
        cloud = api.NiceCloud(MagicMock(), token={"_expires_at": 2000000000})
        hub = make_hub([self.door], cloud=cloud)
        dispatch.reset_mock()
        cloud._record_cloud_result("network error")
        info = hub.diagnostics_for("M")
        self.assertEqual(info["last_cloud_api_error"], "network error")
        self.assertIsNotNone(info["last_cloud_api_error_at"])
        self.assertEqual(info["cloud_token_expires"].timestamp(), 2000000000)
        dispatch.assert_any_call(hub.hass, const.SIGNAL_CONNECTION.format("M"))

    async def test_wait_between_retries_can_be_cancelled(self):
        self.hub._connect_and_run = AsyncMock(side_effect=api.NiceApiError("x"))
        with patch.object(coordinator.asyncio, "sleep", side_effect=asyncio.CancelledError):
            with self.assertLogs(LOGGER, "WARNING"), self.assertRaises(asyncio.CancelledError):
                await self.hub._run()
        self.hub._client.close.assert_awaited()

    async def test_manual_reconnect_interrupts_takeover_wait(self):
        hub = self._takeover_hub()
        hub.entry.async_create_background_task.side_effect = (
            lambda hass, coro, name: asyncio.create_task(coro)
        )
        with self.assertLogs(LOGGER, "WARNING"):
            await hub.async_start()
            await wait_for(lambda: hub.retry_delay == 60)
        self.assertEqual(hub._takeovers, 1)
        started = asyncio.Event()

        async def hold_session():
            started.set()
            await asyncio.Event().wait()

        hub._connect_and_run = hold_session
        await asyncio.wait_for(hub.async_reconnect(), timeout=1)
        await asyncio.wait_for(started.wait(), timeout=1)
        self.assertIsNone(hub.retry_delay)
        self.assertIsNone(hub.next_reconnect)
        self.assertEqual(hub._takeovers, 1)
        await hub.async_stop()

    async def test_manual_reconnect_rejected_when_stopping_or_without_credentials(self):
        self.hub._stopping = True
        with self.assertRaises(api.NiceApiError):
            await self.hub.async_reconnect()
        self.hub._stopping = False
        self.hub._creds = {}
        with self.assertRaises(api.NiceApiError):
            await self.hub.async_reconnect()

    async def test_cancelled_reconnect_does_not_start_a_new_session(self):
        cleanup_started = asyncio.Event()
        release_cleanup = asyncio.Event()

        async def running_session():
            try:
                await asyncio.Event().wait()
            finally:
                cleanup_started.set()
                await release_cleanup.wait()

        self.hub._task = asyncio.create_task(running_session())
        await asyncio.sleep(0)
        reconnect = asyncio.create_task(self.hub.async_reconnect())
        await asyncio.wait_for(cleanup_started.wait(), timeout=1)
        reconnect.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await reconnect
        self.hub.entry.async_create_background_task.assert_not_called()
        release_cleanup.set()
        await self.hub.async_stop()


class CredentialAndSilenceTests(unittest.IsolatedAsyncioTestCase):
    """Intents of the former DeviceRecoveryTests, for the current hub."""

    def setUp(self):
        self.door = {"automation_id": 10, "device_id": "1", "mac": "gate-mac",
                     "creds": {"user": "old", "password": "00", "controller": "c"}}

    async def test_no_socket_is_opened_when_credentials_are_missing_and_the_cloud_is_down(self):
        hub = make_hub([self.door], cloud=MagicMock())
        hub._creds = {}
        hub.cloud.async_discover = AsyncMock(side_effect=api.NiceApiError("cloud unavailable"))
        hub._client = MagicMock()
        hub._client.open = AsyncMock()
        with self.assertLogs(LOGGER, "WARNING"), self.assertRaises(api.NiceApiError):
            await hub._connect_and_run()
        hub._client.open.assert_not_awaited()

    async def test_refreshed_credentials_replace_the_old_ones(self):
        fresh = {**self.door, "creds": {"user": "new", "password": "11", "controller": "c2"}}
        cloud = MagicMock()
        cloud.async_discover = AsyncMock(return_value=[fresh])
        hub = make_hub([self.door], cloud=cloud)
        self.assertTrue(await hub._refresh_credentials())
        self.assertEqual(hub._creds["gate-mac"]["user"], "new")

    async def test_cloud_without_credentials_keeps_the_gate_unrefreshed(self):
        cloud = MagicMock()
        cloud.async_discover = AsyncMock(return_value=[{**self.door, "creds": None}])
        hub = make_hub([self.door], cloud=cloud)
        with self.assertLogs(LOGGER, "WARNING"):
            self.assertFalse(await hub._refresh_credentials())

    async def test_a_silent_socket_is_given_up_after_missing_status_replies(self):
        hub = make_hub([self.door])
        client = MagicMock()
        client.sessions = {"gate-mac": MagicMock()}
        client.read_frame = AsyncMock(return_value=None)
        client.send_status = AsyncMock()
        client.send_info = AsyncMock()
        hub._client = client
        clock = iter([0.0, 0.0] + [coordinator.KEEPALIVE_INTERVAL * 3] * 50)
        with patch.object(coordinator, "monotonic", side_effect=lambda: next(clock)):
            with self.assertRaises(api.NiceApiError) as ctx:
                await hub._session_loop("cloud")
        self.assertIn("timed out", str(ctx.exception))


class HubWithFakeModuleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.local = FakeModule()
        self.cloud_mod = FakeModule()
        self.local_port = await self.local.start()
        self.cloud_port = await self.cloud_mod.start()
        self.addAsyncCleanup(self.local.stop)
        self.addAsyncCleanup(self.cloud_mod.stop)
        for p in (
            patch.object(api, "_ssl_context", return_value=None),
            patch.object(coordinator, "LOCAL_PORT", self.local_port),
            patch.object(coordinator, "PROXY_HOST", "127.0.0.1"),
            patch.object(coordinator, "PROXY_PORT", self.cloud_port),
            patch.object(coordinator, "READ_POLL_INTERVAL", 0.05),
            patch.object(coordinator, "KEEPALIVE_INTERVAL", 0.3),
            patch.object(coordinator, "STATUS_REPLY_TIMEOUT", 1.0),
            patch.object(coordinator, "CONNECT_REPLY_TIMEOUT", 1.0),
        ):
            p.start()
            self.addCleanup(p.stop)
        dispatch.reset_mock()
        self.tasks: list[asyncio.Task] = []

    async def asyncTearDown(self):
        for t in self.tasks:
            t.cancel()
        for t in self.tasks:
            try:
                await t
            except BaseException:  # noqa: BLE001
                pass

    def start(self, hub):
        task = asyncio.create_task(hub._run())
        self.tasks.append(task)
        return task

    async def test_local_connection_gives_state_quickly_and_follows_push_events(self):
        hub = make_hub([make_door(self.local)], host="127.0.0.1")
        self.start(hub)
        await wait_for(lambda: hub.state_for(12345) == "closed")
        self.assertTrue(hub.available_for(12345))
        self.assertEqual(hub.mode, "local")
        self.assertEqual(self.cloud_mod.connects, 0)  # cloud untouched

        for status in ("opening", "open", "closing", "closed"):
            await self.local.push(status)
            await wait_for(lambda s=status: hub.state_for(12345) == s)

    async def test_obstruction_initial_status_events_and_disconnect(self):
        door = make_door(self.local)
        hub = make_hub([door], host="127.0.0.1")
        self.assertIsNone(hub.obstruction_for(12345))
        self.start(hub)
        await wait_for(lambda: hub.available_for(12345))
        self.assertIs(hub.obstruction_for(12345), False)
        dispatch.reset_mock()
        await self.local.push_obstruction("1")
        await wait_for(lambda: hub.obstruction_for(12345) is True)
        dispatch.assert_any_call(hub.hass, const.SIGNAL_OBSTRUCTION.format(12345))
        await self.local.push_obstruction("0")
        await wait_for(lambda: hub.obstruction_for(12345) is False)
        hub._set_available(door["mac"], False)
        self.assertIsNone(hub.obstruction_for(12345))

    async def test_estimated_state_follows_live_opening_events(self):
        self.local.t4_mask = "22"
        door = make_door(self.local)
        hub = make_hub([door], host="127.0.0.1")
        self.start(hub)
        await wait_for(lambda: "partial_open_1" in hub.command_options_for(door))
        await wait_for(lambda: hub.state_for(12345) == "closed")
        hub.restore_calibration_time(12345, 600)
        self.assertEqual(hub.position_estimate_for(12345), "closed")
        hub.select_command(door, "partial_open_1")
        await hub.async_execute_command(door)
        await wait_for(lambda: self.local.changes == ["t4:MDA1"])
        await self.local.push("opening")
        await wait_for(lambda: hub.state_for(12345) == "opening")
        self.assertEqual(hub.position_estimate_for(12345), "opening")
        await self.local.push("stopped")
        await wait_for(lambda: hub.position_estimate_for(12345) == "partially_open")
        await self.local.push("closed")
        await wait_for(lambda: hub.state_for(12345) == "closed")
        self.assertEqual(hub.position_estimate_for(12345), "closed")
        hub._set_calibration_time(12345, 0.000000001)
        await hub.async_door_action(door, "open")
        await wait_for(lambda: self.local.changes == ["t4:MDA1", "open"])
        await self.local.push("opening")
        await wait_for(lambda: hub.state_for(12345) == "opening")
        await self.local.push("open")
        await wait_for(lambda: hub.position_estimate_for(12345) == "fully_open")

    async def test_calibration_over_live_fake_session(self):
        self.local.t4_mask = "0"
        door = make_door(self.local)
        hub = make_hub([door], host="127.0.0.1")
        hub.hass.async_create_task.side_effect = lambda coro, name: asyncio.create_task(coro)
        self.start(hub)
        await wait_for(lambda: hub.calibration_ready_for(door))
        await hub.async_start_calibration(door)
        task = hub._calibration_tasks[12345]
        await wait_for(lambda: self.local.changes == ["open"])
        await self.local.push("opening")
        await self.local.push("open")
        await wait_for(lambda: self.local.changes == ["open", "close"])
        await self.local.push("closing")
        await self.local.push("closed")
        await asyncio.wait_for(task, 2)
        self.assertEqual(hub.calibration_status_for(12345), "valid")
        self.assertGreater(hub.calibration_time_for(12345), 0)
        self.assertEqual(hub.position_estimate_for(12345), "closed")
        self.assertEqual(self.local.changes, ["open", "close"])

    async def test_validation_over_live_fake_session(self):
        door = make_door(self.local)
        hub = make_hub([door], host="127.0.0.1")
        self.start(hub)
        await wait_for(lambda: hub.state_for(12345) == "closed")
        await wait_for(lambda: hub.obstruction_for(12345) is False)
        hub.restore_calibration_time(12345, 600)
        hub.restore_calibration_closing_time(12345, 600)
        await hub.async_door_action(door, "open")
        for state in ("opening", "open", "closing", "closed"):
            await self.local.push(state)
            await wait_for(lambda s=state: hub.state_for(12345) == s)
        self.assertEqual(hub.calibration_status_for(12345), "invalid")
        self.assertIn("opening", hub.calibration_error_for(12345))
        self.assertIsNone(hub.position_estimate_for(12345))

    async def test_obstruction_values_are_routed_only_to_matching_devices(self):
        first = make_door(self.local)
        second = {**first, "automation_id": 12346, "device_id": "2"}
        hub = make_hub([first, second])
        hub._publish_obstructions(first["mac"], {"1": True, "2": False, "3": True})
        self.assertIs(hub.obstruction_for(12345), True)
        self.assertIs(hub.obstruction_for(12346), False)
        hub._publish_obstructions(first["mac"], {"1": None})
        self.assertIsNone(hub.obstruction_for(12345))
        self.assertIs(hub.obstruction_for(12346), False)

    async def test_missing_obstruction_stays_unknown_after_reconnect(self):
        self.local.obstruction = None
        door = make_door(self.local)
        hub = make_hub([door], host="127.0.0.1")
        self.start(hub)
        await wait_for(lambda: hub.available_for(12345))
        self.assertIsNone(hub.obstruction_for(12345))

    async def test_commands_reach_the_module_with_a_valid_signature(self):
        hub = make_hub([make_door(self.local)], host="127.0.0.1")
        self.start(hub)
        await wait_for(lambda: hub.available_for(12345))
        with self.assertLogs(LOGGER, "INFO") as logs:
            await hub.async_door_action(make_door(self.local), "open")
        self.assertTrue(any("open command" in message and "via local" in message
                            for message in logs.output))
        await wait_for(lambda: self.local.changes == ["open"])
        with self.assertRaises(api.NiceApiError):
            await hub.async_door_action({"mac": "unknown"}, "close")
        self.assertEqual(self.local.changes, ["open"])

    async def test_t4_capabilities_gate_commands_on_the_live_session(self):
        self.local.t4_mask = "22"  # step-by-step and partial open 1
        door = make_door(self.local)
        hub = make_hub([door], host="127.0.0.1")
        self.assertEqual(hub.diagnostics_for(door["mac"])["t4_capabilities"], "unknown")
        self.start(hub)
        await wait_for(lambda: hub.t4_actions_for(door) == {"step_by_step", "partial_open_1"})
        self.assertEqual(hub.diagnostics_for(door["mac"])["t4_capabilities"], "reported")
        await hub.async_t4_action(door, "partial_open_1")
        await wait_for(lambda: self.local.changes == ["t4:MDA1"])
        with self.assertRaises(api.NiceApiError):
            await hub.async_t4_action(door, "partial_open_2")
        with self.assertRaises(api.NiceApiError):
            await hub.async_t4_action(door, "unknown")
        self.assertEqual(self.local.changes, ["t4:MDA1"])

    async def test_selected_commands_require_explicit_execution(self):
        self.local.t4_mask = "22"
        door = make_door(self.local)
        hub = make_hub([door], host="127.0.0.1")
        self.assertEqual(hub.command_options_for(door), ["open", "close", "stop"])
        self.assertIsNone(hub.selected_command_for(door))
        with self.assertRaises(api.NiceApiError):
            await hub.async_execute_command(door)
        with self.assertRaises(api.NiceApiError):
            hub.select_command(door, "partial_open_1")

        self.start(hub)
        await wait_for(lambda: "partial_open_1" in hub.command_options_for(door))
        self.assertEqual(
            hub.command_options_for(door),
            ["open", "close", "stop", "step_by_step", "partial_open_1"],
        )
        expected = []
        for action in ("open", "close", "stop"):
            hub.select_command(door, action)
            self.assertEqual(self.local.changes, expected)
            await hub.async_execute_command(door)
            expected.append(action)
            await wait_for(lambda: self.local.changes == expected)
        await hub.async_execute_command(door)
        expected.append("stop")
        await wait_for(lambda: self.local.changes == expected)
        hub.select_command(door, "partial_open_1")
        self.assertEqual(self.local.changes, expected)
        await hub.async_execute_command(door)
        expected.append("t4:MDA1")
        await wait_for(lambda: self.local.changes == expected)

        hub._t4_allowed.clear()
        self.assertIsNone(hub.selected_command_for(door))
        with self.assertRaises(api.NiceApiError):
            await hub.async_execute_command(door)
        hub._clear_unsupported_commands()
        self.assertNotIn(door["automation_id"], hub._selected_commands)
        hub._t4_allowed[door["mac"]] = {"1": 0x22}
        self.assertIsNone(hub.selected_command_for(door))

        hub.select_command(door, "stop")
        hub._set_available(door["mac"], False)
        with self.assertRaises(api.NiceApiError):
            await hub.async_execute_command(door)
        self.assertEqual(self.local.changes, expected)

    async def test_invalid_t4_capabilities_do_not_interrupt_existing_cover(self):
        self.local.t4_mask = "invalid"
        door = make_door(self.local)
        hub = make_hub([door], host="127.0.0.1")
        with self.assertLogs(LOGGER, "WARNING") as logs:
            self.start(hub)
            await wait_for(lambda: any("T4 capabilities" in msg for msg in logs.output))
        self.assertEqual(hub.connection_for(door["mac"]), "local")
        self.assertEqual(hub.diagnostics_for(door["mac"])["t4_capabilities"], "unknown")
        with self.assertRaises(api.NiceApiError):
            await hub.async_t4_action(door, "step_by_step")
        await hub.async_door_action(door, "open")
        await wait_for(lambda: self.local.changes == ["open"])

    async def test_connection_status_and_cloud_command_after_local_fallback(self):
        door = make_door(self.cloud_mod)
        hub = make_hub([door], host="127.0.0.1")
        transitions = []

        def capture(_hass, signal, *args):
            if signal == const.SIGNAL_CONNECTION.format(door["mac"]):
                transitions.append(hub.connection_for(door["mac"]))

        self.assertEqual(hub.connection_for(door["mac"]), "disconnected")
        with patch.object(coordinator, "LOCAL_PORT", 1), patch.object(
            coordinator, "async_dispatcher_send", side_effect=capture
        ):
            self.start(hub)
            with self.assertLogs(LOGGER, "WARNING"):
                await wait_for(lambda: hub.connection_for(door["mac"]) == "cloud")
            info = hub.diagnostics_for(door["mac"])
            self.assertEqual(info["last_local_result"], "failed")
            self.assertIsNotNone(info["last_local_attempt"])
            self.assertIsNotNone(info["last_local_failure_at"])
            self.assertEqual(info["consecutive_local_failures"], 1)
            self.assertIsNotNone(info["connected_since"])
            self.assertGreaterEqual(info["session_duration_seconds"], 0)
            self.assertIsNotNone(info["last_status_received"])
            self.assertIsNotNone(info["next_local_retry"])
            with self.assertLogs(LOGGER, "INFO") as logs:
                await hub.async_door_action(door, "close")
            await wait_for(lambda: self.cloud_mod.changes == ["close"])
            self.tasks[0].cancel()
            with self.assertRaises(asyncio.CancelledError):
                await self.tasks[0]
        self.assertTrue(any("close command" in message and "via cloud" in message
                            for message in logs.output))
        self.assertEqual(hub.connection_for(door["mac"]), "disconnected")
        self.assertIsNone(hub.diagnostics_for(door["mac"])["connected_since"])
        self.assertIsNone(hub.diagnostics_for(door["mac"])["session_duration_seconds"])
        self.assertIsNone(hub.diagnostics_for(door["mac"])["next_local_retry"])
        self.assertIn("cloud", transitions)
        self.assertEqual(transitions[-1], "disconnected")

    async def test_falls_back_to_cloud_when_the_module_is_unreachable(self):
        hub = make_hub([make_door(self.cloud_mod)], host="127.0.0.1")
        with patch.object(coordinator, "LOCAL_PORT", 1):  # nothing listens there
            self.start(hub)
            with self.assertLogs(LOGGER, "WARNING") as logs:
                await wait_for(lambda: hub.state_for(12345) == "closed")
        self.assertEqual(hub.mode, "cloud")
        self.assertTrue(any("falling back to cloud" in m for m in logs.output))

    async def test_falls_back_to_cloud_when_the_module_rejects_the_session(self):
        self.local.always_error = 3  # exactly today's failure, on the local path
        hub = make_hub([make_door(self.local)], host="127.0.0.1")
        self.cloud_mod.mac = self.local.mac
        self.start(hub)
        with self.assertLogs(LOGGER, "WARNING") as logs:
            await wait_for(lambda: hub.state_for(12345) == "closed")
        self.assertEqual(hub.mode, "cloud")
        self.assertTrue(any("rejected the session" in m and "error 3" in m for m in logs.output))

    async def test_cloud_only_when_no_host_is_configured(self):
        hub = make_hub([make_door(self.cloud_mod)])
        self.start(hub)
        await wait_for(lambda: hub.state_for(12345) == "closed")
        self.assertEqual(hub.mode, "cloud")
        self.assertEqual(self.local.connects, 0)

    async def test_manual_reconnect_switches_from_cloud_to_recovered_local(self):
        self.local.always_error = 3
        self.cloud_mod.mac = self.local.mac
        hub = make_hub([make_door(self.local)], host="127.0.0.1")
        hub.entry.async_create_background_task.side_effect = (
            lambda hass, coro, name: asyncio.create_task(coro)
        )
        self.addAsyncCleanup(hub.async_stop)
        with self.assertLogs(LOGGER, "WARNING"):
            await hub.async_start()
            await wait_for(lambda: hub.mode == "cloud")
        self.local.always_error = None
        await hub.async_reconnect()
        await wait_for(lambda: hub.mode == "local")
        self.assertEqual(self.cloud_mod.connects, 1)
        self.assertGreaterEqual(self.local.connects, 2)

    async def test_manual_reconnect_falls_back_to_cloud_if_local_fails(self):
        self.cloud_mod.mac = self.local.mac
        hub = make_hub([make_door(self.local)], host="127.0.0.1")
        hub.entry.async_create_background_task.side_effect = (
            lambda hass, coro, name: asyncio.create_task(coro)
        )
        self.addAsyncCleanup(hub.async_stop)
        await hub.async_start()
        await wait_for(lambda: hub.mode == "local")
        self.local.always_error = 3
        with self.assertLogs(LOGGER, "WARNING"):
            await hub.async_reconnect()
            await wait_for(lambda: hub.mode == "cloud")
        self.assertEqual(self.cloud_mod.connects, 1)

    async def test_keepalive_keeps_the_session_alive_past_the_module_idle_timeout(self):
        self.local.idle_timeout = 0.5  # module drops idle sessions (real one: ~30 s)
        hub = make_hub([make_door(self.local)], host="127.0.0.1")
        self.start(hub)
        await wait_for(lambda: hub.state_for(12345) == "closed")
        await asyncio.sleep(1.8)  # several idle timeouts
        self.assertEqual(self.local.connects, 1)  # never had to reconnect
        self.assertTrue(hub.available_for(12345))

    async def test_session_error_mid_session_triggers_a_fresh_connect_with_warning(self):
        self.local.idle_timeout = 0.5
        with contextlib.ExitStack() as stack:
            # keepalive slower than the module's idle timeout: the session expires
            stack.enter_context(patch.object(coordinator, "KEEPALIVE_INTERVAL", 1.0))
            stack.enter_context(patch.object(coordinator, "RECONNECT_BACKOFF", 0.2))
            hub = make_hub([make_door(self.local)], host="127.0.0.1", yield_initial=0.2)
            with patch.object(coordinator.asyncio, "sleep", wraps=asyncio.sleep) as sleep:
                self.start(hub)
                with self.assertLogs(LOGGER, "WARNING") as logs:
                    await wait_for(lambda: self.local.connects >= 2, timeout=6)
        self.assertTrue(any("taken over" in m and "error 4" in m for m in logs.output))
        self.assertIn(0.2, [c.args[0] for c in sleep.call_args_list])  # backoff before reconnect
        await wait_for(lambda: hub.state_for(12345) == "closed")

    async def test_returns_to_the_local_path_after_the_retry_interval(self):
        hub = make_hub([make_door(self.local)], host="127.0.0.1")
        self.local.always_error = 3  # local broken at first -> cloud
        self.cloud_mod.mac = self.local.mac
        with patch.object(coordinator, "CLOUD_RETRY_LOCAL_INTERVAL", 0.5):
            self.start(hub)
            with self.assertLogs(LOGGER, "WARNING"):
                await wait_for(lambda: hub.mode == "cloud")
            self.local.always_error = None  # module recovers
            await wait_for(lambda: hub.mode == "local", timeout=6)
            self.assertEqual(hub.connection_for(self.local.mac), "local")
            info = hub.diagnostics_for(self.local.mac)
            self.assertEqual(info["last_local_result"], "connected")
            self.assertEqual(info["consecutive_local_failures"], 0)
            self.assertIsNone(info["next_local_retry"])

    async def test_two_accessories_disable_the_local_ip(self):
        d1, d2 = make_door(self.local, 1), make_door(self.cloud_mod, 2)
        d2["mac"] = "AA:BB:CC:DD:EE:FF"
        with self.assertLogs(LOGGER, "WARNING") as logs:
            hub = make_hub([d1, d2], host="127.0.0.1")
        self.assertIsNone(hub.host)
        self.assertTrue(any("ignored" in m for m in logs.output))
        self.assertEqual(hub.diagnostics_for(d1["mac"])["local_control"],
                         "multiple_accessories")


class LoggingHygieneTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_secret_ever_appears_in_logs(self):
        mod = FakeModule(user="very-secret-user", password_hex="de" * 32)
        port = await mod.start()
        self.addAsyncCleanup(mod.stop)
        mod.always_error = 3
        door = make_door(mod)
        door["creds"]["controller"] = "android_app_SECRETID"
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(api, "_ssl_context", return_value=None))
            stack.enter_context(patch.object(coordinator, "LOCAL_PORT", port))
            stack.enter_context(patch.object(coordinator, "PROXY_PORT", 1))
            stack.enter_context(patch.object(coordinator, "PROXY_HOST", "127.0.0.1"))
            stack.enter_context(patch.object(coordinator, "STATUS_REPLY_TIMEOUT", 0.5))
            stack.enter_context(
                patch.object(coordinator.asyncio, "sleep", side_effect=asyncio.CancelledError)
            )
            logs = stack.enter_context(self.assertLogs(level=logging.DEBUG))
            hub = make_hub([door], host="127.0.0.1")
            hub._client = MagicMock()
            hub._client.close = AsyncMock()
            with self.assertRaises(asyncio.CancelledError):
                await hub._run()
        text = "\n".join(logs.output)
        for secret in ("very-secret-user", "de" * 32, "SECRETID"):
            self.assertNotIn(secret, text)


if __name__ == "__main__":
    unittest.main()
