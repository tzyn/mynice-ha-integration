"""Estimate gate state from commands and reported movement."""
from __future__ import annotations

import math

MIN_OPENING_TIME = 0.0
MAX_OPENING_TIME = 600.0
START_TIMEOUT = 30.0


def valid_opening_time(value: float) -> bool:
    return math.isfinite(value) and MIN_OPENING_TIME <= value <= MAX_OPENING_TIME


class GatePositionEstimate:
    """Track an opening command until a matching movement completes."""

    def __init__(self) -> None:
        self.minimum_opening_time = 0.0
        self.value: str | None = None
        self._generation = 0
        self._target: str | None = None
        self._command_time = 0.0
        self._started: float | None = None
        self._terminal: tuple[str, float] | None = None
        self._sent = False

    def set_minimum_opening_time(self, seconds: float) -> None:
        if not valid_opening_time(seconds):
            raise ValueError("minimum opening time must be between 0 and 600 seconds")
        self.minimum_opening_time = seconds
        self.reset()

    def reset(self) -> None:
        self._generation += 1
        self.value = None
        self._target = None
        self._started = None
        self._terminal = None
        self._sent = False

    def begin(self, target: str | None, now: float, obstructed: bool | None) -> int:
        self.reset()
        self._target = target if obstructed is not True else None
        self._command_time = now
        return self._generation

    def finish(self, generation: int, sent: bool) -> None:
        if generation != self._generation:
            return
        if not sent:
            self.reset()
            return
        self._sent = True
        self._complete()

    def obstruction(self, obstructed: bool | None) -> None:
        if obstructed is True:
            self.reset()

    def update(self, status: str, now: float) -> None:
        if self._target is None:
            if status in ("opening", "closing", "closed", "stopped"):
                self.value = None
            return
        if self._started is None:
            if status == "stopped" or now - self._command_time > START_TIMEOUT:
                self.reset()
            elif status == "opening":
                self._started = now
            return
        if now - self._started > MAX_OPENING_TIME:
            self.reset()
        elif self._terminal is not None and status != self._terminal[0]:
            self.reset()
        elif status == "open":
            if self._terminal is None:
                self._terminal = (status, now)
            self._complete()
        elif status != "opening":
            self.reset()

    def _complete(self) -> None:
        if not self._sent or self._terminal is None or self._started is None:
            return
        status, stopped_at = self._terminal
        if self._target == "partial":
            self.value = "partially_open"
        elif status == "open" and stopped_at - self._started >= self.minimum_opening_time:
            self.value = "fully_open"
        else:
            self.value = None
        self._target = None
        self._started = None
        self._terminal = None
