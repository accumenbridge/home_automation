"""Tests for :mod:`veyviz_agent.tariff`.

Five of these are named in the Phase 3 contract and each one is a way the
product could be confidently wrong about somebody's money:

* :func:`test_slab_arithmetic_249_vs_251` -- the worked example from
  ``docs/kseb-tariff.md`` §7, both sides of the cliff.
* :func:`test_non_telescopic_rerates_all_units` -- the incremental model
  understates the cliff by 17.7x and is the specific bug this file exists to
  catch.
* :func:`test_projection_refuses_when_too_early` -- a gauge that fires on day
  two fires every cycle, and a warning the customer has learned to dismiss is
  the same silence with a notification budget spent on it.
* :func:`test_warns_on_500_boundary_too` -- 250 is not the only cliff and the
  500-unit edge is the steepest single unit in the whole domestic tariff.
* :func:`test_fixed_charges_absent_not_guessed` -- Grade C means None, not a
  plausible-looking number on a bill projection.

Every rupee fixture below is **provisional**: the rates are Grade B and will
move if ``docs/kseb-tariff.md`` §11 item 1 or 2 resolves differently. They are
gathered at the top of this file so a rate correction is a one-place change.

No test reads wall time. :class:`FakeClock` is a discrete-event scheduler over
an explicit epoch, which is what makes a thirty-day billing cycle cost a few
hundred callbacks instead of a month. ``sim`` is imported for its
``UNAVAILABLE`` sentinel only, so the hub's handling of an unavailable meter is
proved against the real object rather than against a stand-in that happens to
be falsy.
"""

from __future__ import annotations

import heapq
import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

from sim.esphome_api import UNAVAILABLE

from veyviz_agent.agent import VeyvizAgent
from veyviz_agent.clock import IST
from veyviz_agent.tariff import (
    CURRENT_ORDER,
    D,
    KSERC_2024_12_05__STEP1,
    LEGACY_TOD,
    Bill,
    CycleType,
    NonTelescopicBand,
    Phase,
    Projection,
    SLAB_WARNING,
    TariffConfigurationError,
    TariffModule,
    TariffOrder,
    TelescopicSlab,
    ToDSchedule,
    ToDWindow,
    band_for,
    band_rate,
    bill,
    boundaries,
    crossing_cost,
    crossing_cost_with_duty,
    cycle_days_for,
    duty,
    effective_rate,
    energy_charge,
    fixed_charge,
    fuel_surcharge,
    is_telescopic,
    next_boundary,
    project,
    rupees,
    telescopic_limit,
    tod_applies,
    tod_energy_charge,
)
from veyviz_agent.types import AlertTier, Confidence

MONTHLY = CycleType.MONTHLY
BI = CycleType.BI_MONTHLY

#: The first of a hot Kerala April, which is when ``slab_crossing_warning``
#: starts. A test that starts "now" behaves differently in June and December.
START = datetime(2025, 4, 1, 0, 0, 0, tzinfo=IST)

# ------------------------------------------------------------------- fixtures
# All PROVISIONAL. See docs/kseb-tariff.md §12.

ENERGY_249_MONTHLY = D("1424.00")
ENERGY_250_MONTHLY = D("1432.50")
ENERGY_251_MONTHLY = D("1694.25")
ENERGY_50_MONTHLY = D("167.50")
TOTAL_249_WITH_DUTY = D("1566.40")
TOTAL_251_WITH_DUTY = D("1863.68")
DELTA_249_251_WITH_DUTY = D("297.28")

ENERGY_498_BIMONTHLY = D("2848.00")
ENERGY_502_BIMONTHLY = D("3388.50")
DELTA_498_502_WITH_DUTY = D("594.55")

#: Energy charge only, one unit past each edge. docs §3.
CLIFFS_MONTHLY: Dict[int, Decimal] = {
    250: D("261.75"),
    300: D("262.60"),
    350: D("130.45"),
    400: D("128.25"),
    500: D("484.20"),
}

#: What the incremental (wrong) model would produce at the 250 boundary: bill
#: only the excess unit at the band rate and leave the first 250 alone.
INCREMENTAL_MODEL_251 = D("6.75")


# ---------------------------------------------------------------------- clock


class _Timer:
    """A cancellable scheduled callback, the shape ``Clock`` hands back."""

    __slots__ = ("callback", "period", "cancelled", "name")

    def __init__(
        self, callback: Callable[[], None], period: Optional[float], name: str
    ) -> None:
        self.callback = callback
        self.period = period
        self.cancelled = False
        self.name = name


class FakeClock:
    """Discrete-event virtual time satisfying :class:`veyviz_agent.clock.Clock`.

    Deliberately not the simulator's clock: the hub's contract with time is four
    methods wide, and a double implementing exactly those four proves the hub
    needs nothing more.
    """

    def __init__(self, start: datetime) -> None:
        self._now = start
        self._heap: List[Tuple[datetime, int, _Timer]] = []
        self._seq = 0

    @property
    def now(self) -> datetime:
        return self._now

    def every(
        self, period: float, callback: Callable[[], None], *, name: str = ""
    ) -> _Timer:
        return self._schedule(period, callback, period, name)

    def after(
        self, delay: float, callback: Callable[[], None], *, name: str = ""
    ) -> _Timer:
        return self._schedule(delay, callback, None, name)

    def cancel(self, handle: Any) -> None:
        if handle is not None:
            handle.cancelled = True

    def _schedule(
        self,
        delay: float,
        callback: Callable[[], None],
        period: Optional[float],
        name: str,
    ) -> _Timer:
        timer = _Timer(callback, period, name)
        self._seq += 1
        heapq.heappush(
            self._heap, (self._now + timedelta(seconds=delay), self._seq, timer)
        )
        return timer

    def advance(self, seconds: float) -> None:
        """Run virtual time forward, firing everything due in order."""
        target = self._now + timedelta(seconds=seconds)
        while self._heap and self._heap[0][0] <= target:
            when, _seq, timer = heapq.heappop(self._heap)
            self._now = when
            if timer.cancelled:
                continue
            timer.callback()
            if timer.period is not None and not timer.cancelled:
                self._seq += 1
                heapq.heappush(
                    self._heap,
                    (when + timedelta(seconds=timer.period), self._seq, timer),
                )
        self._now = target


# --------------------------------------------------------------------- device


@dataclass(frozen=True)
class _Update:
    """The shape ``VeyvizAgent._on_state`` unpacks."""

    object_id: str
    state: Any


class FakeMeter:
    """A DB module with one cumulative energy sensor, and nothing else.

    Mirrors ``sim.esphome_api.APIClient`` where it matters: the cache is updated
    before listeners fire, and :meth:`drop` blanks every cached value without
    pushing anything -- which is what a radio drop looks like from the hub's
    side of the wire.
    """

    def __init__(self, name: str = "db") -> None:
        self.name = name
        self.connected = True
        self.states: Dict[str, Any] = {"meter_a_energy": UNAVAILABLE}
        self.commands: List[Tuple[str, Dict[str, Any]]] = []
        self._listeners: List[Callable[[_Update], None]] = []

    def list_entities(self) -> List[Dict[str, Any]]:
        return [{"object_id": oid, "kind": "sensor"} for oid in self.states]

    def on_state(self, callback: Callable[[_Update], None]) -> None:
        self._listeners.append(callback)

    def state_of(self, object_id: str) -> Any:
        return self.states.get(object_id, UNAVAILABLE)

    def send_command(self, object_id: str, **command: Any) -> None:
        self.commands.append((object_id, dict(command)))

    def publish(self, object_id: str, value: Any) -> None:
        self.states[object_id] = value
        for callback in list(self._listeners):
            callback(_Update(object_id, value))

    def drop(self) -> None:
        self.connected = False
        for object_id in self.states:
            self.states[object_id] = UNAVAILABLE


class Harness:
    """An agent with one meter and the tariff module attached to it."""

    def __init__(self, start: datetime = START, **settings: Any) -> None:
        self.clock = FakeClock(start)
        self.meter = FakeMeter()
        self.agent = VeyvizAgent(site="test", clock=self.clock)
        self.module = TariffModule(**settings)
        self.agent.register("tariff", self.module)
        self.agent.attach(clients={"db": self.meter})
        #: Lifetime total on the meter, in kWh. Real meters never reset, so the
        #: hub's first sight of one only anchors it -- the number on the display
        #: is years of consumption, not this cycle's.
        self.reading = 1000.0
        self.meter.publish("meter_a_energy", self.reading)

    def consume(self, kwh: float) -> None:
        """Push a new cumulative total ``kwh`` higher than the last."""
        self.reading += kwh
        self.meter.publish("meter_a_energy", round(self.reading, 3))

    def run_days(self, days: int, kwh_per_day: float, *, steps: int = 4) -> None:
        """Consume at a steady rate, publishing several times a day."""
        for _ in range(days):
            for _ in range(steps):
                self.clock.advance(86400.0 / steps)
                self.consume(kwh_per_day / steps)

    def warnings(self) -> List[Dict[str, Any]]:
        return self.agent.alerts_of(SLAB_WARNING)


# ----------------------------------------------------- the contract's five


def test_slab_arithmetic_249_vs_251() -> None:
    """docs §7, both sides of the cliff, to the paisa.

    Anchored on the totals as well as the difference: a mistake in either side
    could cancel out into a delta that still looks plausible.
    """
    assert energy_charge(50) == ENERGY_50_MONTHLY
    assert energy_charge(249) == ENERGY_249_MONTHLY
    assert energy_charge(250) == ENERGY_250_MONTHLY
    assert energy_charge(251) == ENERGY_251_MONTHLY

    below, above = bill(249), bill(251)
    assert rupees(below.energy_charge + below.duty) == TOTAL_249_WITH_DUTY
    assert rupees(above.energy_charge + above.duty) == TOTAL_251_WITH_DUTY
    assert rupees(
        (above.energy_charge + above.duty) - (below.energy_charge + below.duty)
    ) == DELTA_249_251_WITH_DUTY

    # The effective rate the household has been paying, against the one rate
    # the whole month is about to be re-billed at.
    assert rupees(effective_rate(249)) == D("5.72")
    assert rupees(effective_rate(251)) == D("6.75")
    assert below.telescopic is True and above.telescopic is False


def test_non_telescopic_rerates_all_units() -> None:
    """Above 250 the slab table is discarded: one rate over EVERY unit.

    The incremental model -- ``telescopic(250) + 1 x 6.75`` -- is the natural
    intuition, produces ₹6.75 where the answer is ₹261.75, and understates the
    cliff by a factor of 39 while looking entirely reasonable on screen.
    """
    assert energy_charge(251) == 251 * D("6.75")
    assert band_rate(251) == D("6.75")
    assert band_for(250) is None  # still telescopic, so there is no band

    step = energy_charge(251) - energy_charge(250)
    assert step == D("261.75")
    assert step != INCREMENTAL_MODEL_251
    # Stated as a ratio too, because "not 6.75" would also pass on a figure of
    # 6.76. The bug this guards is off by 39x, not by a rounding.
    assert step / INCREMENTAL_MODEL_251 > 30

    # And the whole month really is re-priced, first fifty units included.
    assert effective_rate(283) == D("6.75")
    assert energy_charge(283) == 283 * D("6.75")


def test_projection_refuses_when_too_early() -> None:
    """Day two of a thirty-day cycle says nothing, however alarming the rate.

    The house in ``slab_crossing_warning`` is genuinely on a 283-unit
    trajectory from the first morning. The hub is not silent because the danger
    is absent; it is silent because it cannot yet tell this month from one that
    tapers off when the pre-monsoon breaks.
    """
    early = project(units_so_far=14.0, elapsed_days=1.5, cycle_days=30.0)
    assert early.confidence is Confidence.UNKNOWN
    assert early.usable is False
    assert early.clears(250) is False
    assert "days elapsed" in early.reason
    # The point estimate is alarming, and that is exactly why it is not enough.
    assert early.projected_units > 250

    # A day-7 read of a 60-day cycle is the case docs §5 item 3 warns about.
    bimonthly = project(
        units_so_far=70.0, elapsed_days=7.0, cycle_days=60.0, cycle=BI
    )
    assert bimonthly.usable is False

    # The same household, later in the same cycle, is allowed to speak.
    late = project(
        units_so_far=89.0,
        elapsed_days=9.5,
        cycle_days=30.0,
        daily=[9.4] * 9,
    )
    assert late.confidence is Confidence.ESTIMATED
    assert late.usable is True
    assert late.clears(250) is True


def test_warns_on_500_boundary_too() -> None:
    """250 is not the only cliff, and 500 is the steepest.

    A household already past 400 units has no 250-unit boundary left to cross;
    a gauge with 250 hardcoded into it would go quiet exactly where the tariff
    gets most expensive.
    """
    assert next_boundary(430) == 500
    assert crossing_cost(430) == CLIFFS_MONTHLY[500]
    assert crossing_cost(430) > crossing_cost(249)  # 484.20 against 261.75

    # A larger house at 22 units a day, heading for 660. It passes every cliff
    # in the tariff and is told about each one as it becomes the next thing it
    # can still avoid -- not told about 250 five times.
    harness = Harness(cycle_days=30.0)
    harness.run_days(29, 22.0)

    warnings = harness.warnings()
    assert [w["boundary_units"] for w in warnings] == [250, 300, 350, 400, 500]
    warning = warnings[-1]
    assert warning["crossing_cost_inr"] == pytest.approx(484.20)
    assert warning["energy_charge_at_boundary_inr"] == pytest.approx(4125.00)
    assert warning["energy_charge_one_unit_over_inr"] == pytest.approx(4609.20)
    assert warning["band_rate_inr_per_unit"] == pytest.approx(9.20)


def test_fixed_charges_absent_not_guessed() -> None:
    """Grade C is None, all the way to the display payload.

    docs §4 lists five mutually contradictory claims for the same quantity.
    None of them may be quietly chosen, and nothing may sum an absent component
    into a total that then reads as complete.
    """
    for order in (CURRENT_ORDER, KSERC_2024_12_05__STEP1):
        assert order.fixed_charges is None
        assert order.fuel_surcharge_per_unit is None
        assert order.verified_against_gazette is False
        assert order.unverified_items == ("fixed charge", "fuel surcharge")

    assert fixed_charge(283) is None
    assert fuel_surcharge(283) is None

    projected = bill(283)
    assert isinstance(projected, Bill)
    assert projected.fixed_charge is None
    assert projected.fuel_surcharge is None
    assert projected.complete is False
    assert projected.confidence is Confidence.ESTIMATED
    assert projected.omissions == ("fixed charge", "fuel surcharge")
    assert "not included" in projected.disclosure()

    # The total is the sum of what is known and nothing else.
    assert projected.total == projected.energy_charge + projected.duty + D("6")

    payload = projected.as_dict()
    assert payload["fixed_charge_inr"] is None
    assert payload["fuel_surcharge_inr"] is None
    assert payload["complete"] is False
    assert payload["omissions"] == ["fixed charge", "fuel surcharge"]

    # A site that read its own bill may supply the figures; only then do they
    # appear, and then the bill is complete.
    configured = TariffModule.from_config(
        {"tariff": {"fixed_charges": {"single": [[100, 65], [250, 110]]},
                    "fuel_surcharge_per_unit": "0.10"}}
    )
    known = configured.bill_for(283)
    assert known.fixed_charge == D("110")
    assert known.fuel_surcharge == D("28.30")
    assert known.complete is True
    assert known.disclosure() == ""


# ------------------------------------------------------------ slab arithmetic


def test_telescopic_table_anchors() -> None:
    """Every slab top, so a transcription slip in one rate cannot hide."""
    assert energy_charge(0) == D(0)
    assert energy_charge(50) == D("167.50")
    assert energy_charge(100) == D("380.00")
    assert energy_charge(150) == D("647.50")
    assert energy_charge(200) == D("1007.50")
    assert energy_charge(250) == D("1432.50")
    assert is_telescopic(250) and not is_telescopic(251)
    assert telescopic_limit() == 250
    assert telescopic_limit(cycle=BI) == 500


def test_every_band_edge_is_a_cliff() -> None:
    """All five boundary deltas from docs §3, energy charge only."""
    assert boundaries() == (250, 300, 350, 400, 500)
    for edge, expected in CLIFFS_MONTHLY.items():
        assert crossing_cost(edge - 1) == expected, edge
        assert next_boundary(edge - 1) == edge
    # 500 is the most expensive single unit in the domestic tariff.
    assert max(CLIFFS_MONTHLY, key=lambda e: CLIFFS_MONTHLY[e]) == 500
    # Nothing above the top band, so nothing to warn about.
    assert next_boundary(501) is None
    assert crossing_cost(501) is None


def test_crossing_cost_is_energy_only_and_duty_is_separate() -> None:
    """The gauge figure carries no unverified assumption inside it.

    The duty base is docs §11 item 5 -- energy only, or energy plus fixed plus
    surcharge, or 15% -- so the number on the screen is energy charge and the
    grossed-up variant is a separate call a caller must ask for by name.
    """
    assert crossing_cost(249) == D("261.75")
    assert crossing_cost_with_duty(249) == D("261.75") * D("1.10")
    assert rupees(crossing_cost_with_duty(249)) == D("287.93")
    assert duty(D("1424.00")) == D("142.400")


def test_bimonthly_doubles_the_boundaries() -> None:
    """A bi-monthly consumer's first cliff is 500 units, not 250."""
    assert boundaries(cycle=BI) == (500, 600, 700, 800, 1000)
    assert next_boundary(430, cycle=BI) == 500
    assert is_telescopic(500, cycle=BI)
    assert not is_telescopic(501, cycle=BI)
    assert energy_charge(498, cycle=BI) == ENERGY_498_BIMONTHLY
    assert energy_charge(502, cycle=BI) == ENERGY_502_BIMONTHLY
    below, above = bill(498, cycle=BI), bill(502, cycle=BI)
    assert rupees(
        (above.energy_charge + above.duty) - (below.energy_charge + below.duty)
    ) == DELTA_498_502_WITH_DUTY
    # Two months of meter rent on one bill, which is why a bi-monthly bill
    # looks alarming before any cliff is involved.
    assert below.meter_rent == D("12")


def test_bimonthly_is_twice_monthly_invariant() -> None:
    """docs §5: ``energy_bimonthly(U) == 2 * energy_monthly(U / 2)``.

    Doubling the slab widths and doubling the monthly charge are the same
    computation. Checked across the telescopic table and both sides of every
    band edge, because the two branches could agree in one region and diverge
    in the other.
    """
    for half in list(range(0, 620, 7)) + [125, 249, 250, 251, 300, 500, 501]:
        assert energy_charge(2 * half, cycle=BI) == 2 * energy_charge(half), half


def test_bimonthly_marginal_unit_is_half_a_monthly_one() -> None:
    """The doc's "2 x ₹261.75" is a two-unit step, and this says so.

    One bi-monthly unit is half a monthly unit of consumption, so the single
    marginal unit costs ₹516.75 and it takes two to reach the ₹523.50 that
    doubling the monthly figure implies. Both are computed, neither is quoted
    from prose.
    """
    assert crossing_cost(499, cycle=BI) == D("516.75")
    step_of_two = energy_charge(502, cycle=BI) - energy_charge(500, cycle=BI)
    assert step_of_two == 2 * CLIFFS_MONTHLY[250]


def test_energy_charge_rejects_impossible_units() -> None:
    """A meter cannot run backwards and KSEB does not bill half a unit."""
    with pytest.raises(ValueError):
        energy_charge(-1)
    with pytest.raises(ValueError):
        energy_charge(12.5)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        energy_charge(True)  # type: ignore[arg-type]
    assert effective_rate(0) == D(0)


def test_historical_order_prices_its_own_period() -> None:
    """The Dec 2024 step-1 rates, kept so an old bill can be recomputed."""
    assert KSERC_2024_12_05__STEP1.effective_to == date(2025, 3, 31)
    assert CURRENT_ORDER.effective_from == date(2025, 4, 1)
    assert energy_charge(50, KSERC_2024_12_05__STEP1) == D("162.50")
    assert energy_charge(250, KSERC_2024_12_05__STEP1) == D("1377.50")
    # Picking the wrong set costs ₹55 on a 250-unit bill -- 3.8%, not the
    # "₹30-40, ~2.5%" docs §2 estimates. Computed here rather than quoted,
    # because the doc's own arithmetic on this point is a little optimistic and
    # a projection is not the place to inherit somebody's rounding.
    gap = energy_charge(250) - energy_charge(250, KSERC_2024_12_05__STEP1)
    assert gap == D("55.00")
    assert gap / energy_charge(250) > D("0.03")


# ------------------------------------------------------- order validation


def _order(**overrides: Any) -> TariffOrder:
    """A well-formed order, so each test can break exactly one thing."""
    kwargs: Dict[str, Any] = dict(
        order_ref="test",
        source_url="",
        effective_from=date(2025, 4, 1),
        effective_to=None,
        telescopic_limit=250,
        telescopic_slabs=(TelescopicSlab(50, D("3")), TelescopicSlab(250, D("8"))),
        non_telescopic_bands=(
            NonTelescopicBand(300, D("6.75")),
            NonTelescopicBand(None, D("9.20")),
        ),
        duty_rate=D("0.10"),
        meter_rent={Phase.SINGLE: D("6"), Phase.THREE: D("15")},
    )
    kwargs.update(overrides)
    return TariffOrder(**kwargs)


@pytest.mark.parametrize(
    "overrides",
    [
        {"telescopic_slabs": ()},
        {"telescopic_slabs": (TelescopicSlab(250, D("8")), TelescopicSlab(50, D("3")))},
        {"telescopic_limit": 300},
        {"non_telescopic_bands": ()},
        {"non_telescopic_bands": (NonTelescopicBand(300, D("6.75")),)},
        {
            "non_telescopic_bands": (
                NonTelescopicBand(None, D("6.75")),
                NonTelescopicBand(None, D("9.20")),
            )
        },
        {
            "non_telescopic_bands": (
                NonTelescopicBand(350, D("7.60")),
                NonTelescopicBand(300, D("6.75")),
                NonTelescopicBand(None, D("9.20")),
            )
        },
        {
            "non_telescopic_bands": (
                NonTelescopicBand(200, D("6.75")),
                NonTelescopicBand(None, D("9.20")),
            )
        },
    ],
)
def test_malformed_order_fails_at_load(overrides: Dict[str, Any]) -> None:
    """A broken table is a configuration error, raised where a human is looking.

    Discovering it halfway through a billing cycle means a wrong number has
    already been shown, and there is no safe way to guess what was meant.
    """
    with pytest.raises(TariffConfigurationError):
        _order(**overrides)


def test_cycle_and_phase_parsing() -> None:
    """Config comes from YAML, so the vocabulary has to survive the trip."""
    assert CycleType.parse("monthly") is MONTHLY
    assert CycleType.parse("bi-monthly") is BI
    assert CycleType.parse("BI_MONTHLY") is BI
    assert CycleType.parse(2) is BI
    assert CycleType.parse(BI) is BI
    with pytest.raises(TariffConfigurationError):
        CycleType.parse("quarterly")
    with pytest.raises(TariffConfigurationError):
        CycleType.parse(7)
    assert cycle_days_for(MONTHLY) == 30.0 and cycle_days_for(BI) == 60.0

    module = TariffModule.from_config({"tariff": {"phase": "three"}})
    assert module.phase is Phase.THREE
    assert TariffModule.from_config({"tariff": {"phase": Phase.THREE}}).phase is (
        Phase.THREE
    )
    assert module.bill_for(100).meter_rent == D("15")
    with pytest.raises(TariffConfigurationError):
        TariffModule.from_config({"tariff": {"phase": "two"}})
    with pytest.raises(TariffConfigurationError):
        TariffModule.from_config({"tariff": {"order": "the good one"}})
    with pytest.raises(TariffConfigurationError):
        TariffModule.from_config({"tariff": {"fixed_charges": {"single": [[100]]}}})
    with pytest.raises(TariffConfigurationError):
        TariffModule(cycle_days=0.0)


def test_from_config_reads_the_site_section() -> None:
    """The whole config shape, in one pass."""
    module = TariffModule.from_config(
        {
            "tariff": {
                "energy_entity": "db.meter_b_energy",
                "export_entity": "db.meter_a_energy",
                "cycle": "bi_monthly",
                "cycle_days": 61,
                "tick_s": 300,
                "tod": True,
                "has_solar": True,
                "measures_net_import": True,
                "min_fraction": 0.3,
                "z": 1.5,
            }
        }
    )
    assert module.energy_entity == "db.meter_b_energy"
    assert module.export_entity == "db.meter_a_energy"
    assert module.cycle is BI
    assert module.cycle_days == 61.0
    assert module.tick_s == 300.0
    assert module.tod_enabled and module.has_solar and module.measures_net_import
    assert module.min_fraction == 0.3 and module.z == 1.5
    # An empty config is a valid config: the reference house's main incomer.
    assert TariffModule.from_config({}).energy_entity == "db.meter_a_energy"


# ------------------------------------------------------------------ projection


def test_projection_interval_narrows_through_the_cycle() -> None:
    """The same daily rate, believed more as the evidence accumulates."""
    widths = []
    for elapsed in (10.0, 15.0, 20.0, 25.0):
        proj = project(
            units_so_far=9.4 * elapsed,
            elapsed_days=elapsed,
            cycle_days=30.0,
            daily=[9.4] * int(elapsed),
        )
        assert proj.usable
        widths.append(proj.upper_units - proj.lower_units)
        assert proj.lower_units <= proj.projected_units <= proj.upper_units
    assert widths == sorted(widths, reverse=True)


def test_projection_of_a_finished_cycle_is_measured() -> None:
    """At the end of the cycle the "projection" is just the meter reading."""
    proj = project(
        units_so_far=283.0, elapsed_days=30.0, cycle_days=30.0, daily=[9.4] * 30
    )
    assert proj.confidence is Confidence.MEASURED
    assert proj.projected_units == pytest.approx(283.0)
    assert proj.days_remaining == 0.0
    assert proj.fraction_elapsed == 1.0


def test_projection_is_recency_weighted() -> None:
    """A declining month must not be projected from its hot first week.

    A cycle spanning the pre-monsoon peak into the monsoon has a strongly
    falling daily profile, and a flat mean over-projects it -- which is the
    difference between a warning and a false alarm.
    """
    falling = [14.0] * 7 + [7.0] * 7
    weighted = project(
        units_so_far=sum(falling), elapsed_days=14.0, cycle_days=30.0, daily=falling
    )
    flat = project(units_so_far=sum(falling), elapsed_days=14.0, cycle_days=30.0)
    assert weighted.daily_rate < flat.daily_rate
    assert weighted.projected_units < flat.projected_units


def test_projection_degenerate_inputs_are_unusable() -> None:
    """Nothing to extrapolate from is answered with silence, not a zero."""
    for kwargs in (
        {"units_so_far": 10.0, "elapsed_days": 0.0, "cycle_days": 30.0},
        {"units_so_far": 10.0, "elapsed_days": 5.0, "cycle_days": 0.0},
    ):
        proj = project(**kwargs)  # type: ignore[arg-type]
        assert proj.usable is False
        assert proj.confidence is Confidence.UNKNOWN
        assert proj.clears(250) is False
    assert "not started" in project(
        units_so_far=1.0, elapsed_days=0.0, cycle_days=30.0
    ).reason


def test_projection_payload_labels_its_confidence() -> None:
    """Rule 5: an estimated figure is labelled everywhere it is displayed."""
    proj = project(
        units_so_far=89.0, elapsed_days=9.5, cycle_days=30.0, daily=[9.4] * 9
    )
    payload = proj.as_dict()
    assert payload["confidence"] == Confidence.ESTIMATED.value
    assert payload["projection_low_units"] < payload["projected_units"]
    assert payload["cycle"] == "monthly"
    assert "projection_withheld_because" not in payload

    withheld = project(units_so_far=14.0, elapsed_days=1.5, cycle_days=30.0).as_dict()
    assert withheld["confidence"] == Confidence.UNKNOWN.value
    assert "projection_withheld_because" in withheld


def test_solar_gross_load_refuses_to_project() -> None:
    """A solar house measured on the wrong side of the meter says nothing.

    KSEB bills net import at the service entrance. A whole-house CT reads solar
    self-consumption as consumption, so the two figures can sit on opposite
    sides of the same cliff -- docs §10's highest-value open question. Refusing
    to run beats running wrong.
    """
    harness = Harness(has_solar=True, measures_net_import=False, cycle_days=30.0)
    harness.run_days(20, 12.0)
    proj = harness.module.projection()
    assert proj.usable is False
    assert "net import" in proj.reason
    assert harness.warnings() == []
    assert harness.module.projected_bill() is None

    metered = Harness(has_solar=True, measures_net_import=True, cycle_days=30.0)
    metered.run_days(20, 12.0)
    assert metered.module.projection().usable is True


# ---------------------------------------------------------------- the module


def test_module_warns_once_with_the_numbers_the_scenario_asserts() -> None:
    """The ``slab_crossing_warning`` alert, field by field.

    Nine and a half units a day in a hot April: nobody is being wasteful and no
    single appliance is at fault. The house lands at 283 and the hub speaks on
    day ten, with the meter barely a third of the way to the cliff and three
    weeks in which the family can act.
    """
    harness = Harness(cycle_days=30.0)

    harness.run_days(2, 9.43)
    assert harness.warnings() == [], "day two is guesswork; a gauge that fires here fires every cycle"

    harness.run_days(8, 9.43)
    warnings = harness.warnings()
    assert len(warnings) == 1
    warning = warnings[0]

    # Under 150 units on the meter at the moment the warning goes out. A
    # warning issued at 249 units is a receipt.
    assert harness.module.units_so_far < 150.0
    assert warning["boundary_units"] == 250
    assert warning["energy_charge_at_boundary_inr"] == pytest.approx(1432.50)
    assert warning["energy_charge_one_unit_over_inr"] == pytest.approx(1694.25)
    assert warning["crossing_cost_inr"] == pytest.approx(261.75)
    assert warning["band_rate_inr_per_unit"] == pytest.approx(6.75)
    assert warning["telescopic"] is False
    assert warning["tier"] == AlertTier.FINANCIAL.value
    assert warning["rupees"] == pytest.approx(261.75)
    assert warning["confidence"] == Confidence.ESTIMATED.value
    assert warning["includes_fixed_charge"] is False
    assert "fixed charge" in warning["disclosure"]
    assert warning["verified_against_gazette"] is False
    # In rupees, never kWh: the customer reasons in money.
    assert "Rs 261.75" in warning["message"]

    # Said once. Nineteen more days of the projection wobbling around 283 must
    # not turn a warning into weather -- and the house really does cross, so
    # the silence is not the silence of a projection that changed its mind.
    harness.run_days(19, 9.43)
    assert len(harness.warnings()) == 1
    assert harness.module.units_so_far > 250.0
    assert harness.module.final_bill().telescopic is False


def test_module_never_actuates() -> None:
    """Advise; do not act.

    An energy adviser that switches off the bedroom AC to protect its own
    projection has made a decision about somebody's sleep on the strength of a
    rupee figure this document itself grades as unverified.
    """
    harness = Harness(cycle_days=30.0)
    harness.run_days(29, 9.43)
    assert harness.warnings() != []
    assert harness.meter.commands == []


def test_unavailable_meter_is_not_zero_consumption() -> None:
    """An unavailable reading is discarded, never folded in as a zero.

    The counter is cumulative, so the next good reading carries whatever was
    consumed during the outage. Treating the gap as zero would under-project
    the month and silence the warning that matters.
    """
    harness = Harness(cycle_days=30.0)
    harness.run_days(5, 10.0)
    before = harness.module.units_so_far
    assert before == pytest.approx(50.0, abs=0.01)

    harness.meter.publish("meter_a_energy", UNAVAILABLE)
    harness.clock.advance(3600.0)
    assert harness.module.units_so_far == pytest.approx(before)

    # The meter comes back having kept counting: the gap arrives with it.
    harness.reading += 10.0
    harness.meter.publish("meter_a_energy", harness.reading)
    assert harness.module.units_so_far == pytest.approx(before + 10.0)

    # A dropped connection blanks the cache, and a poll of it must not either.
    harness.meter.drop()
    harness.clock.advance(3600.0)
    assert harness.module.units_so_far == pytest.approx(before + 10.0)


def test_meter_reset_is_not_a_negative_month() -> None:
    """A node that reboots restarts its accumulator at zero.

    Differencing straight across that would subtract a month of somebody's
    consumption from their bill projection.
    """
    harness = Harness(cycle_days=30.0)
    harness.run_days(5, 10.0)
    assert harness.module.units_so_far == pytest.approx(50.0, abs=0.01)

    harness.reading = 0.0
    harness.meter.publish("meter_a_energy", 0.0)
    harness.meter.publish("meter_a_energy", 2.5)
    assert harness.module.units_so_far == pytest.approx(52.5, abs=0.01)


def test_export_entity_nets_off_a_bidirectional_meter() -> None:
    """Net import is the billed quantity, so export is subtracted."""
    harness = Harness(cycle_days=30.0, export_entity="db.meter_b_energy")
    harness.meter.states["meter_b_energy"] = UNAVAILABLE
    harness.meter.publish("meter_b_energy", 100.0)
    harness.run_days(1, 12.0)
    imported = harness.module.units_so_far
    harness.meter.publish("meter_b_energy", 104.0)
    assert harness.module.units_so_far == pytest.approx(imported - 4.0)


def test_cycle_rolls_over_and_the_warning_is_available_again() -> None:
    """A new cycle is a new chance to cross, and a new chance to be told.

    A customer warned in April must be warned again in May; the once-per-cycle
    cap is per boundary per cycle, not per lifetime.
    """
    harness = Harness(cycle_days=30.0)
    harness.run_days(29, 9.43)
    assert len(harness.warnings()) == 1
    first_start = harness.module.cycle_start

    # Past the meter-reading date and on into the next cycle.
    harness.run_days(29, 9.43)
    assert harness.module.cycle_start != first_start
    assert harness.module.history, "the closed cycle is kept for the monthly report"
    closed = harness.module.history[0]
    assert closed["units"] == pytest.approx(283.0, abs=3.0)
    assert closed["bill"]["telescopic"] is False
    assert len(harness.warnings()) == 2
    assert harness.module.warned_boundaries == (250,)


def test_a_quiet_month_is_never_warned_about() -> None:
    """Five units a day lands at 150 and hears nothing all month."""
    harness = Harness(cycle_days=30.0)
    harness.run_days(29, 5.0)
    assert harness.warnings() == []
    assert harness.module.projection().usable is True
    assert harness.module.projection().projected_units < 200


def test_bimonthly_house_is_warned_at_its_own_boundary() -> None:
    """500 units, not 250 -- and the stake is double.

    Rendering a fixed 250 to a bi-monthly consumer is wrong by a factor of two,
    and they are the ones with sixty days in which to notice.
    """
    harness = Harness(cycle=BI, cycle_days=60.0)
    harness.run_days(40, 9.43)
    warnings = harness.warnings()
    assert len(warnings) == 1
    assert warnings[0]["boundary_units"] == 500
    assert warnings[0]["crossing_cost_inr"] == pytest.approx(516.75)
    assert warnings[0]["cycle"] == "bi_monthly"


def test_module_without_an_agent_is_inert() -> None:
    """Constructed but unregistered: no clock, no readings, no opinions."""
    module = TariffModule()
    module.start()
    module.tick()
    module.on_state("db.meter_a_energy", 1000.0)
    module.on_state("db.meter_a_energy", 1010.0)
    module.stop()
    # It still counts -- it simply has no clock to attribute the units to and
    # nothing it could raise an alert through.
    assert module.units_so_far == pytest.approx(10.0)
    assert module.cycle_start is None and module.cycle_end is None
    assert module.completed_days() == []
    assert module.elapsed_days() == 0.0
    assert module.projection().usable is False


def test_stop_cancels_the_tick() -> None:
    """Detaching the hub leaves the house alone and the timers cancelled."""
    harness = Harness(cycle_days=30.0)
    harness.run_days(1, 10.0)
    harness.agent.detach()
    units = harness.module.units_so_far
    harness.clock.advance(86400.0)
    assert harness.module.units_so_far == pytest.approx(units)


def test_snapshot_carries_the_whole_gauge() -> None:
    """One payload the app can render without recomputing anything."""
    harness = Harness(cycle_days=30.0)
    harness.run_days(12, 9.43)
    snap = harness.module.snapshot()
    assert snap["boundaries"] == [250, 300, 350, 400, 500]
    assert snap["next_boundary_units"] == 250
    assert snap["warned_boundaries"] == [250]
    assert snap["confidence"] == Confidence.ESTIMATED.value
    assert snap["bill_so_far"]["telescopic"] is True
    assert snap["projected_bill"]["telescopic"] is False
    assert snap["projected_bill"]["fixed_charge_inr"] is None
    assert repr(harness.module).startswith("<TariffModule")


def test_partial_first_day_is_excluded_from_the_daily_rate() -> None:
    """A cycle that starts at 18:00 has a six-hour first day.

    Counting it as a whole day would drag the rate down and under-project the
    month -- the direction that loses the customer ₹262.
    """
    harness = Harness(start=START.replace(hour=18), cycle_days=30.0)
    harness.run_days(12, 9.43)
    days = harness.module.completed_days()
    assert days, "eleven whole days have passed"
    assert all(day > 8.0 for day in days), "no six-hour day in the sample"


# ------------------------------------------------------------------ time of day


def test_tod_is_off_unless_the_flag_is_set() -> None:
    """Rollout is gated on metering, so ToD is a capability, not an assumption."""
    harness = Harness(cycle_days=30.0)
    harness.run_days(29, 9.43)
    assert harness.module.tod_charge() is None

    enabled = Harness(cycle_days=30.0, tod_enabled=True)
    enabled.run_days(29, 9.43)
    charge = enabled.module.tod_charge()
    assert charge is not None
    # The house runs an AC around the clock, so it buys peak and off-peak
    # units alike and the re-priced total sits near the flat one.
    flat = energy_charge(int(round(enabled.module.units_so_far)))
    assert abs(charge - flat) < flat * D("0.1")


def test_tod_reprices_within_the_slab_not_instead_of_it() -> None:
    """The multipliers compose with the band rate; they do not replace it."""
    assert LEGACY_TOD.multiplier_at_hour(20) == D("1.20")
    assert LEGACY_TOD.multiplier_at_hour(12) == D("1.00")
    assert LEGACY_TOD.multiplier_at_hour(2) == D("0.90")  # wraps past midnight
    assert LEGACY_TOD.multiplier_at(START.replace(hour=23)) == D("0.90")

    peak_only = tod_energy_charge({20: 283.0})
    flat = energy_charge(283)
    assert peak_only == flat * D("1.20")
    off_peak_only = tod_energy_charge({2: 283.0})
    assert off_peak_only == flat * D("0.90")

    # Eligibility is above 250 units/month, which is exactly where the tariff
    # stops being telescopic -- so ToD only ever re-prices a single rate.
    assert tod_applies(283) is True
    assert tod_applies(200) is False
    assert tod_applies(566, cycle=BI) is True
    assert tod_energy_charge({}, ) == D(0)
    assert LEGACY_TOD.verified is False
    assert LEGACY_TOD.peak_multiplier_range == (D("1.20"), D("1.25"))

    # An hour no window claims is priced at par rather than at nothing.
    sparse = ToDSchedule(windows=(ToDWindow("peak", 18, 22, D("2")),))
    assert sparse.multiplier_at_hour(20) == D("2")
    assert sparse.multiplier_at_hour(5) == D("1")
    # An order with no ToD schedule at all cannot be ToD-billed.
    assert tod_applies(283, order=_order()) is False
    assert tod_energy_charge({20: 283.0}, order=_order()) == energy_charge(
        283, _order()
    )


class FakeStore:
    """The two Store methods this module uses, and nothing else.

    Duck-typed on purpose: the tariff module must not import the store, so that
    either can be tested with the other absent.
    """

    def __init__(self) -> None:
        self.rows: List[Tuple[str, float]] = []
        self.events: List[Tuple[str, Dict[str, Any]]] = []

    def record(self, series: str, value: float, at: datetime, **tags: Any) -> None:
        assert at.tzinfo is not None, "the store stores timezone-aware instants"
        self.rows.append((series, value))

    def log_event(self, kind: str, at: datetime, **fields: Any) -> None:
        self.events.append((kind, dict(fields)))


def test_the_store_gets_the_projection_and_the_closed_cycle() -> None:
    """What was projected, and what the cycle actually came to."""
    harness = Harness(cycle_days=30.0)
    harness.agent.store = FakeStore()
    harness.run_days(31, 9.43)

    store = harness.agent.store
    assert [series for series, _ in store.rows] == ["tariff_projected_units"]
    assert store.rows[0][1] == pytest.approx(283.0, abs=15.0)
    kinds = [kind for kind, _ in store.events]
    assert kinds == ["tariff_cycle_closed"]
    closed = store.events[0][1]
    assert closed["telescopic"] is False
    assert closed["energy_charge_inr"] == pytest.approx(282 * 6.75, abs=15.0)


def test_a_configured_fixed_charge_lands_in_the_total() -> None:
    """When a site supplies its own figures the bill adds up to a whole one."""
    module = TariffModule.from_config(
        {
            "tariff": {
                "fixed_charges": {"single": [[100, 65], [250, 110]]},
                "fuel_surcharge_per_unit": "0.10",
            }
        }
    )
    known = module.bill_for(283)
    # 283 units is above the table's last row, so the top step applies rather
    # than the charge silently vanishing.
    assert known.fixed_charge == D("110")
    assert known.total == (
        known.energy_charge + known.duty + known.meter_rent + D("110") + D("28.30")
    )
    assert known.as_dict()["fixed_charge_inr"] == pytest.approx(110.0)
    assert "disclosure" not in known.as_dict()

    # Bi-monthly levies two months of it.
    bimonthly = TariffModule.from_config(
        {"tariff": {"cycle": "bi_monthly", "fixed_charges": {"single": [[100, 65]]}}}
    )
    assert bimonthly.bill_for(150).fixed_charge == D("130")

    empty = bill(0)
    assert empty.effective_rate == D(0)
    assert empty.as_dict()["effective_rate_inr_per_unit"] == 0.0


def test_module_ignores_entities_that_are_not_its_meter() -> None:
    """A push about someone else's sensor is not consumption."""
    harness = Harness(cycle_days=30.0)
    harness.run_days(1, 10.0)
    units = harness.module.units_so_far
    harness.module.on_state("presence_bed1.pir", True)
    harness.module.on_state("db.meter_a_power", 900.0)
    assert harness.module.units_so_far == pytest.approx(units)

    # A NaN is a sensor saying nothing, not a sensor saying zero.
    harness.meter.publish("meter_a_energy", float("nan"))
    assert harness.module.units_so_far == pytest.approx(units)


def test_hourly_buckets_follow_the_meter() -> None:
    """Units by hour-of-day, which is what time-of-day pricing needs."""
    harness = Harness(cycle_days=30.0, tod_enabled=True)
    harness.run_days(2, 12.0)
    hours = harness.module.tod_bill_units()
    assert sorted(hours) == [0, 6, 12, 18]
    assert sum(hours.values()) == pytest.approx(24.0, abs=0.01)
    # Below the eligibility band there is no ToD bill to show.
    assert harness.module.tod_charge() is None


def test_projection_of_a_zero_length_cycle_has_no_fraction() -> None:
    """Guards the display path: a divide by zero here is a crash on a gauge."""
    proj = Projection(
        units_so_far=1.0,
        projected_units=0.0,
        lower_units=0.0,
        upper_units=0.0,
        elapsed_days=1.0,
        cycle_days=0.0,
        daily_rate=0.0,
        confidence=Confidence.UNKNOWN,
        cycle=MONTHLY,
    )
    assert proj.fraction_elapsed == 0.0
    assert proj.days_remaining == 0.0


def test_no_wallclock_or_sim_import_in_the_module() -> None:
    """The two absolute rules, asserted rather than trusted.

    ``hub/`` must never import ``sim`` -- the hub ships to real hardware -- and
    nothing here may read wall time, or a thirty-day billing cycle would take
    thirty days to test.
    """
    import ast
    from pathlib import Path

    source = Path(__file__).resolve().parents[1] / "veyviz_agent" / "tariff.py"
    tree = ast.parse(source.read_text())
    imported: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    assert not [name for name in imported if name.split(".")[0] == "sim"]
    assert "time" not in imported
    banned = {"now", "utcnow", "today", "monotonic", "sleep"}
    calls = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert not (calls & banned)


def test_module_is_the_only_thing_that_needs_math() -> None:
    """A sanity check on the interval formula, independent of the code path.

    Recomputed here from first principles so a refactor of ``_weighted_stats``
    that quietly changed the interval would fail rather than move the gauge.
    """
    daily = [10.0] * 9
    proj = project(
        units_so_far=90.0, elapsed_days=9.0, cycle_days=30.0, daily=daily,
        half_life_days=1e9, min_cv=0.15, z=1.0,
    )
    sd = 0.15 * 10.0
    se = sd / math.sqrt(9)
    remaining = 21.0
    margin = math.sqrt(remaining * sd * sd + remaining * remaining * se * se)
    assert proj.projected_units == pytest.approx(300.0)
    assert proj.lower_units == pytest.approx(300.0 - margin, rel=1e-6)
    assert proj.upper_units == pytest.approx(300.0 + margin, rel=1e-6)
