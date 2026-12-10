"""Guarded calibration of the full opening time."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from time import monotonic

from .api import NiceApiError

MOTION_TIMEOUT = 600.0
START_TIMEOUT = 30.0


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
