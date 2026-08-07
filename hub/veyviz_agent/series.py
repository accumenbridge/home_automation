"""Reading a device state, and the arithmetic every module does on a run of them.

WHY THIS FILE EXISTS
--------------------
Eleven modules were written against the same two problems and each solved them
privately. Ten of them defined a ``_number``; six defined a ``_truthy``; two
defined the same five-line ``_median``; ``vitals`` fitted a least-squares line
twice and ``climate`` a third time. None of the copies was wrong, and that was
the danger: they disagreed at the edges. ``presence._number`` accepted an
infinity where ``guardian._number`` refused it, ``fleet._number`` would have
turned the string ``"3.5"`` into a reading, and ``rules._truthy`` read the state
word ``"open"`` as false while ``house_state._truthy`` read it as true. Those are
the exact places where an unavailable sensor becomes a confident number, which is
the one failure rule 5 of the build contract names by name.

So the rules live here once, and every module imports them:

* **An unknown reading is not a value.** ``UNAVAILABLE`` from the device API
  raises on ``__float__`` and on comparison, deliberately, so that a module which
  averages it into a total gets an exception instead of a wrong number.
  :func:`number` is the one place in the hub allowed to look at it, and what it
  hands back is ``None``.
* **A bool is not a measurement.** A relay's ``True`` is not one watt.
* **NaN and infinity are not readings.** ESPHome sends NaN for a missing state,
  and an infinity poisons every mean computed from the window it lands in.

Duck-typed throughout, never imported from the simulator: the hub ships to real
hardware, where the same idea arrives as a NaN with ``missing_state`` set.

THE FITS
--------
:func:`least_squares` is an ordinary two-parameter fit, and it returns ``None``
rather than a line when the data cannot support one -- every x identical, or
fewer than two points. That refusal is the point. A slope fitted through noise is
worse than no slope: it moves an expectation confidently in whichever direction
the noise leaned, and confidence is what a false alert is made of.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable, List, Optional, Sequence, Tuple, TypeVar

__all__ = [
    "TRUE_WORDS",
    "truthy",
    "number",
    "is_unknown",
    "readable",
    "text",
    "mean",
    "median",
    "LinearFit",
    "least_squares",
    "solve_symmetric_2x2",
    "in_window",
    "since_cutoff",
]

T = TypeVar("T")

#: Every rendering of "true" a binary entity can arrive as. ``open``,
#: ``detected`` and ``wet`` are here because that is how ESPHome renders a
#: contact, a motion sensor and a leak sensor respectively, and a module reading
#: one of those words as false would be a module that silently ignored the door,
#: the movement or the water. This is the union of the six private copies this
#: file replaced -- deliberately the union, because every word one module knew
#: about and another did not was a latent false negative in the second.
TRUE_WORDS = frozenset(
    {"on", "true", "yes", "1", "open", "detected", "wet"}
)


# ------------------------------------------------------------- state reading


def truthy(value: Any) -> bool:
    """Interpret a binary entity state, without inventing an answer for an unknown one.

    Args:
        value: whatever :meth:`VeyvizAgent.state_of` returned.

    Returns:
        The state, with anything unreadable falling through to ``False``. A leak
        sensor that is not reporting is not reporting a leak, and a contact the
        hub cannot read is not a contact that opened.

    Note:
        ``False`` here means "not true", which covers both "false" and "not
        known". Where the difference matters -- a manual hold the hub cannot
        currently read must be treated as a hold, not as permission -- ask
        :func:`is_unknown` first.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in TRUE_WORDS
    if isinstance(value, (int, float)):
        as_float = float(value)
        return not math.isnan(as_float) and bool(as_float)
    return False


def number(value: Any) -> Optional[float]:
    """A finite float from a device state, or ``None`` when there is not one.

    Never performs arithmetic on the value before deciding what it is: the API's
    ``UNAVAILABLE`` sentinel raises on comparison precisely so that a caller
    which averages it into a total gets an exception rather than a wrong number.

    Args:
        value: whatever :meth:`VeyvizAgent.state_of` returned.

    Returns:
        The reading, or ``None`` for an absent one. ``bool`` is refused because a
        switch state is not a measurement; ``str`` is refused because a sensor
        that publishes text is a text sensor, and coercing ``"3.5"`` to 3.5 would
        make a formatting change look like a reading.
    """
    if value is None or isinstance(value, (bool, str)):
        return None
    try:
        as_float = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(as_float):
        return None
    return as_float


def is_unknown(value: Any) -> bool:
    """Is this reading *absent*, as opposed to false?

    The distinction decides whether a manual hold blocks an automation: a hold
    the hub cannot read is a hold, not permission. ``UNAVAILABLE`` is a sentinel
    object rather than a value, so it lands on the final ``True`` alongside
    ``None`` and NaN.
    """
    if value is None:
        return True
    if isinstance(value, (bool, str)):
        return False
    if isinstance(value, (int, float)):
        return math.isnan(float(value))
    return True


def readable(value: Any) -> bool:
    """Can this entity be read at all right now? The heartbeat's whole basis.

    The inverse of :func:`is_unknown`, named for the question the assurance
    module actually asks: monitoring that has stopped must be reported, and
    "every sensor I watch has gone unreadable" is how that is noticed.
    """
    return not is_unknown(value)


def text(value: Any) -> str:
    """A text-sensor reading, or the empty string for anything unreadable."""
    if isinstance(value, str):
        return value.strip()
    return ""


# ------------------------------------------------------------------ averages


def mean(values: Sequence[float]) -> Optional[float]:
    """The arithmetic mean, or ``None`` for an empty series."""
    if not values:
        return None
    return sum(values) / len(values)


def median(values: Sequence[float]) -> Optional[float]:
    """The middle value, or ``None`` for an empty series.

    Preferred over the mean wherever a single wild sample would otherwise move a
    learned time: one night somebody was up at 4am should not drag a household's
    learned waking hour by twenty minutes.
    """
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


# ---------------------------------------------------------------- the fits


@dataclass(frozen=True)
class LinearFit:
    """``y = intercept + slope * x``, with what it cost to say so.

    Attributes:
        slope: change in y per unit x.
        intercept: y where x is zero.
        r_squared: fraction of the variance the line explains, 0..1. Clamped at
            zero rather than allowed negative, because "explains less than the
            mean does" and "explains nothing" are the same answer to a caller.
        sse: residual sum of squares about the line.
        sst: total sum of squares about the mean. ``sse == sst`` means the line
            bought nothing.
        n: how many points were fitted.
    """

    slope: float
    intercept: float
    r_squared: float
    sse: float
    sst: float
    n: int

    def predict(self, x: float) -> float:
        return self.intercept + self.slope * x


def least_squares(
    xs: Sequence[float], ys: Sequence[float]
) -> Optional[LinearFit]:
    """Fit a straight line, or refuse when the data cannot carry one.

    Args:
        xs: the independent variable.
        ys: the dependent variable, same length as ``xs``.

    Returns:
        A :class:`LinearFit`, or ``None`` when there are fewer than two points or
        every x is identical. ``None`` is the honest answer to "what is the slope
        of a single point": there isn't one, and returning zero would let a
        caller act on a trend nobody measured.
    """
    n = min(len(xs), len(ys))
    if n < 2:
        return None
    mean_x = sum(xs[:n]) / n
    mean_y = sum(ys[:n]) / n
    sxx = sum((x - mean_x) ** 2 for x in xs[:n])
    if sxx <= 0.0:
        return None
    sxy = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs[:n], ys[:n]))
    slope = sxy / sxx
    intercept = mean_y - slope * mean_x
    sse = sum((y - (intercept + slope * x)) ** 2 for x, y in zip(xs[:n], ys[:n]))
    sst = sum((y - mean_y) ** 2 for y in ys[:n])
    r_squared = 0.0 if sst <= 0.0 else max(0.0, 1.0 - sse / sst)
    return LinearFit(
        slope=slope,
        intercept=intercept,
        r_squared=r_squared,
        sse=sse,
        sst=sst,
        n=n,
    )


def solve_symmetric_2x2(
    a11: float, a12: float, a22: float, b1: float, b2: float
) -> Optional[Tuple[float, float]]:
    """Solve a symmetric 2x2 system, or ``None`` when it is degenerate.

    Degenerate means the two effects are not separable from this data -- for
    instance every thermal sample was taken with the compressor running, so
    nothing distinguishes "the AC cools well" from "the room does not warm".
    Returning ``None`` is the honest answer; inverting a near-singular matrix
    would hand back enormous coefficients that fit the noise perfectly.

    The tolerance is relative to the size of the entries rather than absolute,
    because these systems are built from sums over hundreds of samples and an
    absolute epsilon would mean something different at every window length.
    """
    determinant = a11 * a22 - a12 * a12
    scale = max(abs(a11 * a22), abs(a12 * a12), 1e-12)
    if abs(determinant) <= 1e-9 * scale:
        return None
    return (
        (b1 * a22 - b2 * a12) / determinant,
        (a11 * b2 - a12 * b1) / determinant,
    )


# ------------------------------------------------------------ rolling windows


def _default_at(item: Any) -> datetime:
    """Timestamp of a sample. Every record type in the hub carries ``at``."""
    return item.at  # type: ignore[no-any-return]


def in_window(
    items: Iterable[T],
    *,
    since: Optional[datetime] = None,
    until: Optional[datetime] = None,
    key: Optional[Callable[[T], datetime]] = None,
) -> List[T]:
    """The samples inside a closed time window, in the order they arrived.

    Both bounds are inclusive. A sample landing exactly on the cutoff is inside
    the window: the alternative is that a fourteen-day window quietly means
    "fourteen days less one microsecond", which is the sort of difference that
    only ever shows up as a test that fails on a leap second.

    Args:
        items: samples, oldest first.
        since: earliest timestamp to keep, or ``None`` for no lower bound.
        until: latest timestamp to keep, or ``None`` for no upper bound.
        key: how to read a sample's timestamp. Defaults to its ``at``.

    Returns:
        A new list. The caller's collection is never mutated -- several of these
        windows are read while a clock callback is appending to the source.
    """
    read = key or _default_at
    kept: List[T] = []
    for item in items:
        at = read(item)
        if since is not None and at < since:
            continue
        if until is not None and at > until:
            continue
        kept.append(item)
    return kept


def since_cutoff(now: datetime, seconds: float) -> datetime:
    """The instant ``seconds`` before ``now``.

    A one-line helper with a purpose: it keeps every module's window arithmetic
    reading the same way, and it takes seconds because that is what the
    configuration is written in even where the window is measured in weeks.
    """
    return now - timedelta(seconds=float(seconds))
