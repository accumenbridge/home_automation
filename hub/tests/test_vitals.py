"""Tests for :mod:`veyviz_agent.vitals`.

The contract names two tests here and they are the two this file is built
around:

* :func:`test_summer_does_not_trigger_every_appliance` -- a hot week must not
  flag every thermostatic appliance in the house. The test checks both halves
  of the claim: that nothing alerts, *and* that the naive comparison against a
  flat four-week mean -- the one this module deliberately does not do -- would
  have flagged them all. A test that only asserted "no alerts" would pass
  against a module that never alerts at all.
* :func:`test_creep_and_step_are_distinguished` -- the same 25% rise means wear
  when it arrives over a month and a fault when it arrives on Tuesday, and the
  two produce different alert types at different tiers.

Everything else exists because of a specific way appliance monitoring goes
wrong in a real house: an unreadable meter mid-cycle, a hub that was rebooting,
a fit being extrapolated into weather it has never seen, and a module reaching
for the uncapped SAFETY tier to make sure its message got through.

No test reads wall time. ``sim`` is imported for its ``UNAVAILABLE`` sentinel
only, so that the hub's handling of an unavailable meter is proved against the
real object -- which raises on arithmetic -- rather than a stand-in that happens
to be falsy.
"""

from __future__ import annotations

import ast
import heapq
import inspect
import random
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import pytest

from sim.esphome_api import UNAVAILABLE

from veyviz_agent import vitals as vitals_module
from veyviz_agent.agent import VeyvizAgent
from veyviz_agent.clock import IST
from veyviz_agent.notify import NotifyModule
from veyviz_agent.store import Store
from veyviz_agent.tariff import CycleType, Projection
from veyviz_agent.types import AlertTier, Confidence
from veyviz_agent.vitals import (
    APPLIANCE_STEP,
    APPLIANCE_WEAR,
    CYCLES_PER_HOUR,
    DEVIATION_THRESHOLD,
    DUTY_CYCLE,
    MIN_SHAPE_POINTS,
    RUNNING_W,
    STARTUP_W,
    Appliance,
    Baseline,
    ChangeShape,
    CycleRecord,
    Deviation,
    Judgement,
    VitalsConfigurationError,
    VitalsModule,
    classify_change,
    fit_metric_baseline,
)

#: The first of a June, so a month of simulated days stays inside sensible
#: dates and a test that starts "now" cannot behave differently in December.
START = datetime(2025, 6, 1, 0, 0, 0, tzinfo=IST)

HOUR = 3600.0
DAY_S = 86400.0

#: A compressor's locked-rotor draw. Set by the motor and the supply, not by
#: the load, so it is a constant here rather than a multiple of running watts.
SPIKE_W = 700.0


# ---------------------------------------------------------------------- clock


class _Timer:
    __slots__ = ("callback", "period", "cancelled", "name")

    def __init__(
        self, callback: Callable[[], None], period: Optional[float], name: str
    ) -> None:
        self.callback = callback
        self.period = period
        self.cancelled = False
        self.name = name


class FakeClock:
    """Discrete-event virtual time satisfying :class:`veyviz_agent.clock.Clock`."""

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


class FakeDevice:
    """One ESPHome node, as much of it as the hub can see."""

    def __init__(self, name: str, states: Dict[str, Any]) -> None:
        self.name = name
        self.connected = True
        self.states: Dict[str, Any] = dict(states)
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


# -------------------------------------------------------------------- fixtures

#: The reference house's kitchen fridge, as an install survey would record it.
FRIDGE = Appliance(
    name="fridge",
    power_entity="meters.fridge_power",
    current_entity="meters.fridge_current",
    ambient_entity="meters.ambient",
    appliance_class="refrigerator",
    room="kitchen",
    make="LG",
    model="GL-D201ASPY",
    year=2019,
    rated_w=130.0,
    label="Fridge",
)

AC = Appliance(
    name="ac_bed1",
    power_entity="meters.ac_power",
    ambient_entity="meters.ambient",
    appliance_class="air_conditioner",
    room="bed1",
    make="Voltas",
    model="183V CZJ",
    year=2021,
    rated_w=1150.0,
    label="Bedroom AC",
)

GEYSER = Appliance(
    name="geyser",
    power_entity="meters.geyser_power",
    ambient_entity="meters.ambient",
    appliance_class="water_heater",
    room="bath1",
    rated_w=3000.0,
    label="Geyser",
)


class Harness:
    """An agent with one metering node and the vitals module attached."""

    def __init__(
        self,
        appliances: Sequence[Appliance] = (FRIDGE,),
        start: datetime = START,
        *,
        store: Optional[Store] = None,
        notify: bool = False,
        **settings: Any,
    ) -> None:
        self.start = start
        self.clock = FakeClock(start)
        states: Dict[str, Any] = {"ambient": 28.0}
        for appliance in appliances:
            states[appliance.power_entity.partition(".")[2]] = 0.0
            if appliance.current_entity:
                states[appliance.current_entity.partition(".")[2]] = 0.0
        self.device = FakeDevice("meters", states)
        self.store = Store() if store is None else store
        self.agent = VeyvizAgent(site="test", clock=self.clock, store=self.store)
        if notify:
            self.notify = NotifyModule(rupee_threshold=100.0)
            self.agent.register("notify", self.notify)
        # Pushes carry the whole timeline here, so the tracker's continuity
        # guard is widened past a 40-minute idle gap. In production the 60 s
        # tick keeps samples far closer together than the guard.
        settings.setdefault("max_gap_s", 4.0 * HOUR)
        settings.setdefault("tick_s", 0.0)
        self.module = VitalsModule(appliances, **settings)
        self.agent.register("vitals", self.module)
        self.agent.attach(clients={"meters": self.device})

    # -- driving ----------------------------------------------------------

    def at(self, offset_s: float) -> None:
        """Advance virtual time to ``offset_s`` after the start."""
        target = self.start + timedelta(seconds=offset_s)
        self.clock.advance((target - self.clock.now).total_seconds())

    def play(self, events: Sequence[Tuple[float, int, str, Any]]) -> None:
        """Replay a sorted timeline of publishes.

        Each event is ``(offset_s, priority, object_id, value)``. The priority
        makes an ambient change land before the cycle that happens at the same
        instant, so a cycle is attributed to the temperature it ran at.
        """
        for offset, _priority, object_id, value in sorted(events, key=lambda e: e[:2]):
            self.at(offset)
            self.device.publish(object_id, value)

    def alerts_of(self, alert_type: str) -> List[Dict[str, Any]]:
        return self.agent.alerts_of(alert_type)


def cycle_events(
    appliance: Appliance,
    *,
    days: float,
    behaviour: Callable[[int], Tuple[float, float]],
    period_s: float = HOUR,
    spike_w: float = SPIKE_W,
    start_day: int = 0,
) -> List[Tuple[float, int, str, Any]]:
    """A timeline of meter publishes for one appliance.

    Args:
        appliance: whose meter is being driven.
        days: how long to run.
        behaviour: ``day -> (duty_cycle, running_w)``.
        period_s: on-plus-off period.
        spike_w: startup draw, published as the first sample of every cycle --
            which is what a real inrush looks like to a node publishing on
            change, and how the hub gets to see one at all.
        start_day: day offset the timeline starts at.
    """
    power = appliance.power_entity.partition(".")[2]
    current = (
        appliance.current_entity.partition(".")[2] if appliance.current_entity else None
    )
    events: List[Tuple[float, int, str, Any]] = []
    offset = start_day * DAY_S
    end = offset + days * DAY_S
    while offset < end:
        day = int(offset // DAY_S)
        duty, watts = behaviour(day)
        on_s = duty * period_s
        if on_s <= 0.0:
            offset += period_s
            continue
        events.append((offset, 1, power, spike_w))
        if current is not None:
            events.append((offset, 1, current, spike_w / 230.0))
        events.append((offset + 1.0, 1, power, watts))
        if current is not None:
            events.append((offset + 1.0, 1, current, watts / 230.0))
        events.append((offset + on_s, 1, power, 0.0))
        if current is not None:
            events.append((offset + on_s, 1, current, 0.0))
        offset += period_s
    return events


def ambient_events(
    days: float, ambient: Callable[[int], float], *, start_day: int = 0
) -> List[Tuple[float, int, str, Any]]:
    """One ambient publish per simulated day, ahead of that day's first cycle."""
    return [
        (float(day) * DAY_S, 0, "ambient", ambient(day))
        for day in range(start_day, start_day + int(days))
    ]


def deviation_for(judgement: Judgement, metric: str) -> Optional[Deviation]:
    for deviation in judgement.deviations:
        if deviation.metric == metric:
            return deviation
    return None


# =====================================================================
#  The two named tests
# =====================================================================

#: A mild fortnight in Kochi: a repeating week of ambient temperatures with a
#: mean of 28 C and a 4 C spread, which is what gives the fit something to
#: regress against.
MILD_WEEK = (26.0, 27.0, 28.0, 29.0, 30.0, 29.0, 27.0)
HOT_C = 32.0

BASELINE_DAYS = 28
HOT_DAYS = 3


def _mild(day: int) -> float:
    return MILD_WEEK[day % len(MILD_WEEK)]


def _ambient(day: int) -> float:
    return _mild(day) if day < BASELINE_DAYS else HOT_C


def _fridge_behaviour(day: int) -> Tuple[float, float]:
    """A healthy fridge. Its duty cycle tracks the kitchen, exactly as designed."""
    temp = _ambient(day)
    return 0.30 + 0.02 * (temp - 28.0), 120.0 + 4.0 * (temp - 28.0)


def _ac_behaviour(day: int) -> Tuple[float, float]:
    temp = _ambient(day)
    return 0.20 + 0.05 * (temp - 28.0), 1000.0 + 10.0 * (temp - 28.0)


def _geyser_behaviour(_day: int) -> Tuple[float, float]:
    """A resistive element. Its draw is set by the supply, not by the weather."""
    return 0.08, 3000.0


def test_summer_does_not_trigger_every_appliance() -> None:
    """A hot week must not flag every thermostatic appliance in the house.

    A fridge in Kochi runs a 30% duty cycle in January and 45% in May, and
    nothing is wrong with it. A module comparing this week against a flat
    four-week mean would send an alert about every compressor in the state in
    the same week -- and would spend the customer's two monthly notifications
    on the weather, so that the month something really did fail, nobody was
    listening.

    Both halves are asserted: nothing alerts, and the flat comparison this
    module refuses to make would have flagged the thermostatic appliances.
    """
    harness = Harness(
        (FRIDGE, AC, GEYSER),
        # Judged continuously through the hot week, so a single bad hour would
        # be caught rather than averaged away by only looking at the end.
        evaluate_every_s=6.0 * HOUR,
        refit_every_s=DAY_S,
    )
    total_days = BASELINE_DAYS + HOT_DAYS
    events: List[Tuple[float, int, str, Any]] = list(ambient_events(total_days, _ambient))
    events += cycle_events(FRIDGE, days=total_days, behaviour=_fridge_behaviour)
    events += cycle_events(AC, days=total_days, behaviour=_ac_behaviour)
    events += cycle_events(GEYSER, days=total_days, behaviour=_geyser_behaviour)
    harness.play(events)
    harness.at(total_days * DAY_S)

    # Nothing was raised at any point during the hot week.
    assert harness.agent.alerts() == []

    for appliance, sensitive in ((FRIDGE, True), (AC, True), (GEYSER, False)):
        judgement = harness.module.evaluate(appliance.name)
        assert judgement.judged, judgement.reason
        assert judgement.flagged == (), (
            f"{appliance.name} was flagged during a hot week: "
            f"{[d.as_dict() for d in judgement.flagged]}"
        )

        duty = deviation_for(judgement, DUTY_CYCLE)
        assert duty is not None and duty.judged, duty
        assert duty.samples >= 4
        assert abs(duty.fraction or 1.0) < DEVIATION_THRESHOLD

        baseline = harness.module.baseline(appliance.name)
        assert baseline is not None
        flat = baseline.metrics[DUTY_CYCLE]
        if sensitive:
            # The fit is a line through temperature, and the observed duty is
            # what that line predicts for a 32 C week.
            assert duty.normalised is True
            assert flat.slope_per_c is not None and flat.slope_per_c > 0.0
            assert flat.r_squared > 0.9
            # ...and this is what the module would have said without it.
            naive = abs((duty.observed or 0.0) - flat.mean) / flat.mean
            assert naive >= DEVIATION_THRESHOLD, (
                f"{appliance.name}: the flat comparison only moved {naive:.1%}, "
                "so this test would pass against a module with no temperature "
                "normalisation at all"
            )
        else:
            # A resistive element does not move with the weather, so there is
            # no slope to find and none is invented.
            assert flat.slope_per_c is None
            assert duty.normalised is False

    # A metric with no temperature term and no variation is not compared once
    # the weather has moved: it is declined, with a reason. Silence beats a
    # wrong number, and "not judged" is a different claim from "fine".
    fridge = harness.module.evaluate(FRIDGE.name)
    cycles = deviation_for(fridge, CYCLES_PER_HOUR)
    assert cycles is not None and cycles.judged is False
    assert "weather has moved" in cycles.reason


def test_creep_and_step_are_distinguished() -> None:
    """A drift over weeks is wear; a jump on Tuesday is a fault.

    Same appliance, same metric, same final magnitude -- and two different
    alert types at two different tiers, because interrupting somebody about a
    door seal that has been perishing since April would be absurd, and burying
    "something has been left on since Tuesday" in a monthly report would be
    worse.
    """
    creeper = Appliance(
        name="creeper",
        power_entity="meters.creeper_power",
        ambient_entity="meters.ambient",
        appliance_class="refrigerator",
        room="kitchen",
        rated_w=130.0,
        label="Kitchen fridge",
    )
    stepper = Appliance(
        name="stepper",
        power_entity="meters.stepper_power",
        ambient_entity="meters.ambient",
        appliance_class="refrigerator",
        room="utility",
        rated_w=130.0,
        label="Utility fridge",
    )
    days = 31
    jump_day = 20
    noise = random.Random(11)

    def creep(day: int) -> Tuple[float, float]:
        """A seal perishing: two percent a week, every week."""
        return 0.30 + 0.20 * (day / 30.0) + noise.uniform(-0.002, 0.002), 120.0

    def step(day: int) -> Tuple[float, float]:
        """Flat, and then on the twentieth somebody leaves the door ajar."""
        base = 0.30 if day < jump_day else 0.42
        return base + noise.uniform(-0.002, 0.002), 120.0

    harness = Harness(
        (creeper, stepper),
        # Judged once, at the end. The shapes are what is under test, not the
        # moment a threshold happened to be crossed.
        evaluate_every_s=0.0,
        refit_every_s=0.0,
    )
    events: List[Tuple[float, int, str, Any]] = list(
        ambient_events(days, lambda _day: 28.0)
    )
    events += cycle_events(creeper, days=days, behaviour=creep)
    events += cycle_events(stepper, days=days, behaviour=step)
    harness.play(events)
    harness.at(days * DAY_S)

    harness.module.refit()
    harness.module.evaluate_all()

    creep_judgement = harness.module.judgements["creeper"]
    step_judgement = harness.module.judgements["stepper"]
    creep_duty = deviation_for(creep_judgement, DUTY_CYCLE)
    step_duty = deviation_for(step_judgement, DUTY_CYCLE)
    assert creep_duty is not None and creep_duty.flagged, creep_duty
    assert step_duty is not None and step_duty.flagged, step_duty

    assert creep_duty.shape is ChangeShape.CREEP
    assert step_duty.shape is ChangeShape.STEP

    # ...and that distinction is what reaches the customer.
    wear = harness.alerts_of(APPLIANCE_WEAR)
    fault = harness.alerts_of(APPLIANCE_STEP)
    assert [a["appliance"] for a in wear] == ["creeper"]
    assert [a["appliance"] for a in fault] == ["stepper"]

    assert wear[0]["tier"] == AlertTier.INFORMATIONAL.value
    assert "wear rather than a fault" in wear[0]["message"]

    # The sudden one costs money today, so it is financial and carries a
    # figure -- which is the only thing the customer's rupee threshold can be
    # compared against.
    assert fault[0]["tier"] == AlertTier.FINANCIAL.value
    assert "left switched on" in fault[0]["message"]
    assert fault[0]["rupees"] is not None and fault[0]["rupees"] > 0.0
    assert fault[0]["class"] == f"{APPLIANCE_STEP}:stepper"


# =====================================================================
#  The classifier on its own
# =====================================================================


def test_classify_change_names_a_ramp_creep() -> None:
    points = [(float(day), 0.007 * day) for day in range(28)]
    analysis = classify_change(points, scale=0.30)
    assert analysis.shape is ChangeShape.CREEP
    assert analysis.effect == pytest.approx(0.007 * 27, rel=1e-6)
    assert analysis.slope_per_day == pytest.approx(0.007, rel=1e-6)


def test_classify_change_names_a_jump_step() -> None:
    points = [(float(day), 0.0 if day < 18 else 0.12) for day in range(28)]
    analysis = classify_change(points, scale=0.30)
    assert analysis.shape is ChangeShape.STEP
    assert analysis.effect == pytest.approx(0.12)
    assert analysis.step_at_fraction == pytest.approx(18.0 / 27.0, rel=1e-6)


def test_classify_change_calls_noise_steady() -> None:
    noise = random.Random(3)
    points = [(float(day), noise.uniform(-0.004, 0.004)) for day in range(28)]
    assert classify_change(points, scale=0.30).shape is ChangeShape.STEADY


def test_classify_change_calls_a_tiny_real_change_steady() -> None:
    """Real but negligible is not worth a customer's attention."""
    points = [(float(day), 0.0 if day < 14 else 0.01) for day in range(28)]
    analysis = classify_change(points, scale=0.30)
    assert analysis.shape is ChangeShape.STEADY
    assert "too small" in analysis.reason


def test_classify_change_refuses_with_too_few_days() -> None:
    """Telling a drift from a jump needs enough days for them to look different."""
    points = [(float(day), 0.0 if day < 2 else 0.2) for day in range(MIN_SHAPE_POINTS - 1)]
    analysis = classify_change(points, scale=0.30)
    assert analysis.shape is ChangeShape.UNKNOWN
    assert "daily points" in analysis.reason


# =====================================================================
#  The fit
# =====================================================================


def test_a_slope_is_only_adopted_when_it_explains_something() -> None:
    """A line fitted through noise is worse than no line at all.

    It would move the expectation confidently in whichever direction the noise
    leaned, and confidence is what a false alert is made of.
    """
    noise = random.Random(5)
    points = [
        (26.0 + (index % 5), 0.30 + noise.uniform(-0.05, 0.05)) for index in range(60)
    ]
    fitted = fit_metric_baseline(DUTY_CYCLE, points)
    assert fitted is not None
    assert fitted.slope_per_c is None
    assert fitted.normalised is False
    assert fitted.expected(40.0) == pytest.approx(fitted.mean)


def test_a_real_slope_is_adopted_and_used() -> None:
    points = [(26.0 + (index % 5), 0.30 + 0.02 * ((index % 5) - 2)) for index in range(60)]
    fitted = fit_metric_baseline(DUTY_CYCLE, points)
    assert fitted is not None
    assert fitted.slope_per_c == pytest.approx(0.02, rel=1e-6)
    assert fitted.expected(30.0) == pytest.approx(0.30 + 0.02 * 2, rel=1e-6)
    assert fitted.in_range(31.0) is True
    assert fitted.in_range(40.0) is False


def test_a_fit_is_not_extrapolated_into_weather_it_has_never_seen() -> None:
    """A line fitted between 26 C and 30 C says nothing about 41 C."""
    harness = Harness((FRIDGE,), evaluate_every_s=0.0, refit_every_s=0.0)
    days = 31

    def behaviour(day: int) -> Tuple[float, float]:
        temp = _mild(day) if day < 28 else 41.0
        return 0.30 + 0.02 * (temp - 28.0), 120.0

    events: List[Tuple[float, int, str, Any]] = list(
        ambient_events(days, lambda day: _mild(day) if day < 28 else 41.0)
    )
    events += cycle_events(FRIDGE, days=days, behaviour=behaviour)
    harness.play(events)
    harness.at(days * DAY_S)
    harness.module.refit()

    judgement = harness.module.evaluate(FRIDGE.name)
    duty = deviation_for(judgement, DUTY_CYCLE)
    assert duty is not None
    assert duty.judged is False
    assert "extrapolation" in duty.reason
    assert harness.module.evaluate_all() and harness.agent.alerts() == []


def test_no_baseline_means_no_judgement() -> None:
    """A fortnight of history is the price of an opinion."""
    harness = Harness((FRIDGE,), evaluate_every_s=0.0, refit_every_s=0.0)
    events: List[Tuple[float, int, str, Any]] = list(
        ambient_events(5, lambda day: _mild(day))
    )
    events += cycle_events(
        FRIDGE, days=5, behaviour=lambda _day: (0.30, 120.0)
    )
    harness.play(events)
    harness.at(5 * DAY_S)
    harness.module.refit()

    assert harness.module.baseline(FRIDGE.name) is None
    judgement = harness.module.evaluate(FRIDGE.name)
    assert judgement.judged is False
    assert "no baseline" in judgement.reason
    assert harness.module.evaluate_all() and harness.agent.alerts() == []


# =====================================================================
#  Cycle detection
# =====================================================================


def test_cycles_are_measured_from_the_meter() -> None:
    """Duty, running watts and the startup spike, from power readings alone."""
    harness = Harness((FRIDGE,), evaluate_every_s=0.0, refit_every_s=0.0)
    # Two full periods so the second cycle has an idle stretch before it and
    # can therefore report a duty cycle at all.
    harness.play(
        cycle_events(FRIDGE, days=3.0 / 24.0, behaviour=lambda _d: (0.25, 120.0))
    )
    harness.at(3 * HOUR)

    records = harness.module.records(FRIDGE.name)
    assert len(records) == 3
    first, second = records[0], records[1]

    assert first.off_s is None  # nothing observed before it: no duty claimed
    assert DUTY_CYCLE not in first.metrics()

    assert second.on_s == pytest.approx(900.0)
    assert second.off_s == pytest.approx(2700.0)
    assert second.metrics()[DUTY_CYCLE] == pytest.approx(0.25, rel=1e-3)
    assert second.metrics()[CYCLES_PER_HOUR] == pytest.approx(1.0, rel=1e-3)
    # The inrush is one second of 700 W inside a 900 s cycle, so the mean
    # running figure is barely moved by it -- but the spike itself is kept.
    assert second.metrics()[RUNNING_W] == pytest.approx(120.6, abs=0.2)
    assert second.metrics()[STARTUP_W] == pytest.approx(SPIKE_W)
    assert second.peak_a == pytest.approx(SPIKE_W / 230.0, rel=1e-6)
    assert second.ambient_c == pytest.approx(28.0)


def test_an_unavailable_meter_does_not_end_a_cycle() -> None:
    """UNAVAILABLE is not zero watts. It is the absence of a reading."""
    harness = Harness((FRIDGE,), evaluate_every_s=0.0, refit_every_s=0.0)
    harness.at(0)
    harness.device.publish("fridge_power", 120.0)
    harness.at(60)
    harness.device.publish("fridge_power", UNAVAILABLE)
    harness.at(120)

    tracker = harness.module._trackers[FRIDGE.name]
    assert tracker.running is True
    assert harness.module.records(FRIDGE.name) == []

    # The reading comes back, still running, and the cycle closes normally.
    harness.device.publish("fridge_power", 120.0)
    harness.at(180)
    harness.device.publish("fridge_power", 0.0)
    assert len(harness.module.records(FRIDGE.name)) == 1


def test_a_hub_that_stopped_watching_abandons_the_open_cycle() -> None:
    """A hub that was rebooting did not watch a two-hour compressor run."""
    harness = Harness(
        (FRIDGE,), evaluate_every_s=0.0, refit_every_s=0.0, max_gap_s=900.0
    )
    harness.at(0)
    harness.device.publish("fridge_power", 120.0)
    harness.at(3 * HOUR)  # the hub was away
    harness.device.publish("fridge_power", 0.0)

    assert harness.module.records(FRIDGE.name) == []
    assert harness.module._trackers[FRIDGE.name].dropped == 1


def test_the_poll_notices_what_a_push_never_reports() -> None:
    """ESPHome publishes on change, so a steady load produces no messages.

    Polling is not belt-and-braces here: without it, an appliance sitting at a
    constant 120 W would never be observed to have ended a cycle at all.
    """
    harness = Harness(
        (FRIDGE,), evaluate_every_s=0.0, refit_every_s=0.0, tick_s=60.0
    )
    harness.at(0)
    harness.device.publish("fridge_power", 120.0)
    # No further publishes: the value simply sits in the client's cache.
    harness.device.states["fridge_power"] = 0.0
    harness.at(600)

    records = harness.module.records(FRIDGE.name)
    assert len(records) == 1
    assert records[0].on_s == pytest.approx(60.0)


# =====================================================================
#  Tiers, registry and rebaselining
# =====================================================================


def _stepped_harness(**settings: Any) -> Harness:
    """A fridge whose duty cycle jumps on day 20, with everything else steady."""
    harness = Harness(
        (FRIDGE,), evaluate_every_s=0.0, refit_every_s=0.0, **settings
    )
    days = 31
    events: List[Tuple[float, int, str, Any]] = list(
        ambient_events(days, lambda _day: 28.0)
    )
    events += cycle_events(
        FRIDGE,
        days=days,
        behaviour=lambda day: (0.30 if day < 20 else 0.45, 120.0),
    )
    harness.play(events)
    harness.at(days * DAY_S)
    harness.module.refit()
    return harness


def test_vitals_never_raises_safety() -> None:
    """SAFETY is uncapped and wakes a household at 3am. A fridge is not that.

    A module that reached for the uncapped tier to be sure its message got
    through would be spending the budget a leak sensor needs.
    """
    harness = _stepped_harness()
    harness.module.evaluate_all()
    raised = harness.agent.alerts()
    assert raised, "the stepped fridge should have said something"
    assert all(alert["tier"] != AlertTier.SAFETY.value for alert in raised)


def test_a_step_is_priced_at_the_marginal_rate() -> None:
    """Under a telescopic tariff the last unit of the month is not the average one."""
    harness = _stepped_harness()
    harness.module.evaluate_all()
    alert = harness.alerts_of(APPLIANCE_STEP)[0]
    assert alert["rupees"] > 0.0
    assert alert["confidence"] == Confidence.ESTIMATED.value
    assert "estimated" in alert["message"]


def test_class_norms_never_raise_an_alert_on_their_own() -> None:
    """A class norm knows nothing about this kitchen. It reports; it does not alert.

    The registry is what makes a day-one comparison possible at all, and it is
    also exactly the kind of comparison that must not be allowed to interrupt
    anybody: the alert would be about our statistics rather than their house.
    """
    thirsty = Appliance(
        name="fridge",
        power_entity="meters.fridge_power",
        ambient_entity="meters.ambient",
        appliance_class="refrigerator",
        room="kitchen",
        make="Godrej",
        model="RD EDGE",
        year=2011,
        rated_w=130.0,
    )
    harness = Harness((thirsty,), evaluate_every_s=0.0, refit_every_s=0.0)
    events: List[Tuple[float, int, str, Any]] = list(
        ambient_events(6, lambda _day: 28.0)
    )
    # Drawing more than twice what its class does, from the very first cycle.
    events += cycle_events(thirsty, days=6, behaviour=lambda _d: (0.35, 300.0))
    harness.play(events)
    harness.at(6 * DAY_S)
    harness.module.refit()
    harness.module.evaluate_all()

    assert harness.agent.alerts() == []
    comparison = {d.metric: d for d in harness.module.class_comparison("fridge")}
    running = comparison[RUNNING_W]
    assert running.fraction is not None and running.fraction > 1.0
    assert "never raises an alert" in running.reason

    report = harness.module.report()["appliances"]["fridge"]
    assert report["registry"]["model"] == "RD EDGE"
    assert report["judgement"]["judged"] is False
    assert any(row["metric"] == RUNNING_W for row in report["class_comparison"])


def test_a_dismissal_rebaselines_and_the_alert_stops() -> None:
    """"We replaced the fridge" throws away the history as well as the alert.

    Keeping four weeks of the old machine's cycles would refit the identical
    baseline within a day and tell the customer the same thing on Tuesday.
    """
    harness = _stepped_harness(notify=True)
    harness.module.evaluate_all()
    assert harness.alerts_of(APPLIANCE_STEP)

    before = len(harness.module.records(FRIDGE.name))
    assert before > 0

    dismissal = harness.notify.dismiss(
        f"{APPLIANCE_STEP}:fridge", "we replaced the fridge"
    )
    assert dismissal.rebaselined is True
    assert harness.module.records(FRIDGE.name) == []
    assert harness.module.baseline(FRIDGE.name) is None

    # Nothing more is said, and the agent records nothing either.
    raised = len(harness.agent.alerts())
    harness.module.refit()
    harness.module.evaluate_all()
    assert len(harness.agent.alerts()) == raised


def test_a_dismissal_of_one_appliance_does_not_rebaseline_another() -> None:
    harness = Harness((FRIDGE, GEYSER), evaluate_every_s=0.0, refit_every_s=0.0)
    harness.play(cycle_events(FRIDGE, days=2, behaviour=lambda _d: (0.3, 120.0)))
    harness.play(cycle_events(GEYSER, days=2, behaviour=lambda _d: (0.08, 3000.0)))
    harness.at(2 * DAY_S)
    assert harness.module.records(GEYSER.name)

    assert harness.module.rebaseline(f"{APPLIANCE_WEAR}:fridge", "old fridge") is True
    assert harness.module.records(FRIDGE.name) == []
    assert harness.module.records(GEYSER.name) != []

    # A class this module does not own is not its business.
    assert harness.module.rebaseline("slab_crossing", "not mine") is False


def test_baselines_and_history_survive_a_reboot() -> None:
    """It takes a fortnight to earn an opinion; updates happen more often."""
    store = Store()
    first = Harness((FRIDGE,), store=store, evaluate_every_s=0.0, refit_every_s=0.0)
    days = 20
    events: List[Tuple[float, int, str, Any]] = list(
        ambient_events(days, lambda day: _mild(day))
    )
    events += cycle_events(
        FRIDGE, days=days, behaviour=lambda day: (0.30 + 0.02 * (_mild(day) - 28.0), 120.0)
    )
    first.play(events)
    first.at(days * DAY_S)
    first.module.refit()
    learned = first.module.baseline(FRIDGE.name)
    assert learned is not None
    first.module.stop()

    rebooted = Harness(
        (FRIDGE,),
        START + timedelta(days=days),
        store=store,
        evaluate_every_s=0.0,
        refit_every_s=0.0,
    )
    restored = rebooted.module.baseline(FRIDGE.name)
    assert restored is not None
    assert restored.metrics[DUTY_CYCLE].mean == pytest.approx(
        learned.metrics[DUTY_CYCLE].mean
    )
    assert restored.metrics[DUTY_CYCLE].slope_per_c == pytest.approx(
        learned.metrics[DUTY_CYCLE].slope_per_c
    )
    # And the cycles themselves came back, so the fortnight is not restarted.
    assert len(rebooted.module.records(FRIDGE.name)) == len(
        first.module.records(FRIDGE.name)
    )


def test_a_rebaselined_appliance_is_not_resurrected_by_a_reboot() -> None:
    """"We deliberately know nothing" must survive a restart as itself."""
    store = Store()
    harness = Harness((FRIDGE,), store=store, evaluate_every_s=0.0, refit_every_s=0.0)
    harness.play(cycle_events(FRIDGE, days=2, behaviour=lambda _d: (0.3, 120.0)))
    harness.at(2 * DAY_S)
    harness.module.forget(FRIDGE.name, reason="replaced")

    rebooted = Harness(
        (FRIDGE,), START + 2 * timedelta(days=1), store=store,
        evaluate_every_s=0.0, refit_every_s=0.0,
    )
    assert rebooted.module.baseline(FRIDGE.name) is None


# =====================================================================
#  Configuration
# =====================================================================


def test_an_appliance_without_a_meter_is_refused() -> None:
    with pytest.raises(VitalsConfigurationError, match="power_entity"):
        Appliance(name="fridge", power_entity="")


def test_overlapping_on_and_off_thresholds_are_refused() -> None:
    with pytest.raises(VitalsConfigurationError, match="off_max_w"):
        Appliance(
            name="fridge", power_entity="meters.p", off_max_w=50.0, running_w=30.0
        )


def test_an_unknown_appliance_class_is_refused_at_load_time() -> None:
    """On the installer's laptop, not on the first hot night."""
    with pytest.raises(VitalsConfigurationError, match="unknown appliance_class"):
        Appliance(name="fridge", power_entity="meters.p", appliance_class="teleporter")


def test_from_config_builds_the_fleet() -> None:
    module = VitalsModule.from_config(
        {
            "vitals": {
                "outdoor_temperature_entity": "presence_outdoor.temperature",
                "tick_s": 30,
                "appliances": {
                    "fridge": {
                        "power_entity": "sw_kitchen.meter_power",
                        "appliance_class": "refrigerator",
                        "make": "LG",
                        "year": "2019",
                        "rated_w": "130",
                    }
                },
            }
        }
    )
    assert module.outdoor_temperature_entity == "presence_outdoor.temperature"
    assert module.tick_s == 30.0
    fridge = module.appliances["fridge"]
    assert fridge.year == 2019 and fridge.rated_w == 130.0
    assert fridge.weather_driven is True


def test_from_config_refuses_a_setting_it_does_not_understand() -> None:
    """A typo in a config file must not become an appliance nobody watches."""
    with pytest.raises(VitalsConfigurationError, match="unknown appliance settings"):
        VitalsModule.from_config(
            {"vitals": {"appliances": {"fridge": {"power_entity": "a.b", "powr_w": 3}}}}
        )


def test_duplicate_appliances_are_refused() -> None:
    with pytest.raises(VitalsConfigurationError, match="duplicate"):
        VitalsModule([FRIDGE, FRIDGE])


def test_the_ambient_falls_back_to_the_outdoor_sensor() -> None:
    """The room's own sensor is better; the outdoor one is better than nothing."""
    roomless = Appliance(
        name="pump",
        power_entity="meters.pump_power",
        appliance_class="pump",
        rated_w=750.0,
    )
    harness = Harness(
        (roomless,),
        evaluate_every_s=0.0,
        refit_every_s=0.0,
        outdoor_temperature_entity="meters.ambient",
    )
    assert harness.module.ambient_for(roomless) == pytest.approx(28.0)

    harness.device.publish("ambient", UNAVAILABLE)
    assert harness.module.ambient_for(roomless) is None


# =====================================================================
#  Architecture
# =====================================================================


def test_vitals_never_actuates() -> None:
    """An appliance behaving oddly is a thing to tell somebody about.

    Not a thing to switch off: the socket may have an immersion rod or a CPAP
    machine in it, which is why ``rules.py`` refuses to automate sockets at
    all. The source is read rather than trusted.
    """
    tree = ast.parse(inspect.getsource(vitals_module))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in {
                "command",
                "send_command",
                "switch_command",
                "execute_service",
            }, f"vitals.py calls {node.func.attr}()"


def test_vitals_never_reads_wall_time_and_never_imports_sim() -> None:
    tree = ast.parse(inspect.getsource(vitals_module))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in {"now", "utcnow", "today", "sleep"}
        if isinstance(node, ast.Import):
            names = [alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [(node.module or "").split(".")[0]]
        else:
            continue
        assert "sim" not in names, "the hub must never import sim"


def test_every_figure_vitals_publishes_is_estimated() -> None:
    """Nothing here is measured directly: it is a mean against a regression."""
    record = CycleRecord(
        appliance="fridge",
        started_at=START,
        ended_at=START + timedelta(minutes=15),
        on_s=900.0,
        off_s=2700.0,
        mean_w=120.0,
        peak_w=700.0,
        ambient_c=28.0,
    )
    deviation = Deviation(
        appliance="fridge",
        metric=DUTY_CYCLE,
        judged=True,
        observed=record.metrics()[DUTY_CYCLE],
        expected=0.30,
        fraction=-0.1667,
    )
    reading = deviation.reading(at=START)
    assert reading.confidence is Confidence.ESTIMATED
    assert reading.value == pytest.approx(0.25)
    assert deviation.as_dict()["confidence"] == Confidence.ESTIMATED.value


def test_baseline_round_trips_through_the_store() -> None:
    baseline = Baseline(
        appliance="fridge",
        metrics={
            DUTY_CYCLE: fit_metric_baseline(
                DUTY_CYCLE, [(26.0 + (i % 5), 0.30 + 0.02 * ((i % 5) - 2)) for i in range(60)]
            )
        },  # type: ignore[dict-item]
        cycles=60,
        window_days=28.0,
        span_days=20.0,
        fitted_at=START,
    )
    store = Store()
    store.put_baseline("fridge", baseline.as_dict(), at=START)
    restored = Baseline.from_dict(store.get_baseline("fridge") or {})
    assert restored.appliance == "fridge"
    assert restored.fitted_at == START
    assert restored.metrics[DUTY_CYCLE].slope_per_c == pytest.approx(0.02, rel=1e-6)


def test_a_change_is_priced_against_the_household_projection() -> None:
    """Marginal, not average: the last unit of the month is not the average one.

    A household heading for 260 units pays the non-telescopic rate on the whole
    month, so an extra seven units there costs a good deal more than the same
    seven on top of 120. Pricing against the tariff module's own projection is
    what keeps the two modules from disagreeing about the same house.
    """
    harness = _stepped_harness()

    class _Tariff:
        """Only the surface vitals uses -- projection(), and nothing else."""

        def projection(self) -> Projection:
            return Projection(
                units_so_far=200.0,
                projected_units=260.0,
                lower_units=250.0,
                upper_units=270.0,
                elapsed_days=23.0,
                cycle_days=30.0,
                daily_rate=8.7,
                confidence=Confidence.ESTIMATED,
                cycle=CycleType.MONTHLY,
            )

    assert harness.module._base_units() == 200  # the default, with no tariff module
    harness.agent.register("tariff", _Tariff())
    assert harness.module._base_units() == 260

    harness.module.evaluate_all()
    alert = harness.alerts_of(APPLIANCE_STEP)[0]
    assert alert["rupees"] > 0.0


def test_the_snapshot_says_what_is_being_watched() -> None:
    harness = _stepped_harness()
    harness.module.evaluate_all()
    snapshot = harness.module.snapshot()["appliances"]["fridge"]
    assert snapshot["has_baseline"] is True
    assert snapshot["cycles"] > 0
    assert DUTY_CYCLE in snapshot["flagged"]

    report = harness.module.report()
    assert report["confidence"] == Confidence.ESTIMATED.value
    assert "estimates" in report["disclosure"]
    assert report["appliances"]["fridge"]["temperature_sensitive"] is True


def test_the_registry_is_carried_into_the_alert() -> None:
    """Make, model and year are what turn "your fridge" into something actionable."""
    harness = _stepped_harness()
    harness.module.evaluate_all()
    alert = harness.alerts_of(APPLIANCE_STEP)[0]
    assert alert["make"] == "LG" and alert["year"] == 2019
    assert alert["room"] == "kitchen"
    assert FRIDGE.describe() == "Fridge, LG GL-D201ASPY, 2019"


def test_a_deviation_with_nothing_observed_reads_unknown() -> None:
    """Rule 5 all the way down: no observation is not a value of zero."""
    deviation = Deviation(appliance="fridge", metric=DUTY_CYCLE, judged=False)
    reading = deviation.reading(at=START)
    assert reading.known is False
    assert deviation.direction == "unknown"
    assert deviation.flagged is False
