"""Time is injected so tests can move it forward instantly.

No other module may call time.time() or time.sleep(): they all ask a Clock.
"""

from __future__ import annotations

import time
from typing import Protocol


class Clock(Protocol):
    def now(self) -> float:
        """Seconds since the Unix epoch."""

    def sleep(self, seconds: float) -> None:
        ...


class RealClock:
    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


# 2026-01-01T00:00:00Z, so timestamps in test output are readable dates.
FAKE_EPOCH = 1767225600.0


class FakeClock:
    """A clock that only moves when told to."""

    def __init__(self, start: float = FAKE_EPOCH) -> None:
        self.start = start
        self.current = start

    def now(self) -> float:
        return self.current

    def sleep(self, seconds: float) -> None:
        self.advance(seconds)

    def advance(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("time cannot go backwards")
        self.current += seconds

    @property
    def elapsed(self) -> float:
        """Seconds since the clock was created."""
        return self.current - self.start
