"""The shared reading and series helpers -- the edges the private copies disagreed on.

This module exists because eleven modules had written the same three functions
privately and they did not agree. The tests here pin the union semantics that
replaced them, and each one names the copy whose behaviour it overrules, because
"why does this reject an infinity" is a question somebody will ask in a year.

Nothing here needs a clock, an agent or a device: these are pure functions, which
is the point of having lifted them out of eleven stateful modules.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional

import pytest

from veyviz_agent.series import (
    LinearFit,
    TRUE_WORDS,
    in_window,
    is_unknown,
    least_squares,
    mean,
    median,
    number,
    readable,
    since_cutoff,
    solve_symmetric_2x2,
    text,
    truthy,
)

IST = timezone(timedelta(hours=5, minutes=30), name="IST")


class _Unavailable:
    """Stands in for ``sim.esphome_api.UNAVAILABLE`` without importing it.

    The real sentinel raises on ``__float__``, on comparison and on arithmetic,
    deliberately, so that a module which averages it into a total gets an
    exception rather than a wrong number. The hub may not import the simulator,
    so the tests model the contract instead of the object -- and if the two ever
    drift apart, ``test_integration`` runs the hub against the real one.
    """

    def __float__(self) -> float:
        raise TypeError("UNAVAILABLE is not a number")

    def __bool__(self) -> bool:
        raise TypeError("UNAVAILABLE is not a truth value")

    def __lt__(self, other: Any) -> bool:
        raise TypeError("UNAVAILABLE does not compare")


UNAVAILABLE = _Unavailable()


# ------------------------------------------------------------- state reading


@pytest.mark.parametrize("word", sorted(TRUE_WORDS))
def test_every_true_word_reads_as_true(word: str) -> None:
    """A contact renders as ``open``, a leak sensor as ``wet``, a PIR as ``detected``.

    Six modules each carried a private subset of this set: ``rules`` did not know
    ``open``, ``presence`` knew neither ``open`` nor ``detected``, and only
    ``guardian`` knew ``wet``. Every word one module was missing was a latent
    false negative in that module -- a door it would not have noticed, or water
    it would not have shut the main for.
    """
    assert truthy(word) is True
    assert truthy(word.upper()) is True
    assert truthy(f"  {word} ") is True


def test_an_unreadable_state_is_not_true() -> None:
    """A sensor that is not reporting is not reporting a leak."""
    assert truthy(UNAVAILABLE) is False
    assert truthy(None) is False
    assert truthy(float("nan")) is False
    assert truthy("off") is False
    assert truthy("") is False
    assert truthy(0) is False
    assert truthy(1) is True


def test_truthy_never_touches_the_sentinel() -> None:
    """``UNAVAILABLE`` raises on ``__bool__``; reaching it would be the bug.

    Written as a test rather than trusted, because the tempting implementation
    is ``return bool(value)`` with a couple of special cases in front of it, and
    that implementation raises here instead of answering.
    """
    assert truthy(UNAVAILABLE) is False  # would raise if bool() were called


def test_number_refuses_everything_that_is_not_a_measurement() -> None:
    """The union of eleven private ``_number``/``_finite`` functions.

    Each rejection below was in some copies and missing from others:

    * ``bool`` -- a relay's ``True`` is not one watt. (Every copy had this.)
    * ``str`` -- ``fleet``'s copy would have turned ``"3.5"`` into a reading, so
      a firmware that started publishing a formatted number would have looked
      like a working sensor rather than a broken one.
    * infinity -- ``presence``'s copy accepted it, and an infinity poisons every
      mean computed from the window it lands in.
    """
    assert number(UNAVAILABLE) is None
    assert number(None) is None
    assert number(True) is None
    assert number(False) is None
    assert number("3.5") is None
    assert number("") is None
    assert number(float("nan")) is None
    assert number(float("inf")) is None
    assert number(float("-inf")) is None
    assert number([1.0]) is None


def test_number_accepts_a_real_reading() -> None:
    assert number(0) == 0.0
    assert number(-12) == -12.0
    assert number(230.5) == pytest.approx(230.5)


def test_zero_is_a_reading_and_not_an_absence() -> None:
    """Nought watts is a measurement. Confusing it with "no reading" is how a
    dead meter reads as an idle circuit."""
    assert number(0.0) == 0.0
    assert number(0.0) is not None
    assert is_unknown(0.0) is False
    assert readable(0.0) is True


def test_is_unknown_separates_absent_from_false() -> None:
    """The distinction that decides whether a manual hold blocks an automation.

    A hold the hub cannot read is a hold, not permission -- so ``UNAVAILABLE``
    must land on ``True`` here while a plain ``False`` lands on ``False``.
    """
    assert is_unknown(UNAVAILABLE) is True
    assert is_unknown(None) is True
    assert is_unknown(float("nan")) is True
    assert is_unknown(False) is False
    assert is_unknown("off") is False
    assert is_unknown(0) is False


def test_readable_is_the_inverse_of_unknown() -> None:
    """The heartbeat's whole basis, stated as an identity so it cannot drift."""
    for value in (UNAVAILABLE, None, float("nan"), False, True, 0, 1.5, "off", ""):
        assert readable(value) is (not is_unknown(value))


def test_text_reads_a_text_sensor_and_nothing_else() -> None:
    assert text("  coolix:0xB2BFC0  ") == "coolix:0xB2BFC0"
    assert text(UNAVAILABLE) == ""
    assert text(None) == ""
    assert text(3.5) == ""


# ------------------------------------------------------------------ averages


def test_mean_and_median_refuse_an_empty_series() -> None:
    """``None``, not zero. The mean of nothing is not nought watts."""
    assert mean([]) is None
    assert median([]) is None


def test_median_ignores_the_one_wild_night() -> None:
    """Why the routine learner uses a median and not a mean.

    Six mornings up around 06:30 and one night awake at 04:00. The mean drags
    the household's learned waking hour twenty minutes earlier and would alert
    them for rising normally; the median does not move at all.
    """
    usual = [6.5, 6.4, 6.6, 6.5, 6.6, 6.4]
    with_one_bad_night = usual + [4.0]
    assert median(with_one_bad_night) == pytest.approx(6.5)
    assert mean(with_one_bad_night) < 6.4


def test_median_of_an_even_series_averages_the_middle_pair() -> None:
    assert median([1.0, 2.0, 3.0, 4.0]) == pytest.approx(2.5)
    assert median([4.0, 1.0, 3.0, 2.0]) == pytest.approx(2.5)


def test_median_of_a_single_sample_is_that_sample() -> None:
    assert median([7.25]) == pytest.approx(7.25)


# ---------------------------------------------------------------- the fits


def test_least_squares_recovers_a_line_it_was_given() -> None:
    xs = [0.0, 1.0, 2.0, 3.0, 4.0]
    ys = [3.0 + 2.0 * x for x in xs]
    fit = least_squares(xs, ys)
    assert fit is not None
    assert fit.slope == pytest.approx(2.0)
    assert fit.intercept == pytest.approx(3.0)
    assert fit.r_squared == pytest.approx(1.0)
    assert fit.sse == pytest.approx(0.0, abs=1e-9)
    assert fit.n == 5
    assert fit.predict(10.0) == pytest.approx(23.0)


def test_least_squares_refuses_a_single_point() -> None:
    """There is no slope through one point, and zero would be a lie.

    ``None`` rather than a flat line, because a caller acting on "slope zero"
    is acting on a trend that was never measured -- and in ``vitals`` that
    caller decides whether an appliance is wearing out.
    """
    assert least_squares([1.0], [2.0]) is None
    assert least_squares([], []) is None


def test_least_squares_refuses_when_every_x_is_the_same() -> None:
    """Eight readings all taken on the same day say nothing about drift."""
    assert least_squares([5.0] * 8, [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0]) is None


def test_least_squares_r_squared_is_never_negative() -> None:
    """"Explains nothing" and "explains less than nothing" are one answer.

    A caller comparing against a minimum-R2 threshold does not benefit from the
    difference, and a negative number in a diagnostic reads as a bug.
    """
    fit = least_squares([0.0, 1.0, 2.0, 3.0], [1.0, 0.0, 1.0, 0.0])
    assert fit is not None
    assert fit.r_squared >= 0.0


def test_least_squares_on_a_flat_series_explains_nothing() -> None:
    """Zero variance to explain: no slope, and an r-squared of zero not of one."""
    fit = least_squares([0.0, 1.0, 2.0, 3.0], [4.0, 4.0, 4.0, 4.0])
    assert fit is not None
    assert fit.slope == pytest.approx(0.0)
    assert fit.sst == pytest.approx(0.0)
    assert fit.r_squared == 0.0


def test_least_squares_ignores_a_ragged_tail() -> None:
    """Mismatched lengths fit the pairs that exist rather than raising.

    Callers build xs and ys from the same iteration, so a mismatch means a
    partially-written sample -- worth fitting what is there, not worth crashing
    a clock callback over.
    """
    fit = least_squares([0.0, 1.0, 2.0, 3.0], [0.0, 2.0, 4.0])
    assert fit is not None
    assert fit.n == 3
    assert fit.slope == pytest.approx(2.0)


def test_linear_fit_is_frozen() -> None:
    """A fit is a finding, not a scratchpad."""
    fit = LinearFit(slope=1.0, intercept=0.0, r_squared=1.0, sse=0.0, sst=1.0, n=4)
    with pytest.raises(Exception):
        fit.slope = 2.0  # type: ignore[misc]


def test_solve_symmetric_2x2_solves_a_well_conditioned_system() -> None:
    # 2a + 1b = 5 ; 1a + 3b = 10  ->  a = 1, b = 3
    solved = solve_symmetric_2x2(2.0, 1.0, 3.0, 5.0, 10.0)
    assert solved is not None
    assert solved[0] == pytest.approx(1.0)
    assert solved[1] == pytest.approx(3.0)


def test_solve_symmetric_2x2_refuses_a_singular_system() -> None:
    """The climate model's honest refusal.

    Every thermal sample taken with the compressor running makes "the AC cools
    well" and "the room does not warm" the same hypothesis. Inverting that
    near-singular matrix returns enormous coefficients which fit the noise
    perfectly and predict pre-cool times that get worse as it gets hotter.
    """
    assert solve_symmetric_2x2(1.0, 1.0, 1.0, 2.0, 2.0) is None
    assert solve_symmetric_2x2(0.0, 0.0, 0.0, 0.0, 0.0) is None


def test_solve_symmetric_2x2_tolerance_is_relative_not_absolute() -> None:
    """These systems are sums over hundreds of samples, so scale varies wildly.

    The same geometry scaled up by a million must give the same answer, not
    sneak past an absolute epsilon.
    """
    small = solve_symmetric_2x2(2.0, 1.0, 3.0, 5.0, 10.0)
    scale = 1e6
    large = solve_symmetric_2x2(
        2.0 * scale, 1.0 * scale, 3.0 * scale, 5.0 * scale, 10.0 * scale
    )
    assert small is not None and large is not None
    assert large[0] == pytest.approx(small[0])
    assert large[1] == pytest.approx(small[1])


# ------------------------------------------------------------ rolling windows


class _Sample:
    """The shape every hub record has: a timestamp called ``at``."""

    def __init__(self, at: datetime, tag: str) -> None:
        self.at = at
        self.tag = tag

    def __repr__(self) -> str:  # pragma: no cover - failure output
        return f"<{self.tag}>"


def _run(count: int, *, start: Optional[datetime] = None) -> List[_Sample]:
    origin = start or datetime(2025, 6, 1, tzinfo=IST)
    return [_Sample(origin + timedelta(days=i), f"d{i}") for i in range(count)]


def test_in_window_keeps_the_window_and_nothing_else() -> None:
    samples = _run(10)
    kept = in_window(samples, since=samples[3].at, until=samples[6].at)
    assert [s.tag for s in kept] == ["d3", "d4", "d5", "d6"]


def test_in_window_bounds_are_inclusive() -> None:
    """A fourteen-day window means fourteen days, not fourteen days less a tick.

    The three private copies disagreed here -- ``suggest`` dropped a sample
    landing exactly on the cutoff and ``climate`` kept it -- which is the sort
    of difference that only ever surfaces as a test failing on one machine.
    """
    samples = _run(5)
    kept = in_window(samples, since=samples[0].at, until=samples[4].at)
    assert len(kept) == 5


def test_in_window_with_no_bounds_returns_everything() -> None:
    samples = _run(4)
    assert in_window(samples) == samples


def test_in_window_does_not_mutate_the_source() -> None:
    """Several of these windows are read while a clock callback appends."""
    samples = _run(6)
    kept = in_window(samples, since=samples[4].at)
    assert len(samples) == 6
    assert kept is not samples


def test_in_window_reads_a_custom_timestamp() -> None:
    """``vitals`` dates a cycle by when it ended, not when it started."""

    class _Cycle:
        def __init__(self, ended_at: datetime) -> None:
            self.ended_at = ended_at

    origin = datetime(2025, 6, 1, tzinfo=IST)
    cycles = [_Cycle(origin + timedelta(hours=h)) for h in range(6)]
    kept = in_window(
        cycles,
        since=origin + timedelta(hours=2),
        key=lambda cycle: cycle.ended_at,
    )
    assert len(kept) == 4


def test_in_window_of_an_empty_series_is_empty() -> None:
    assert in_window([], since=datetime(2025, 1, 1, tzinfo=IST)) == []


def test_since_cutoff_reads_in_seconds_however_long_the_window() -> None:
    """Configuration is written in seconds even where the window is weeks."""
    now = datetime(2025, 6, 15, 12, 0, tzinfo=IST)
    assert since_cutoff(now, 0.0) == now
    assert since_cutoff(now, 14 * 86400.0) == datetime(2025, 6, 1, 12, 0, tzinfo=IST)


# ------------------------------------------------------- the modules agree now


def test_no_module_carries_its_own_copy_any_more() -> None:
    """The regression this file was written to prevent.

    The whole point of ``series.py`` is that there is exactly one answer to "is
    this state true" and "is this reading a number" in the hub. A module that
    grows a private ``_truthy`` again gets the union set slightly wrong, and the
    symptom is a door the house did not notice -- which is not a symptom anybody
    sees until it matters.
    """
    import ast
    import pathlib

    package = pathlib.Path(__file__).resolve().parent.parent / "veyviz_agent"
    banned = {"_truthy", "_median", "_is_unknown", "_readable"}
    offenders = []
    for path in sorted(package.glob("*.py")):
        if path.name == "series.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name in banned:
                offenders.append(f"{path.name}:{node.lineno}: def {node.name}")
    assert offenders == [], (
        "a module defined its own copy of a shared reading helper: "
        + "; ".join(offenders)
        + ". Import it from veyviz_agent.series instead -- the copies drifted "
        "apart last time, and each divergence was a state word one module read "
        "as false while the rest read it as true."
    )


def test_nan_is_never_silently_arithmetic() -> None:
    """A NaN reading must not reach a mean. ESPHome sends one for a missing state."""
    readings = [number(v) for v in (1.0, float("nan"), 3.0, UNAVAILABLE)]
    usable = [r for r in readings if r is not None]
    assert usable == [1.0, 3.0]
    total = mean(usable)
    assert total is not None and not math.isnan(total)

