"""Guarded calibration of the full opening time."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from time import monotonic

from .api import NiceApiError

MOTION_TIMEOUT = 600.0
START_TIMEOUT = 30.0
VALIDATION_TOLERANCE = 0.05


class CalibrationError(NiceApiError):
    """Calibration could not safely continue."""


class CalibrationRun:
    """Observe movement events and record an interruption immediately."""

    def __init__(self) -> None:
        self._events: asyncio.Queue[tuple[str, float]] = asyncio.Queue()
        self._aborted = asyncio.Event()
        self.reason: str | None = None

    def abort(self, reason: str) -> None:
        if self.reason is None:
            self.reason = reason
            self._aborted.set()
            self._events.put_nowait(("", monotonic()))

    def check(self) -> None:
        if self.reason is not None:
            raise CalibrationError(self.reason)

    def publish(self, status: str) -> None:
        if status == "stopped":
            self.abort("The gate reported stopped")
        else:
            self._events.put_nowait((status, monotonic()))

    def prepare(self) -> None:
        self.check()
        while not self._events.empty():
            self._events.get_nowait()

    async def send(self, operation: Callable[[], Awaitable[None]]) -> None:
        """Bound a send and stop waiting promptly if calibration is interrupted."""
        self.check()
        send_task = asyncio.create_task(operation())
        abort_task = asyncio.create_task(self._aborted.wait())
        try:
            done, _ = await asyncio.wait(
                (send_task, abort_task), timeout=START_TIMEOUT,
                return_when=asyncio.FIRST_COMPLETED,
            )
            self.check()
            if send_task not in done:
                raise CalibrationError("Timed out sending a gate command")
            await send_task
        finally:
            for task in (send_task, abort_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(send_task, abort_task, return_exceptions=True)

    async def wait_for_movement(self, moving: str, finished: str) -> float:
        started = None
        deadline = monotonic() + START_TIMEOUT
        while True:
            self.check()
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise CalibrationError("Timed out waiting for gate movement")
            try:
                status, timestamp = await asyncio.wait_for(self._events.get(), remaining)
            except asyncio.TimeoutError as err:
                raise CalibrationError("Timed out waiting for gate movement") from err
            self.check()
            if status == moving:
                if started is None:
                    started = timestamp
                    deadline = started + MOTION_TIMEOUT
            elif status == finished and started is not None:
                elapsed = timestamp - started
                if elapsed <= 0 or elapsed > MOTION_TIMEOUT:
                    raise CalibrationError("Invalid movement timing")
                return elapsed
            elif started is not None or status != ("closed" if moving == "opening" else "open"):
                raise CalibrationError("The gate reported unexpected movement")


class CalibrationValidation:
    """Track one uninterrupted opening and closing without commanding movement."""

    def __init__(self, requested_at: float) -> None:
        self.phase = "closed"
        self.requested_at = requested_at
        self.started: float | None = None
        self.opening_time: float | None = None
        self.closing_time: float | None = None
        self.pending = True

    def update(self, status: str, now: float) -> bool:
        """Return whether the reported sequence can still be validated."""
        if self.phase == "closed" and self.opening_time is None and now - self.requested_at > START_TIMEOUT:
            return False
        if status == self.phase:
            return True
        if self.phase == "closed" and status == "opening":
            self.started = now
        elif self.phase == "opening" and status == "open":
            if self.started is None or not 0 < now - self.started <= MOTION_TIMEOUT:
                return False
            self.opening_time = now - self.started
        elif self.phase == "open" and status == "closing":
            self.started = now
        elif self.phase == "closing" and status == "closed":
            if self.started is None or not 0 < now - self.started <= MOTION_TIMEOUT:
                return False
            self.closing_time = now - self.started
        else:
            return False
        self.phase = status
        return True

    @property
    def complete(self) -> bool:
        return not self.pending and self.opening_time is not None and self.closing_time is not None
