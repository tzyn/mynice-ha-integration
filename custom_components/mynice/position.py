"""Estimate gate state from observed opening duration."""
from __future__ import annotations

import math

MAX_OPENING_TIME = 600.0
DEFAULT_THRESHOLD = 95.0


def valid_opening_time(value: float) -> bool:
    return math.isfinite(value) and 0 < value <= MAX_OPENING_TIME


def valid_threshold(value: float) -> bool:
    return math.isfinite(value) and 1 <= value <= 100


class GatePositionEstimate:
    """Classify a closed-to-open movement against a calibrated reference."""

    def __init__(self) -> None:
        self._value: str | None = None
        self.reference: float | None = None
        self.threshold = DEFAULT_THRESHOLD
        self._reported_status: str | None = None
        self._last_status: str | None = None
        self._started: float | None = None
        self._terminal: float | None = None
        self._direction: str | None = None
        self._closing_from_full = False
        self._generation = 0
        self._pending = False

    @property
    def value(self) -> str | None:
        if self.reference is None:
            return "uncalibrated"
        if self._reported_status == "closed":
            return "closed"
        return self._value

    def reset(self, *, preserve_reported: bool = False) -> None:
        self._generation += 1
        self._value = None
        if not preserve_reported:
            self._reported_status = None
        self._last_status = None
        self._started = None
        self._terminal = None
        self._direction = None
        self._closing_from_full = False
        self._pending = False

    def set_reference(self, seconds: float) -> None:
        if not valid_opening_time(seconds):
            raise ValueError("opening time must be greater than 0 and at most 600 seconds")
        was_closed = self._last_status == "closed"
        self.reference = seconds
        self.reset(preserve_reported=True)
        if was_closed:
            self._last_status = "closed"

    def set_threshold(self, percent: float) -> None:
        if not valid_threshold(percent):
            raise ValueError("threshold must be between 1 and 100 percent")
        was_closed = self._last_status == "closed"
        self.threshold = percent
        self.reset(preserve_reported=True)
        if was_closed:
            self._last_status = "closed"

    def begin_command(self, action: str | None = None) -> int:
        if action in (
            "stop", "remote_stop", "step_by_step", "master_step_by_step", "slave_step_by_step",
        ) and self._direction is not None:
            self._generation += 1
            self._pending = True
            return self._generation
        last_status = self._last_status
        closing_from_full = self._value == "fully_open"
        self.reset(preserve_reported=True)
        self._last_status = last_status
        self._closing_from_full = closing_from_full
        self._pending = True
        return self._generation

    def finish_command(self, generation: int, sent: bool) -> None:
        if generation != self._generation:
            return
        if not sent:
            self.reset(preserve_reported=True)
            return
        self._pending = False
        self._complete()

    def update(self, status: str, now: float, obstructed: bool | None) -> None:
        self._reported_status = status
        if obstructed is True:
            self.reset(preserve_reported=True)
            return
        previous = self._last_status
        self._last_status = status
        if status == "opening":
            if previous != "opening":
                self._started = now if previous == "closed" else None
                self._terminal = None
                self._direction = "opening"
                self._closing_from_full = False
            self._value = "opening"
        elif status == "closing":
            if previous != "closing":
                self._closing_from_full = self._closing_from_full or self._value == "fully_open"
                self._started = now
                self._terminal = None
                self._direction = "closing"
            self._value = "closing"
        elif status == "stopping" and self._direction is not None:
            pass
        elif (
            (status == "open" and self._direction == "opening")
            or (status == "stopped" and self._direction is not None)
        ):
            self._value = None
            if self._terminal is None:
                self._terminal = now
            if self._started is None:
                self._direction = None
                self._terminal = None
                self._closing_from_full = False
            else:
                self._complete()
        elif status not in ("open", "stopped") or previous != status:
            self._value = None
            self._started = None
            self._terminal = None
            self._direction = None
            self._closing_from_full = False

    def _complete(self) -> None:
        if self._pending or self._started is None or self._terminal is None:
            return
        elapsed = self._terminal - self._started
        if self.reference is not None and 0 < elapsed <= MAX_OPENING_TIME:
            if self._direction == "opening":
                self._value = (
                    "fully_open" if elapsed >= self.reference * self.threshold / 100
                    else "partially_open"
                )
            elif self._direction == "closing" and self._closing_from_full:
                self._value = "partially_open"
        self._started = None
        self._terminal = None
        self._direction = None
        self._closing_from_full = False
