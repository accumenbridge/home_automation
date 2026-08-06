"""Deterministic virtual clock.

Every simulated device, every physics model and (from Phase 3) the hub agent
read time from a :class:`VirtualClock` instance.  Nothing in the test suite is
allowed to call :func:`time.sleep` or read the wall clock -- a three-month
appliance-baseline run has to finish in a couple of seconds, which is only
possible if time is a number we control.

The clock is a discrete-event scheduler:

* callbacks are held in a heap keyed by virtual time
* :meth:`advance` walks the heap in time order, firing everything due
* ``max_step`` bounds how far time can jump between two ticks so that periodic
  integrators (thermal, tank, energy) never see an unbounded ``dt``

Because everything is event driven, an eight-week scenario costs as many
callbacks as it schedules -- not as many seconds as it spans.
"""

from __future__ import annotations

import heapq
import itertools
import math
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Callable, Iterable, Optional, Union

__all__ = [
    "IST",
    "VirtualClock",
    "TimerHandle",
    "WallClockBanned",
    "parse_when",
]

#: Asia/Kolkata.  Fixed offset -- India has no DST, so a fixed zone is exact.
IST = timezone(timedelta(hours=5, minutes=30), name="IST")

#: Default epoch for scenarios that do not name a start date.
DEFAULT_START = datetime(2025, 6, 1, 0, 0, 0, tzinfo=IST)


class WallClockBanned(RuntimeError):
    """Raised when simulation code reaches for real time."""


@dataclass(order=True)
class _Event:
    when: float
    seq: int
    handle: "TimerHandle" = field(compare=False)


class TimerHandle:
    """Cancellable reference to a scheduled callback."""

    __slots__ = ("callback", "period", "cancelled", "name", "_clock")

    def __init__(
        self,
        clock: "VirtualClock",
        callback: Callable[[], None],
        period: Optional[float],
        name: str,
    ) -> None:
        self._clock = clock
        self.callback = callback
        self.period = period
        self.cancelled = False
        self.name = name

    def cancel(self) -> None:
        if not self.cancelled:
            self.cancelled = True
            self._clock._note_cancelled()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        state = "cancelled" if self.cancelled else "active"
        return f"<TimerHandle {self.name!r} {state} period={self.period}>"


WhenLike = Union[str, datetime, dtime, float, int, timedelta]


def parse_when(
    value: WhenLike,
    *,
    reference: datetime,
    origin: Optional[datetime] = None,
) -> datetime:
    """Resolve a scenario time expression against ``reference``.

    Accepted forms::

        "06:00"                  next occurrence of 06:00 at or after reference
        "06:00:30"               same, with seconds
        "+90s" / "+5m" / "+2h"   relative to reference
        "D2 06:00"               06:00 on day 2 of the scenario (day 1 == start)
        "2025-06-03T06:00:00"    absolute ISO timestamp
        datetime / time / number

    ``"D<n> HH:MM"`` counts days from ``origin`` -- the scenario start -- which
    is what long scenarios (eight-week fridge degradation) need.  It must not be
    anchored to ``reference``: a timeline stepping D1, D2, D3 would then mean
    "one day after now" at each step, and the error compounds (day 1, 2, 4, 7,
    11, ...), so a fourteen-entry timeline silently spans ninety-two days.
    """
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=reference.tzinfo)
    if isinstance(value, timedelta):
        return reference + value
    if isinstance(value, (int, float)):
        return reference + timedelta(seconds=float(value))
    if isinstance(value, dtime):
        return _next_occurrence(reference, value)

    text = str(value).strip()
    if not text:
        raise ValueError("empty time expression")

    if text[0] in "+-":
        return reference + timedelta(seconds=_parse_duration(text))

    if text[0] in "Dd" and " " in text and text[1:2].isdigit():
        day_part, _, clock_part = text.partition(" ")
        day_index = int(day_part[1:])
        if day_index < 1:
            raise ValueError(f"day index must be >= 1 in {value!r}")
        anchor = (origin or reference).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        base = anchor + timedelta(days=day_index - 1)
        return _combine(base.date(), _parse_clock(clock_part), reference.tzinfo)

    if "T" in text or text.count("-") >= 2:
        parsed = datetime.fromisoformat(text)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=reference.tzinfo)

    return _next_occurrence(reference, _parse_clock(text))


def _parse_clock(text: str) -> dtime:
    parts = text.split(":")
    if not 2 <= len(parts) <= 3:
        raise ValueError(f"expected HH:MM[:SS], got {text!r}")
    hh, mm = int(parts[0]), int(parts[1])
    ss = int(parts[2]) if len(parts) == 3 else 0
    return dtime(hh, mm, ss)


def _combine(day: date, clock: dtime, tz) -> datetime:
    return datetime.combine(day, clock).replace(tzinfo=tz)


def _next_occurrence(reference: datetime, clock: dtime) -> datetime:
    candidate = _combine(reference.date(), clock, reference.tzinfo)
    if candidate < reference:
        candidate += timedelta(days=1)
    return candidate


_UNITS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0, "w": 604800.0}


def _parse_duration(text: str) -> float:
    """``"+90s"``, ``"2h"``, ``"1h30m"``, ``"-5m"`` -> seconds."""
    text = text.strip()
    sign = 1.0
    if text[0] == "+":
        text = text[1:]
    elif text[0] == "-":
        sign = -1.0
        text = text[1:]

    total = 0.0
    number = ""
    seen_unit = False
    for char in text:
        if char.isdigit() or char == ".":
            number += char
        elif char in _UNITS:
            if not number:
                raise ValueError(f"bad duration {text!r}")
            total += float(number) * _UNITS[char]
            number = ""
            seen_unit = True
        else:
            raise ValueError(f"bad duration {text!r}")
    if number:
        total += float(number)  # bare number means seconds
        seen_unit = True
    if not seen_unit:
        raise ValueError(f"bad duration {text!r}")
    return sign * total


class VirtualClock:
    """Discrete-event virtual clock.

    Args:
        start: virtual wall time at t=0.
        max_step: the clock never advances more than this many virtual seconds
            without giving periodic subscribers a tick.  Integrators rely on it
            to keep ``dt`` bounded.
    """

    def __init__(
        self,
        start: datetime = DEFAULT_START,
        *,
        max_step: float = 60.0,
    ) -> None:
        if start.tzinfo is None:
            start = start.replace(tzinfo=IST)
        self._start = start
        self._elapsed = 0.0
        self._queue: list[_Event] = []
        self._counter = itertools.count()
        self._frozen = False
        self._cancelled = 0
        self._max_step = float(max_step)
        self._depth = 0

    # ------------------------------------------------------------------ time

    @property
    def start(self) -> datetime:
        return self._start

    @property
    def now(self) -> datetime:
        """Current virtual wall time."""
        return self._start + timedelta(seconds=self._elapsed)

    @property
    def elapsed(self) -> float:
        """Virtual seconds since the start of the run."""
        return self._elapsed

    def monotonic(self) -> float:
        """Monotonic virtual seconds -- the analogue of ``esp_timer``."""
        return self._elapsed

    def millis(self) -> int:
        """Milliseconds since boot, matching the Arduino/ESPHome ``millis()``.

        Firmware lambdas (the triple-flip hold detector) are ported verbatim
        into the virtual devices, so they need this exact shape.
        """
        return int(self._elapsed * 1000.0)

    @property
    def max_step(self) -> float:
        return self._max_step

    @max_step.setter
    def max_step(self, value: float) -> None:
        if value <= 0:
            raise ValueError("max_step must be positive")
        self._max_step = float(value)

    def resolve(self, when: WhenLike) -> datetime:
        """Resolve a scenario time expression against the current time."""
        return parse_when(when, reference=self.now, origin=self._start)

    # ------------------------------------------------------------- freezing

    @property
    def frozen(self) -> bool:
        return self._frozen

    def freeze(self) -> None:
        """Stop time.  :meth:`advance` becomes a no-op until :meth:`unfreeze`."""
        self._frozen = True

    def unfreeze(self) -> None:
        self._frozen = False

    # ------------------------------------------------------------ scheduling

    def at(
        self,
        when: WhenLike,
        callback: Callable[[], None],
        *,
        name: str = "",
    ) -> TimerHandle:
        """Fire ``callback`` once at an absolute virtual time."""
        target = self.resolve(when)
        delay = (target - self.now).total_seconds()
        return self.after(max(0.0, delay), callback, name=name or "at")

    def after(
        self,
        delay: float,
        callback: Callable[[], None],
        *,
        name: str = "",
    ) -> TimerHandle:
        """Fire ``callback`` once, ``delay`` virtual seconds from now."""
        if not math.isfinite(delay) or delay < 0:
            # NaN compares False against every bound, so an unchecked NaN slips
            # into the heap and destroys its ordering invariant -- after which
            # nothing fires at all and the run reports itself cleanly idle.
            raise ValueError(f"delay must be a finite number >= 0, got {delay!r}")
        handle = TimerHandle(self, callback, None, name or "after")
        self._push(self._elapsed + delay, handle)
        return handle

    def every(
        self,
        period: float,
        callback: Callable[[], None],
        *,
        name: str = "",
        first_delay: Optional[float] = None,
    ) -> TimerHandle:
        """Fire ``callback`` every ``period`` virtual seconds."""
        if not math.isfinite(period) or period <= 0:
            raise ValueError(f"period must be a finite number > 0, got {period!r}")
        delay = period if first_delay is None else first_delay
        if not math.isfinite(delay) or delay < 0:
            # A negative first_delay back-dates the first event, which is the
            # one input that makes _drain_due's missed-period skip reachable --
            # silently swallowing periods that an integrator assumed it got.
            raise ValueError(
                f"first_delay must be a finite number >= 0, got {first_delay!r}"
            )
        handle = TimerHandle(self, callback, float(period), name or "every")
        self._push(self._elapsed + delay, handle)
        return handle

    def cancel(self, handle: Optional[TimerHandle]) -> None:
        if handle is not None:
            handle.cancel()

    def _note_cancelled(self) -> None:
        self._cancelled += 1
        # Cancelled entries are otherwise only reclaimed at the heap head, and
        # the debounce and reconnect paths cancel-and-reschedule constantly, so
        # a long run would accumulate dead events without this sweep.
        if self._cancelled > 64 and self._cancelled * 2 > len(self._queue):
            self._queue = [e for e in self._queue if not e.handle.cancelled]
            heapq.heapify(self._queue)
            self._cancelled = 0

    def _push(self, when: float, handle: TimerHandle) -> None:
        # Quantise to nanoseconds so the heap's ordering agrees with the
        # tolerance _drain_due uses. Without it, two events the drain considers
        # simultaneous are ordered by float noise rather than insertion
        # sequence: after(0.1 + 0.2) inserted first fires *after* after(0.3),
        # on a 5.6e-17 s difference.
        heapq.heappush(self._queue, _Event(round(when, 9), next(self._counter), handle))

    # ------------------------------------------------------------- advancing

    def advance(self, seconds: float) -> None:
        """Advance virtual time by ``seconds``, firing everything due.

        Computed in float seconds rather than through ``datetime``, whose
        microsecond resolution would otherwise quantise sub-microsecond steps
        away entirely -- and the event queue keeps raw floats, so the two paths
        have to agree about resolution.
        """
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError(f"cannot advance by {seconds!r}")
        self._advance_to_elapsed(self._elapsed + seconds)

    def advance_to(self, when: WhenLike) -> None:
        """Advance virtual time to ``when``, firing everything due.

        Advancing to a time in the past is a no-op, which lets a scenario
        timeline list two actions at the same instant without special cases.
        """
        target = self.resolve(when)
        if self._frozen:
            return
        self._advance_to_elapsed((target - self._start).total_seconds())

    def _advance_to_elapsed(self, target_elapsed: float) -> None:
        if self._frozen:
            return
        if self._depth:
            # A callback that advances the clock overshoots the caller's target
            # and can never be walked back, after which every later timeline
            # entry earlier than the overshoot is silently dropped.
            raise RuntimeError(
                "re-entrant advance(): a scheduled callback advanced the clock. "
                "Schedule follow-up work with clock.after() instead of advancing "
                "from inside a callback."
            )
        if target_elapsed <= self._elapsed:
            self._drain_due(self._elapsed)
            return

        self._depth += 1
        try:
            while self._elapsed < target_elapsed:
                step_limit = min(target_elapsed, self._elapsed + self._max_step)
                next_event = self._peek()
                stop = step_limit if next_event is None else min(step_limit, next_event)
                self._elapsed = max(self._elapsed, stop)
                self._drain_due(self._elapsed)
        finally:
            self._depth -= 1

    def jump_to(self, when: WhenLike) -> None:
        """Alias for :meth:`advance_to` -- reads better in scenario code."""
        self.advance_to(when)

    def run_for(self, seconds: float) -> None:
        """Alias for :meth:`advance` -- reads better in tests."""
        self.advance(seconds)

    def _peek(self) -> Optional[float]:
        while self._queue and self._queue[0].handle.cancelled:
            heapq.heappop(self._queue)
        return self._queue[0].when if self._queue else None

    def _drain_due(self, now_elapsed: float) -> None:
        """Fire every event scheduled at or before ``now_elapsed``.

        A callback may schedule new work at the current instant; the loop picks
        it up on the next iteration, so ordering stays deterministic (heap order
        is time, then insertion sequence).
        """
        guard = 0
        while self._queue and self._queue[0].when <= now_elapsed + 1e-9:
            event = heapq.heappop(self._queue)
            handle = event.handle
            if handle.cancelled:
                continue
            if handle.period is not None:
                nxt = event.when + handle.period
                # Skip missed periods rather than firing a burst of catch-ups.
                while nxt <= now_elapsed + 1e-9:
                    nxt += handle.period
                self._push(nxt, handle)
            handle.callback()
            guard += 1
            if guard > 5_000_000:  # pragma: no cover - runaway-loop backstop
                raise RuntimeError(
                    "virtual clock fired 5M events at one instant -- "
                    "a callback is almost certainly rescheduling itself at zero delay"
                )

    # --------------------------------------------------------------- helpers

    def pending(self) -> Iterable[TimerHandle]:  # pragma: no cover - debugging
        return [e.handle for e in sorted(self._queue) if not e.handle.cancelled]

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<VirtualClock now={self.now.isoformat()} pending={len(self._queue)}>"
