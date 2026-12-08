"""Guarded calibration of full and partial opening times."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from time import monotonic

from .api import NiceApiError

MOTION_TIMEOUT = 600.0
START_TIMEOUT = 30.0


class ObservedOpening:
    """Measure a Home Assistant opening command from a known closed state."""

    def __init__(self) -> None:
        self._generation = 0
        self._action: str | None = None
        self._command_time = 0.0
        self._started: float | None = None
        self._finished: float | None = None
        self._sent = False

    def reset(self) -> None:
        self._generation += 1
        self._action = None
        self._started = None
        self._finished = None
        self._sent = False

    def begin(self, action: str | None, now: float) -> int:
        self.reset()
        self._action = action
        self._command_time = now
        return self._generation

    def finish(self, generation: int, sent: bool) -> tuple[str, float] | None:
        if generation != self._generation:
            return None
        if not sent:
            self.reset()
            return None
        self._sent = True
        return self._complete()

    def update(self, status: str, now: float) -> tuple[str, float] | None:
        if self._action is None:
            return None
        if self._started is None:
            if now - self._command_time > START_TIMEOUT:
                self.reset()
            elif status == "opening":
                self._started = now
            elif status != "closed":
                self.reset()
        elif now - self._started > MOTION_TIMEOUT:
            self.reset()
        elif status == "open":
            if self._finished is None:
                self._finished = now
            return self._complete()
        elif status != "opening" or self._finished is not None:
            self.reset()
        return None

    def _complete(self) -> tuple[str, float] | None:
        if not self._sent or self._action is None or self._started is None or self._finished is None:
            return None
        duration = self._finished - self._started
        result = (self._action, duration) if 0 < duration <= MOTION_TIMEOUT else None
        self.reset()
        return result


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
                if elapsed <= 0:
                    raise CalibrationError("Invalid movement timing")
                return elapsed
            elif started is not None or status != ("closed" if moving == "opening" else "open"):
                raise CalibrationError("The gate reported unexpected movement")
