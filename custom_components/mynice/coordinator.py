"""
NiceHub — manages the live device connection for one config entry.

Connection strategy
-------------------
* If a local IP is configured (and the account has exactly one controllable
  accessory) the hub talks NHK straight to the Wi-Fi module (``host:443``).
* If the local attempt fails for any reason it falls back to the Nice cloud
  proxy for that cycle, and tries the module again every
  ``CLOUD_RETRY_LOCAL_INTERVAL`` seconds while it is on the cloud path.
* Session errors (NHK error 3/4) are never retried on the same session: the
  socket is dropped and a fresh CONNECT is made after a backoff. After
  ``PROTOCOL_ERRORS_BEFORE_PAUSE`` such errors in a row the hub pauses for
  ``PROTOCOL_ERROR_PAUSE`` seconds so neither the module nor the account gets
  hammered.
"""
from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta, timezone
from functools import partial
from time import monotonic

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .api import (
    NhkClient,
    NiceApiError,
    NiceAuthError,
    NiceCloud,
    NiceSessionError,
    parse_door_statuses,
    parse_obstructions,
    parse_t4_allowed,
    parse_error,
    raise_for_session_error,
)
from .calibration import CalibrationError, CalibrationRun, CalibrationValidation, VALIDATION_TOLERANCE
from .const import (
    CLOUD_RETRY_LOCAL_INTERVAL,
    CONF_INVALID_CALIBRATIONS,
    DEFAULT_YIELD_INITIAL,
    DEFAULT_YIELD_MAX,
    DEFAULT_YIELD_RESET,
    KEEPALIVE_INTERVAL,
    LOCAL_PORT,
    PROTOCOL_ERROR_PAUSE,
    PROTOCOL_ERRORS_BEFORE_PAUSE,
    PROXY_HOST,
    PROXY_PORT,
    READ_POLL_INTERVAL,
    RECONNECT_BACKOFF,
    RECONNECT_BACKOFF_MAX,
    CONNECT_REPLY_TIMEOUT,
    SIGNAL_AVAILABLE,
    SIGNAL_CONNECTION,
    SIGNAL_COMMAND,
    SIGNAL_OBSTRUCTION,
    SIGNAL_POSITION_ESTIMATE,
    SIGNAL_CALIBRATION,
    SIGNAL_STATE,
    SIGNAL_T4,
    STATUS_REPLY_TIMEOUT,
    T4_ACTIONS,
    DOOR_ACTIONS,
)
from .position import GatePositionEstimate

_LOGGER = logging.getLogger(__name__)

MODE_LOCAL = "local"
MODE_CLOUD = "cloud"


def _failure_reason(err: Exception) -> str:
    """Describe failures without exposing protocol responses or credentials."""
    if isinstance(err, NiceSessionError):
        return f"session rejected (error {err.code})" if err.code else "session rejected"
    if isinstance(err, asyncio.TimeoutError):
        return "timeout"
    if isinstance(err, ConnectionRefusedError):
        return "connection refused"
    if isinstance(err, ConnectionResetError):
        return "connection reset"
    if isinstance(err, OSError):
        return "network error"
    if isinstance(err, NiceApiError):
        if "status timed out" in str(err).lower() or "no status reply" in str(err).lower():
            return "status timeout"
        if "socket closed" in str(err).lower():
            return "socket closed"
        return "device connection failed"
    return "unexpected connection error"


class _TryLocalAgain(Exception):
    """Internal: leave the cloud path to re-probe the local module (not a failure)."""


class NiceHub:
    """Owns discovery results and the single live socket for an account."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        cloud: NiceCloud | None,
        doors: list[dict],
        host: str | None = None,
        on_doors: Callable[[list[dict]], None] | None = None,
        yield_initial: float = DEFAULT_YIELD_INITIAL,
        yield_max: float = DEFAULT_YIELD_MAX,
        yield_reset: float = DEFAULT_YIELD_RESET,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.cloud = cloud
        self.doors = doors
        self.configured_host = (host or "").strip() or None
        self.host = self.configured_host
        self._on_doors = on_doors
        # Priority of the MyNice app: after being taken over, stay away this long,
        # doubling on every repeated takeover up to yield_max.
        self.yield_initial = float(yield_initial)
        self.yield_max = max(float(yield_max), self.yield_initial)
        self.yield_reset = float(yield_reset)
        self._takeovers = 0  # consecutive takeovers without a long-lived session
        self._session_started = 0.0

        self._stopping = False
        self._task: asyncio.Task | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._client = NhkClient()
        self.mode: str | None = None  # MODE_LOCAL / MODE_CLOUD while connected
        self._connecting_mode: str | None = None
        self._last_mode: str | None = None  # last path that connected (log noise control)
        self._states: dict[int, str] = {}  # automation_id -> last DoorStatus
        self._obstructions: dict[int, bool | None] = {}
        self._position_estimates: dict[int, GatePositionEstimate] = {}
        self._calibration_runs: dict[int, CalibrationRun] = {}
        self._calibration_tasks: dict[int, asyncio.Task] = {}
        self._calibration_status: dict[int, str] = {}
        self._calibration_errors: dict[int, str] = {}
        self._calibration_times: dict[int, float] = {}
        self._calibration_closing_times: dict[int, float] = {}
        self._validation_runs: dict[int, CalibrationValidation] = {}
        saved_invalid = entry.data.get(CONF_INVALID_CALIBRATIONS, {})
        if not isinstance(saved_invalid, Mapping) or not all(
            isinstance(key, str) and isinstance(reason, str)
            for key, reason in saved_invalid.items()
        ):
            _LOGGER.error("Nice: invalid saved calibration validity data")
            raise ValueError("Invalid saved calibration validity data")
        self._invalid_calibrations: dict[str, str] = dict(saved_invalid)
        self._available: dict[int, bool] = {}  # automation_id -> session up?
        self._t4_allowed: dict[str, dict[str, int]] = {}
        self._selected_commands: dict[int, str] = {}
        self._healthy_session = False  # True once the current session delivered a STATUS
        self._net_fail = 0  # consecutive network-level failures
        self._proto_fail = 0  # consecutive module/session errors
        self.connected_since: datetime | None = None
        self.last_status: dict[str, datetime] = {}
        self.last_disconnect_at: datetime | None = None
        self.last_disconnect_reason: str | None = None
        self.next_reconnect: datetime | None = None
        self.retry_delay: float | None = None
        self.next_local_retry: datetime | None = None
        self.last_local_attempt: datetime | None = None
        self.last_local_result: str | None = None
        self.last_local_failure_at: datetime | None = None
        self.last_local_failure: str | None = None
        self.local_failures = 0

        # mac -> {device_id -> automation_id} routing table, and mac -> creds
        self._route: dict[str, dict[str, int]] = {}
        self._creds: dict[str, dict] = {}
        for d in doors:
            mac = d.get("mac")
            if mac and d.get("creds"):
                self._route.setdefault(mac, {})[d["device_id"]] = d["automation_id"]
                self._creds[mac] = d["creds"]

        if self.host and len(self._route) > 1:
            _LOGGER.warning(
                "Nice: local IP %s is ignored because this account has %d "
                "accessories; using the cloud path for all of them",
                self.host,
                len(self._route),
            )
            self.host = None
        if self.cloud is not None:
            self.cloud.on_diagnostics = self._notify_diagnostics

    # --- lifecycle --------------------------------------------------------- #
    async def async_start(self) -> None:
        """Spawn the single connection task (if any accessory is controllable)."""
        if not self._creds:
            return
        self._task = self.entry.async_create_background_task(
            self.hass, self._run(), "mynice_connection"
        )

    @property
    def options_signature(self) -> tuple:
        """Settings that need a reload when changed."""
        return (self.configured_host, self.yield_initial, self.yield_max, self.yield_reset)

    async def async_stop(self) -> None:
        self._stopping = True
        async with self._lifecycle_lock:
            for run in self._calibration_runs.values():
                run.abort("Integration is stopping")
            for task in self._calibration_tasks.values():
                task.cancel()
            if self._calibration_tasks:
                await asyncio.gather(*self._calibration_tasks.values(), return_exceptions=True)
            if self._task is not None:
                self._task.cancel()
                try:
                    await self._task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
                self._task = None
            await self._client.close()

    async def async_reconnect(self) -> None:
        """Immediately retry the usual connection strategy, including during backoff."""
        async with self._lifecycle_lock:
            if self._stopping:
                raise NiceApiError("integration is stopping")
            if not self._creds:
                raise NiceApiError("no accessory credentials available")
            if self._task is not None:
                task = self._task
                task.cancel()
                await asyncio.wait({task})
                if not task.cancelled():
                    task.result()
                self._task = None
            if self._stopping:
                raise NiceApiError("integration is stopping")
            _LOGGER.info("Nice: manual reconnect requested; trying the preferred route")
            await self.async_start()

    # --- state access for entities ---------------------------------------- #
    def state_for(self, automation_id: int) -> str | None:
        return self._states.get(automation_id)

    def obstruction_for(self, automation_id: int) -> bool | None:
        return self._obstructions.get(automation_id)

    def position_estimate_for(self, automation_id: int) -> str | None:
        if str(automation_id) in self._invalid_calibrations:
            return None
        estimate = self._position_estimates.get(automation_id)
        return estimate.value if estimate else "uncalibrated"

    def set_opening_threshold(self, automation_id: int, percent: float) -> None:
        estimate = self._position_estimates.setdefault(automation_id, GatePositionEstimate())
        estimate.set_threshold(percent)
        async_dispatcher_send(self.hass, SIGNAL_POSITION_ESTIMATE.format(automation_id))

    def calibration_status_for(self, automation_id: int) -> str:
        if (
            str(automation_id) in self._invalid_calibrations
            and self._calibration_status.get(automation_id) != "running"
        ):
            return "invalid"
        return self._calibration_status.get(automation_id, "idle")

    def calibration_error_for(self, automation_id: int) -> str | None:
        return self._calibration_errors.get(automation_id) or self._invalid_calibrations.get(
            str(automation_id)
        )

    def _save_invalid_calibrations(self) -> None:
        self.hass.config_entries.async_update_entry(
            self.entry,
            data={**self.entry.data, CONF_INVALID_CALIBRATIONS: dict(self._invalid_calibrations)},
        )

    def _finish_validation(self, automation_id: int, validation: CalibrationValidation) -> None:
        if not validation.complete or self._validation_runs.get(automation_id) is not validation:
            return
        self._validation_runs.pop(automation_id)
        opening = self._calibration_times.get(automation_id)
        closing = self._calibration_closing_times.get(automation_id)
        opening_measured = validation.opening_time
        closing_measured = validation.closing_time
        if opening is None or closing is None or opening_measured is None or closing_measured is None:
            return
        differences = [
            f"{direction}: {measured:.1f}s (calibrated {reference:.1f}s)"
            for direction, measured, reference in (
                ("opening", opening_measured, opening),
                ("closing", closing_measured, closing),
            )
            if abs(measured - reference) > reference * VALIDATION_TOLERANCE
        ]
        if not differences:
            return
        reason = "Calibration differs by more than 5%: " + ", ".join(differences)
        self._calibration_errors.pop(automation_id, None)
        self._invalid_calibrations[str(automation_id)] = reason
        self._save_invalid_calibrations()
        _LOGGER.warning("Nice: calibration invalid for %s: %s", automation_id, reason)
        async_dispatcher_send(self.hass, SIGNAL_CALIBRATION.format(automation_id))
        async_dispatcher_send(self.hass, SIGNAL_POSITION_ESTIMATE.format(automation_id))

    def calibration_time_for(self, automation_id: int) -> float | None:
        return self._calibration_times.get(automation_id)

    def restore_calibration_time(self, automation_id: int, seconds: float) -> None:
        if automation_id in self._calibration_times:
            return
        self._set_calibration_time(automation_id, seconds)

    def calibration_closing_time_for(self, automation_id: int) -> float | None:
        return self._calibration_closing_times.get(automation_id)

    def restore_calibration_closing_time(self, automation_id: int, seconds: float) -> None:
        if automation_id in self._calibration_closing_times:
            return
        self._calibration_closing_times[automation_id] = seconds
        async_dispatcher_send(self.hass, SIGNAL_CALIBRATION.format(automation_id))

    def _set_calibration_time(self, automation_id: int, seconds: float) -> None:
        estimate = self._position_estimates.setdefault(automation_id, GatePositionEstimate())
        estimate.set_reference(seconds)
        self._calibration_times[automation_id] = seconds
        async_dispatcher_send(self.hass, SIGNAL_CALIBRATION.format(automation_id))
        async_dispatcher_send(self.hass, SIGNAL_POSITION_ESTIMATE.format(automation_id))

    def calibration_ready_for(self, door: dict) -> bool:
        automation_id = door["automation_id"]
        mac = door.get("mac")
        accessory_automations = self._route.get(mac, {}).values()
        return (
            not self._stopping
            and str(door.get("device_id")) == "1"
            and not any(item in self._calibration_runs for item in accessory_automations)
            and self.available_for(automation_id)
            and self.state_for(automation_id) == "closed"
            and self.obstruction_for(automation_id) is False
        )

    async def async_start_calibration(self, door: dict) -> None:
        """Start an explicitly requested calibration without waiting for movements."""
        if not self.calibration_ready_for(door):
            raise NiceApiError(
                "Calibration requires a closed, connected gate and no obstruction"
            )
        automation_id = door["automation_id"]
        self._validation_runs.pop(automation_id, None)
        run = CalibrationRun()
        self._calibration_runs[automation_id] = run
        self._calibration_status[automation_id] = "running"
        self._calibration_errors.pop(automation_id, None)
        self._notify_calibration(door["mac"])
        self._calibration_tasks[automation_id] = self.hass.async_create_task(
            self._run_calibration(door, run), f"mynice_calibration_{automation_id}"
        )

    async def _run_calibration(self, door: dict, run: CalibrationRun) -> None:
        automation_id = door["automation_id"]
        succeeded = False
        try:
            opening_seconds = await self._calibration_move(door, run, "open")
            closing_seconds = await self._calibration_move(door, run, "close")
            run.check()
            self._calibration_closing_times[automation_id] = closing_seconds
            self._set_calibration_time(automation_id, opening_seconds)
            if str(automation_id) in self._invalid_calibrations:
                del self._invalid_calibrations[str(automation_id)]
                self._save_invalid_calibrations()
                async_dispatcher_send(self.hass, SIGNAL_POSITION_ESTIMATE.format(automation_id))
            self._calibration_status[automation_id] = "completed"
            succeeded = True
        except CalibrationError as err:
            self._calibration_errors[automation_id] = str(err)
            _LOGGER.warning("Nice: calibration interrupted for %s: %s", automation_id, err)
        except (NiceApiError, OSError, asyncio.TimeoutError) as err:
            self._calibration_errors[automation_id] = "Device command failed"
            _LOGGER.warning("Nice: calibration failed for %s: %s", automation_id, err)
        finally:
            if not succeeded:
                self._calibration_status[automation_id] = "failed"
                self._calibration_errors.setdefault(automation_id, "Calibration interrupted")
            self._calibration_runs.pop(automation_id, None)
            self._calibration_tasks.pop(automation_id, None)
            self._notify_calibration(door["mac"])

    def _notify_calibration(self, mac: str) -> None:
        for automation_id in self._route.get(mac, {}).values():
            async_dispatcher_send(self.hass, SIGNAL_CALIBRATION.format(automation_id))

    async def _calibration_move(self, door: dict, run: CalibrationRun, action: str) -> float:
        automation_id = door["automation_id"]
        run.prepare()
        expected = "open" if action == "close" else "closed"

        async def send() -> None:
            run.check()
            if (
                not self.available_for(automation_id)
                or self.obstruction_for(automation_id) is not False
                or self.state_for(automation_id) != expected
            ):
                raise CalibrationError("Gate is not in the expected safe starting state")
            await self.async_door_action(door, action, _calibration=True)

        await run.send(send)
        run.check()
        moving, finished = ("closing", "closed") if action == "close" else ("opening", "open")
        return await run.wait_for_movement(moving, finished)

    def available_for(self, automation_id: int) -> bool:
        return self._available.get(automation_id, False)

    def connection_for(self, mac: str) -> str:
        """Return the active route for an accessory, or disconnected."""
        if self.mode and any(
            self.available_for(automation_id)
            for automation_id in self._route.get(mac, {}).values()
        ):
            return self.mode
        return "disconnected"

    def diagnostics_for(self, mac: str) -> dict[str, datetime | str | int | float | None]:
        """Return current and historical diagnostics for an accessory."""
        cloud = self.cloud
        token = cloud.token if cloud is not None else None
        expires_at = token.get("_expires_at") if token else None
        connected_since = (
            self.connected_since if self.connection_for(mac) != "disconnected" else None
        )
        return {
            "local_ip": self.configured_host,
            "t4_capabilities": "reported" if mac in self._t4_allowed else "unknown",
            "local_control": (
                "enabled" if self.host else
                "multiple_accessories" if self.configured_host else "not_configured"
            ),
            "connected_since": connected_since,
            "session_duration_seconds": (
                max(0, int((datetime.now(timezone.utc) - connected_since).total_seconds()))
                if connected_since else None
            ),
            "last_status_received": self.last_status.get(mac),
            "last_disconnect_at": self.last_disconnect_at,
            "last_disconnect_reason": self.last_disconnect_reason,
            "suspected_app_takeovers": self._takeovers,
            "next_reconnect": self.next_reconnect,
            "retry_delay_seconds": self.retry_delay,
            "last_local_attempt": self.last_local_attempt,
            "last_local_result": self.last_local_result,
            "last_local_failure_at": self.last_local_failure_at,
            "last_local_failure": self.last_local_failure,
            "consecutive_local_failures": self.local_failures,
            "next_local_retry": self.next_local_retry,
            "last_cloud_api_success": cloud.last_success if cloud is not None else None,
            "last_cloud_api_error_at": cloud.last_error_at if cloud is not None else None,
            "last_cloud_api_error": cloud.last_error if cloud is not None else None,
            "cloud_token_expires": (
                datetime.fromtimestamp(expires_at, timezone.utc) if expires_at else None
            ),
        }

    def _notify_diagnostics(self) -> None:
        for mac in self._route:
            async_dispatcher_send(self.hass, SIGNAL_CONNECTION.format(mac))

    # --- commands ---------------------------------------------------------- #
    async def _send_tracked_command(
        self, door: dict, send: Callable[[], Awaitable[None]], *, calibration: bool = False,
        validation_action: str | None = None,
    ) -> None:
        automation_id = door["automation_id"]
        run = self._calibration_runs.get(automation_id)
        if calibration:
            if run is None:
                raise CalibrationError("Calibration is no longer active")
            run.check()
        else:
            for other_id in self._route.get(door.get("mac"), {}).values():
                other_run = self._calibration_runs.get(other_id)
                if other_run is not None:
                    other_run.abort("Another gate command interrupted calibration")
        for other_id in self._route.get(door.get("mac"), {}).values():
            if other_id != automation_id:
                self._validation_runs.pop(other_id, None)
            if other_id != automation_id and other_id in self._position_estimates:
                self._position_estimates[other_id].reset(preserve_reported=True)
                async_dispatcher_send(self.hass, SIGNAL_POSITION_ESTIMATE.format(other_id))
        validation = self._validation_runs.pop(automation_id, None)
        if (
            not calibration and validation_action == "open"
            and str(door.get("device_id")) == "1"
            and self.available_for(automation_id)
            and self.state_for(automation_id) == "closed"
            and self.obstruction_for(automation_id) is False
            and automation_id in self._calibration_times
            and automation_id in self._calibration_closing_times
            and str(automation_id) not in self._invalid_calibrations
        ):
            validation = CalibrationValidation(monotonic())
        elif (
            not calibration and validation_action == "close"
            and validation is not None and validation.phase == "open"
            and not validation.pending
        ):
            validation.pending = True
        else:
            validation = None
        if validation is not None:
            self._validation_runs[automation_id] = validation
        estimate = self._position_estimates.setdefault(automation_id, GatePositionEstimate())
        generation = estimate.begin_command()
        async_dispatcher_send(self.hass, SIGNAL_POSITION_ESTIMATE.format(automation_id))
        sent = False
        try:
            await send()
            sent = True
        finally:
            if validation is not None and self._validation_runs.get(automation_id) is validation:
                if sent:
                    validation.pending = False
                    self._finish_validation(automation_id, validation)
                else:
                    self._validation_runs.pop(automation_id)
            previous = estimate.value
            estimate.finish_command(generation, sent)
            if estimate.value != previous:
                async_dispatcher_send(self.hass, SIGNAL_POSITION_ESTIMATE.format(automation_id))

    async def async_door_action(self, door: dict, action: str, *, _calibration: bool = False) -> None:
        """Send open/close/stop for a door over the live socket."""
        mac = door.get("mac")
        if not self._client.connected or not self._client.has_session(mac):
            raise NiceApiError(f"device {mac} is not connected")
        _LOGGER.info(
            "Nice: sending %s command to %s via %s",
            action, mac, self.mode or self._connecting_mode,
        )
        await self._send_tracked_command(
            door, lambda: self._client.send_change(mac, action),
            calibration=_calibration, validation_action=action,
        )

    def t4_actions_for(self, door: dict) -> set[str]:
        mac, device_id = door.get("mac"), str(door.get("device_id", ""))
        mask = self._t4_allowed.get(mac, {}).get(device_id)
        if mask is None:
            return set()
        return {name for name, bit in T4_ACTIONS.items() if mask & (1 << bit)}

    def command_options_for(self, door: dict) -> list[str]:
        supported = self.t4_actions_for(door)
        return [*DOOR_ACTIONS, *(action for action in T4_ACTIONS if action in supported)]

    def selected_command_for(self, door: dict) -> str | None:
        command = self._selected_commands.get(door["automation_id"])
        return command if command in self.command_options_for(door) else None

    def select_command(self, door: dict, command: str) -> None:
        if command not in self.command_options_for(door):
            raise NiceApiError(f"command {command} is not available for this device")
        self._selected_commands[door["automation_id"]] = command
        async_dispatcher_send(self.hass, SIGNAL_COMMAND.format(door["automation_id"]))

    def _clear_unsupported_commands(self) -> None:
        for door in self.doors:
            automation_id = door.get("automation_id")
            if automation_id in self._selected_commands and self.selected_command_for(door) is None:
                del self._selected_commands[automation_id]
                async_dispatcher_send(self.hass, SIGNAL_COMMAND.format(automation_id))

    async def async_execute_command(self, door: dict) -> None:
        command = self.selected_command_for(door)
        if command is None:
            raise NiceApiError("no available command selected")
        if not self.available_for(door["automation_id"]):
            raise NiceApiError("device is not available")
        if command in DOOR_ACTIONS:
            await self.async_door_action(door, command)
        else:
            await self.async_t4_action(door, command)

    async def async_t4_action(self, door: dict, action: str, *, _calibration: bool = False) -> None:
        """Send an advertised, supported routine command on the live session."""
        mac, device_id = door.get("mac"), str(door.get("device_id", ""))
        if action not in self.t4_actions_for(door):
            raise NiceApiError(f"T4 command {action} is not available for this device")
        if not self._client.connected or not self._client.has_session(mac):
            raise NiceApiError(f"device {mac} is not connected")
        _LOGGER.info("Nice: sending %s command to %s via %s", action, mac, self.mode)
        send = partial(self._client.send_t4_change, mac, device_id, T4_ACTIONS[action])
        if action in ("courtesy_light_timer", "courtesy_light_toggle"):
            await send()
        else:
            await self._send_tracked_command(door, send, calibration=_calibration)

    # --- internals --------------------------------------------------------- #
    def _set_available(self, mac: str, available: bool) -> None:
        for automation_id in self._route.get(mac, {}).values():
            self._available[automation_id] = available
            if not available:
                self._validation_runs.pop(automation_id, None)
                self._obstructions.pop(automation_id, None)
                run = self._calibration_runs.get(automation_id)
                if run:
                    run.abort("The gate disconnected")
                estimate = self._position_estimates.get(automation_id)
                if estimate:
                    estimate.reset()
            async_dispatcher_send(
                self.hass, SIGNAL_AVAILABLE.format(automation_id), available
            )
        async_dispatcher_send(self.hass, SIGNAL_CONNECTION.format(mac))

    def _publish_obstructions(self, mac: str, values: dict[str, bool | None]) -> None:
        route = self._route.get(mac, {})
        for device_id, value in values.items():
            automation_id = route.get(device_id)
            if automation_id is None or self.obstruction_for(automation_id) == value:
                continue
            self._obstructions[automation_id] = value
            if value is not False:
                self._validation_runs.pop(automation_id, None)
            run = self._calibration_runs.get(automation_id)
            if run and value is not False:
                run.abort("Obstruction detected or obstruction state unknown")
            estimate = self._position_estimates.get(automation_id)
            if estimate:
                old_value = estimate.value
                if value is True:
                    estimate.reset(preserve_reported=True)
                if estimate.value != old_value:
                    async_dispatcher_send(self.hass, SIGNAL_POSITION_ESTIMATE.format(automation_id))
            async_dispatcher_send(self.hass, SIGNAL_OBSTRUCTION.format(automation_id))

    def _publish(self, mac: str, statuses: dict[str, str]) -> None:
        self.last_status[mac] = datetime.now(timezone.utc)
        route = self._route.get(mac, {})
        for dev_id, status in statuses.items():
            automation_id = route.get(dev_id)
            if automation_id is None and len(route) == 1:
                # single door on this accessory: accept status regardless of id
                automation_id = next(iter(route.values()))
            if automation_id is None:
                continue
            if self._states.get(automation_id) != status:
                _LOGGER.debug("Nice door %s -> %s", automation_id, status)
            estimate = self._position_estimates.setdefault(automation_id, GatePositionEstimate())
            old_value = estimate.value
            now = monotonic()
            estimate.update(status, now, self.obstruction_for(automation_id))
            if estimate.value != old_value:
                async_dispatcher_send(self.hass, SIGNAL_POSITION_ESTIMATE.format(automation_id))
            self._states[automation_id] = status
            validation = self._validation_runs.get(automation_id)
            if validation is not None:
                if validation.update(status, now):
                    self._finish_validation(automation_id, validation)
                else:
                    self._validation_runs.pop(automation_id, None)
            run = self._calibration_runs.get(automation_id)
            if run:
                run.publish(status)
            async_dispatcher_send(
                self.hass, SIGNAL_STATE.format(automation_id), status
            )

    def _targets(self) -> list[tuple[str, str, int]]:
        targets: list[tuple[str, str, int]] = []
        if self.host:
            targets.append((MODE_LOCAL, self.host, LOCAL_PORT))
        targets.append((MODE_CLOUD, PROXY_HOST, PROXY_PORT))
        return targets

    async def _refresh_credentials(self) -> bool:
        """Re-fetch accessory credentials from the cloud. True on success."""
        if self.cloud is None:
            return False
        try:
            doors = await self.cloud.async_discover()
        except NiceAuthError as err:
            _LOGGER.warning("Nice: cloud login failed while refreshing credentials: %s", err)
            self.entry.async_start_reauth(self.hass)
            return False
        except NiceApiError as err:
            _LOGGER.warning("Nice: could not refresh credentials from the cloud: %s", err)
            return False
        fresh = {
            d["mac"]: d["creds"]
            for d in doors
            if d.get("mac") in self._route and d.get("creds")
        }
        if not fresh:
            _LOGGER.warning("Nice: the cloud returned no credentials for the gate")
            return False
        self._creds = fresh
        self.doors = doors
        if self._on_doors is not None:
            self._on_doors(doors)
        return True

    async def _connect_target(self, mode: str, host: str, port: int) -> None:
        """Open a socket, CONNECT every accessory and wait for the first STATUS.

        Raises on any failure. Waiting for a real STATUS reply here (instead of
        trusting the CONNECT handshake) is what lets a session error on the
        local path fall back to the cloud path straight away.
        """
        client = NhkClient(host, port)
        self._client = client
        await client.open()
        for mac, creds in self._creds.items():
            try:
                await client.add_session(
                    mac,
                    creds["user"],
                    creds["password"],
                    creds["controller"],
                    timeout=CONNECT_REPLY_TIMEOUT,
                )
            except NiceSessionError:
                raise
            except (NiceApiError, asyncio.TimeoutError, OSError) as err:
                _LOGGER.warning("Nice: could not connect accessory %s: %s", mac, err)
                self._set_available(mac, False)
        if not client.sessions:
            raise NiceApiError("no accessories connected")

        pending = set(client.sessions)
        for mac in list(client.sessions):
            await client.send_status(mac)
        deadline = monotonic() + STATUS_REPLY_TIMEOUT
        while pending:
            left = deadline - monotonic()
            if left <= 0:
                raise NiceApiError(
                    f"no STATUS reply from {', '.join(sorted(pending))} via {mode}"
                )
            frame = await client.read_frame(timeout=left)
            if not frame:
                continue
            raise_for_session_error(frame, f"{mode} path")
            mac = client.route(frame)
            if mac:
                self._publish_obstructions(mac, parse_obstructions(frame))
            statuses = parse_door_statuses(frame) if mac else {}
            if mac and statuses:
                self._publish(mac, statuses)
                self._set_available(mac, True)
                pending.discard(mac)

    async def _session_loop(self, mode: str) -> None:
        """Serve frames and keepalives until something fails (always raises)."""
        client = self._client
        started = last_ka = monotonic()
        last_status = dict.fromkeys(client.sessions, last_ka)
        self._net_fail = self._proto_fail = 0  # first STATUS arrived: healthy
        self._healthy_session = True
        self._session_started = started
        pending_info = dict.fromkeys(client.sessions, started + STATUS_REPLY_TIMEOUT)
        for mac in client.sessions:
            await client.send_info(mac)
        while not self._stopping:
            frame = await client.read_frame(timeout=READ_POLL_INTERVAL)
            if frame:
                raise_for_session_error(frame, f"{mode} path")
                err = parse_error(frame)
                if err is not None:
                    _LOGGER.warning(
                        "Nice: device reported error %s (%s)", err[0], err[1] or "no info"
                    )
                mac = client.route(frame)
                if mac:
                    self._publish_obstructions(mac, parse_obstructions(frame))
                    if re.search(r'<Response\b[^>]*\btype=["\']INFO["\']', frame):
                        pending_info.pop(mac, None)
                        try:
                            allowed = parse_t4_allowed(frame)
                        except NiceApiError as err:
                            _LOGGER.warning("Nice: T4 capabilities for %s unavailable: %s", mac, err)
                        else:
                            if allowed:
                                self._t4_allowed[mac] = allowed
                                self._clear_unsupported_commands()
                                async_dispatcher_send(self.hass, SIGNAL_T4.format(self.entry.entry_id))
                                async_dispatcher_send(self.hass, SIGNAL_CONNECTION.format(mac))
                            else:
                                _LOGGER.debug("Nice: no T4 capabilities advertised by %s", mac)
                    statuses = parse_door_statuses(frame)
                    if statuses:
                        self._net_fail = self._proto_fail = 0
                        last_status[mac] = monotonic()
                        self._publish(mac, statuses)
                        self._set_available(mac, True)
            now = monotonic()
            for mac, deadline in list(pending_info.items()):
                if now >= deadline:
                    _LOGGER.warning("Nice: no INFO reply from %s; T4 commands unavailable", mac)
                    del pending_info[mac]
            if any(now - got >= KEEPALIVE_INTERVAL * 3 for got in last_status.values()):
                raise NiceApiError("device status timed out")
            if now - last_ka >= KEEPALIVE_INTERVAL:
                for mac in list(client.sessions):
                    await client.send_status(mac)
                last_ka = now
            if (
                mode == MODE_CLOUD
                and self.host
                and now - started >= CLOUD_RETRY_LOCAL_INTERVAL
            ):
                raise _TryLocalAgain

    async def _connect_and_run(self) -> None:
        """Try the targets in order; run the first one that connects."""
        self._healthy_session = False
        if self._t4_allowed:
            self._t4_allowed.clear()
            self._clear_unsupported_commands()
            async_dispatcher_send(self.hass, SIGNAL_T4.format(self.entry.entry_id))
            self._notify_diagnostics()
        if not self._creds and not await self._refresh_credentials():
            raise NiceApiError("no accessory credentials available")
        errors: list[Exception] = []
        targets = self._targets()
        for index, (mode, host, port) in enumerate(targets):
            self._connecting_mode = mode
            if mode == MODE_LOCAL:
                self.last_local_attempt = datetime.now(timezone.utc)
                self.last_local_result = "in_progress"
                self._notify_diagnostics()
            try:
                await self._connect_target(mode, host, port)
            except asyncio.CancelledError:
                raise
            except (NiceApiError, asyncio.TimeoutError, OSError) as err:
                self._connecting_mode = None
                if mode == MODE_LOCAL:
                    self.last_local_result = "failed"
                    self.last_local_failure = _failure_reason(err)
                    self.last_local_failure_at = datetime.now(timezone.utc)
                    self.local_failures += 1
                for mac in self._route:
                    self._set_available(mac, False)
                await self._client.close()
                errors.append(err)
                if index + 1 < len(targets):
                    # While we are parked on the cloud path the periodic local
                    # re-probe is expected to fail; keep that out of WARNING.
                    log = (
                        _LOGGER.debug
                        if mode == MODE_LOCAL and self._last_mode == MODE_CLOUD
                        else _LOGGER.warning
                    )
                    log(
                        "Nice: %s connection to %s failed (%s); falling back to %s",
                        mode,
                        host,
                        str(err) or type(err).__name__,
                        targets[index + 1][0],
                    )
                continue
            if self._last_mode != mode:
                _LOGGER.info("Nice: connected via %s path (%s)", mode, host)
            self.mode = self._last_mode = mode
            self._connecting_mode = None
            self.connected_since = datetime.now(timezone.utc)
            if mode == MODE_LOCAL:
                self.last_local_result = "connected"
                self.local_failures = 0
            elif self.host:
                self.next_local_retry = self.connected_since + timedelta(
                    seconds=CLOUD_RETRY_LOCAL_INTERVAL
                )
            self._notify_diagnostics()
            await self._session_loop(mode)
            return
        # Every target failed: surface a session error in preference, since it
        # selects the (slower) protocol-error backoff.
        for err in reversed(errors):
            if isinstance(err, NiceSessionError):
                raise err
        raise errors[-1]

    @staticmethod
    def _backoff(count: int) -> float:
        return min(RECONNECT_BACKOFF * 2 ** (count - 1), RECONNECT_BACKOFF_MAX)

    async def _run(self) -> None:
        """Maintain the connection, reconnecting with backoff on any failure."""
        while not self._stopping:
            delay = 0.0
            try:
                await self._connect_and_run()
            except asyncio.CancelledError:
                raise
            except _TryLocalAgain:
                _LOGGER.debug("Nice: re-probing the local module")
            except NiceSessionError as err:
                self._record_disconnect(err)
                if self._healthy_session:
                    # A session that worked and then got rejected was taken over by
                    # another client using the same identity (the MyNice app): the
                    # module keeps ONE session per identity. The credentials are
                    # fine, so skip the cloud and give the app priority: stay away
                    # for a while, longer each time it happens again.
                    self._net_fail = self._proto_fail = 0
                    if monotonic() - self._session_started >= self.yield_reset:
                        self._takeovers = 0
                    self._takeovers += 1
                    delay = min(
                        self.yield_initial * 2 ** (self._takeovers - 1), self.yield_max
                    )
                    _LOGGER.warning(
                        "Nice: the session was taken over, probably by the MyNice app "
                        "(%s); the gate is unavailable in Home Assistant and I stay away "
                        "for %d s so the app can work (takeover %d in a row)",
                        err,
                        delay,
                        self._takeovers,
                    )
                else:
                    self._net_fail = 0
                    self._proto_fail += 1
                    delay = (
                        PROTOCOL_ERROR_PAUSE
                        if self._proto_fail >= PROTOCOL_ERRORS_BEFORE_PAUSE
                        else self._backoff(self._proto_fail)
                    )
                    _LOGGER.warning(
                        "Nice: session rejected (%s); reconnecting in %d s "
                        "(failure %d in a row)",
                        err,
                        delay,
                        self._proto_fail,
                    )
            except Exception as err:  # noqa: BLE001
                self._record_disconnect(err)
                self._net_fail += 1
                delay = self._backoff(self._net_fail)
                _LOGGER.warning(
                    "Nice: connection lost (%s); reconnecting in %d s "
                    "(failure %d in a row)",
                    str(err) or type(err).__name__,
                    delay,
                    self._net_fail,
                )
            finally:
                self.mode = None
                self._connecting_mode = None
                self.connected_since = None
                self.next_local_retry = None
                for mac in self._route:
                    self._set_available(mac, False)
                await self._client.close()
            if self._stopping:
                break
            if delay and self._proto_fail and not self._healthy_session:
                # Rejected before it ever worked: the credentials may have changed.
                await self._refresh_credentials()
            if delay:
                self.retry_delay = delay
                self.next_reconnect = datetime.now(timezone.utc) + timedelta(seconds=delay)
                self._notify_diagnostics()
                try:
                    await asyncio.sleep(delay)
                finally:
                    self.retry_delay = None
                    self.next_reconnect = None
                    self._notify_diagnostics()

    def _record_disconnect(self, err: Exception) -> None:
        if self.mode is None:
            return
        now = datetime.now(timezone.utc)
        reason = _failure_reason(err)
        self.last_disconnect_at = now
        self.last_disconnect_reason = reason
        if self.mode == MODE_LOCAL:
            self.last_local_failure_at = now
            self.last_local_failure = reason
            self.local_failures += 1
