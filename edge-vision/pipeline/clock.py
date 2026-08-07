"""Time for the vision pipeline.

`docs/architecture.md` Rule 1 bans wall-clock reads from `sim/`, `hub/` and
`tools/`, for a reason that applies here with full force: a dwell rule that has
to be tested by waiting ninety real seconds is a dwell rule nobody tests. So
every duration in this package is measured against a `Clock`, and the tests
drive a `ManualClock`.

`tools/check_no_wallclock.py` does not scan `edge-vision/`, so this is a
convention rather than a gate at the moment. `test_pipeline.py` closes the gap
for the part that matters: it asserts that no module under `pipeline/` or
`models/` calls `time.time()`, `time.monotonic()`, `datetime.now()` or
`time.sleep()` outside this file.

Two clocks, not one, because they answer different questions:

* **monotonic** ordering frames and measuring dwell. Never goes backwards, has
  no meaning off the box.
* **wall** stamping an event for a human. An RK3588 with no RTC boots at the
  epoch and jumps when NTP lands, which is exactly why nothing downstream is
  allowed to subtract two wall stamps.
"""

from __future__ import annotations

import time
from typing import List, Protocol

__all__ = ["Clock", "SystemClock", "ManualClock"]


class Clock(Protocol):
    def monotonic(self) -> float:
        """Seconds since an arbitrary origin. Strictly non-decreasing."""

    def wall(self) -> float:
        """Unix seconds. May jump. Only ever formatted, never differenced."""

    def sleep(self, seconds: float) -> None:
        """Yield for ``seconds``. A ManualClock advances instead of blocking."""


class SystemClock:
    """The production clock. The only place this package touches the host."""

    def monotonic(self) -> float:
        return time.monotonic()  # noqa: wallclock - the adapter, by definition

    def wall(self) -> float:
        return time.time()  # noqa: wallclock - the adapter, by definition

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)  # noqa: wallclock - the adapter, by definition


class ManualClock:
    """Time under the test's control.

    ``sleep()`` advances instead of blocking, so a component that backs off for
    thirty seconds costs nothing to test and the test still proves the backoff
    happened -- ``sleeps`` records every call.
    """

    def __init__(self, start: float = 1000.0, wall_start: float = 1_760_000_000.0):
        self._t = float(start)
        self._wall = float(wall_start)
        self.sleeps: List[float] = []

    def monotonic(self) -> float:
        return self._t

    def wall(self) -> float:
        return self._wall

    def advance(self, seconds: float) -> float:
        if seconds < 0:
            raise ValueError("a clock does not run backwards")
        self._t += seconds
        self._wall += seconds
        return self._t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.advance(max(0.0, seconds))

    def set_wall(self, unix_seconds: float) -> None:
        """Simulate NTP landing: wall jumps, monotonic does not."""
        self._wall = float(unix_seconds)
