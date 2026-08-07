"""Tests for :mod:`veyviz_agent.energy`.

The contract names one test here -- ``test_energy_marked_estimated_on_inverter``
-- and it is the one this whole file is arranged around. Everything else exists
because of a specific way the module could be confidently wrong at the moment a
customer is standing in a half-lit house:

* :func:`test_inverter_needs_both_halves_of_the_disagreement` -- mains-dead
  alone is not inverter mode and load-flowing alone is not either. The
  disagreement between two measurements on opposite sides of the changeover is
  the whole observable.
* :func:`test_unavailable_grid_sense_is_unknown_not_a_guess` -- if the sense
  itself has gone, the hub does not know what is happening. Rule 5.
* :func:`test_no_kwh_figure_while_on_battery` -- the meter cannot integrate on a
  modified sine wave, and the energy flowing came out of a battery KSEB billed
  months ago. A kWh number there would be wrong in two directions at once.
* :func:`test_pooja_lamp_never_appears_in_shed_ranking` and
  :func:`test_essential_load_never_recommended` -- the two loads the product is
  not entitled to have an opinion about.
* :func:`test_energy_module_never_actuates` -- load shedding is a ranking handed
  to a person. The module has no actuation path and the test reads the source to
  prove it.

No test reads wall time. :class:`FakeClock` is a discrete-event scheduler over an
explicit epoch. ``sim`` is imported for its ``UNAVAILABLE`` sentinel only, so
that the hub's handling of an unavailable meter is proved against the real
object -- which raises on arithmetic -- rather than against a stand-in that
happens to be falsy.
"""

from __future__ import annotations

import ast
import heapq
import inspect
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

from sim.esphome_api import UNAVAILABLE

from veyviz_agent import energy as energy_module
from veyviz_agent.agent import VeyvizAgent
from veyviz_agent.clock import IST
from veyviz_agent.energy import (
    ASSUMED_VOLTAGE_V,
    BATTERY_LOW_ALERT,
    GRID_LIVE_V,
    INVERTER_MODE_ALERT,
    BatterySpec,
    Circuit,
    EnergyModule,
    ShedLoad,
    SupplyMode,
)
from veyviz_agent.rules import LoadKind
from veyviz_agent.store import Store
from veyviz_agent.tariff import TariffModule
from veyviz_agent.types import AlertTier, Confidence, Reading

#: An ordinary Kerala evening. The ``inverter_modified_sine`` scenario starts
#: here, and a test that starts "now" behaves differently in June and December.
START = datetime(2025, 6, 1, 19, 0, 0, tzinfo=IST)

#: Mains volts while KSEB is up. Not 230.0, so a test that accidentally asserts
#: the assumed voltage cannot pass by coincidence.
MAINS_V = 232.0

BATTERY = BatterySpec(usable_wh=1200.0, efficiency=0.85, max_output_w=800.0)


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
    """Discrete-event virtual time satisfying :class:`veyviz_agent.clock.Clock`.

    Four methods wide, exactly like the protocol, which is what proves the hub
    needs nothing more from time than the protocol offers.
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
    """One ESPHome node, as much of it as the hub can see.

    Mirrors ``sim.esphome_api.APIClient`` where it matters: the cache is updated
    before listeners fire, unknown entities read UNAVAILABLE, and commands are
    recorded so a test can assert that none were sent.
    """

    def __init__(self, name: str, states: Dict[str, Any]) -> None:
        self.name = name
        self.connected = True
        self.states: Dict[str, Any] = dict(states)
        self.commands: List[Tuple[str, Dict[str, Any]]] = []
        self._listeners: List[Callable[[_Update], None]] = []

    def list_entities(self) -> List[Dict[str, Any]]:
        return [
            {
                "object_id": oid,
                "kind": "switch" if oid.startswith("relay") else "sensor",
            }
            for oid in self.states
        ]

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

    def publish_all(self, values: Dict[str, Any]) -> None:
        for object_id, value in values.items():
            self.publish(object_id, value)

    def drop(self) -> None:
        """A radio drop: every cached value becomes a guess, so it is blanked."""
        self.connected = False
        for object_id in self.states:
            self.states[object_id] = UNAVAILABLE


# -------------------------------------------------------------------- harness

#: The reference house's loads, as an install survey would record them.
SURVEY_LOADS: Tuple[ShedLoad, ...] = (
    ShedLoad(
        name="geyser",
        kind=LoadKind.GEYSER,
        label="Geyser",
        rated_w=3000.0,
        circuit="db.meter_b",
        switch_entity="db.relay1",
        room="bath1",
    ),
    ShedLoad(
        name="ac_bed1",
        kind=LoadKind.AC,
        label="Bedroom AC",
        rated_w=1150.0,
        switch_entity="db.relay3",
        room="bed1",
    ),
    ShedLoad(
        name="socket_living",
        kind=LoadKind.SOCKET,
        label="Living room socket",
        rated_w=90.0,
        switch_entity="sw_living.relay3",
        room="living",
    ),
    ShedLoad(
        name="fan_living",
        kind=LoadKind.FAN,
        label="Living room fan",
        rated_w=60.0,
        switch_entity="sw_living.relay2",
        room="living",
    ),
    ShedLoad(
        name="light_living",
        kind=LoadKind.LIGHT,
        label="Living room light",
        rated_w=12.0,
        switch_entity="sw_living.relay1",
        room="living",
    ),
    ShedLoad(
        name="pooja_lamp",
        kind=LoadKind.POOJA_LAMP,
        label="Pooja lamp",
        rated_w=5.0,
        switch_entity="sw_living.relay4",
        room="living",
    ),
    ShedLoad(
        name="oxygen_concentrator",
        kind=LoadKind.SOCKET,
        label="Oxygen concentrator",
        rated_w=350.0,
        switch_entity="sw_bed1.relay4",
        room="bed1",
        essential=True,
    ),
)


class Harness:
    """An agent with a DB module, a wall switch and the energy module attached.

    Starts on clean mains with a fan and a lamp running in the living room --
    the opening of ``inverter_modified_sine``. Establishing that the meters work
    first is what makes their later silence a decision rather than a device that
    never worked.
    """

    def __init__(
        self,
        start: datetime = START,
        *,
        loads: Tuple[ShedLoad, ...] = SURVEY_LOADS,
        battery: Optional[BatterySpec] = BATTERY,
        store: bool = True,
        **settings: Any,
    ) -> None:
        self.clock = FakeClock(start)
        self.db = FakeDevice(
            "db",
            {
                "meter_a_voltage": MAINS_V,
                "meter_a_current": 0.42,
                "meter_a_power": 95.0,
                "meter_a_energy": 1000.0,
                "meter_b_voltage": MAINS_V,
                "meter_b_current": 0.0,
                "meter_b_power": 0.0,
                "meter_b_energy": 300.0,
                "grid_voltage": MAINS_V,
                "grid_frequency": 50.0,
                "relay1": False,
                "relay3": False,
            },
        )
        self.sw = FakeDevice(
            "sw_living",
            {
                "meter_voltage": MAINS_V,
                "meter_current": 0.31,
                "meter_power": 72.0,
                "meter_energy": 120.0,
                "relay1": True,
                "relay2": True,
                "relay3": True,
                "relay4": True,
            },
        )
        self.store = Store() if store else None
        self.agent = VeyvizAgent(site="test", clock=self.clock, store=self.store)
        settings.setdefault("loads", loads)
        if battery is not None:
            settings.setdefault("battery", battery)
        self.module = EnergyModule(**settings)
        self.agent.register("energy", self.module)
        self.agent.attach(clients={"db": self.db, "sw_living": self.sw})

    # ------------------------------------------------------------- transitions

    def go_inverter(self, *, main_a: float = 0.42, geyser_a: float = 0.0) -> None:
        """KSEB drops out and the inverter picks the house up.

        Exactly what the devices do in ``inverter_modified_sine``: the
        mains-side sense reads a true 0.0 V, the frequency entity goes away
        because a waveform that does not exist has no frequency, both BL0940s
        suppress voltage and power, and every one of them keeps publishing
        current.
        """
        self.db.publish_all(
            {
                "grid_voltage": 0.0,
                "grid_frequency": UNAVAILABLE,
                "meter_a_voltage": UNAVAILABLE,
                "meter_a_power": UNAVAILABLE,
                "meter_a_current": main_a,
                "meter_b_voltage": UNAVAILABLE,
                "meter_b_power": UNAVAILABLE,
                "meter_b_current": geyser_a,
            }
        )
        self.sw.publish_all(
            {
                "meter_voltage": UNAVAILABLE,
                "meter_power": UNAVAILABLE,
                "meter_current": 0.31,
            }
        )

    def go_grid(self, *, main_w: float = 95.0) -> None:
        """Mains returns and the meters resume on their own."""
        self.db.publish_all(
            {
                "grid_voltage": MAINS_V,
                "grid_frequency": 50.0,
                "meter_a_voltage": MAINS_V,
                "meter_a_power": main_w,
                "meter_a_current": round(main_w / MAINS_V, 3),
                "meter_b_voltage": MAINS_V,
                "meter_b_power": 0.0,
                "meter_b_current": 0.0,
            }
        )
        self.sw.publish_all(
            {
                "meter_voltage": MAINS_V,
                "meter_power": 72.0,
                "meter_current": 0.31,
            }
        )

    def go_dark(self) -> None:
        """A whole-house outage with no inverter: the nodes die too.

        Only the DB module survives, because its mains-side sense is what the
        scenario is about; every meter reading is blanked, which is what the API
        client does the moment a connection drops.
        """
        for entity in (
            "meter_a_voltage",
            "meter_a_current",
            "meter_a_power",
            "meter_b_voltage",
            "meter_b_current",
            "meter_b_power",
        ):
            self.db.publish(entity, UNAVAILABLE)
        self.db.publish_all({"grid_voltage": 0.0, "grid_frequency": UNAVAILABLE})
        self.sw.drop()
        self.module.evaluate()

    def run_geyser(self) -> None:
        """Somebody left the geyser on when the supply failed. Very common."""
        self.db.publish("relay1", True)
        self.db.publish("meter_b_current", 13.0)
        self.db.publish("meter_a_current", 13.42)

    def advance(self, seconds: float) -> None:
        self.clock.advance(seconds)

    def alerts(self, alert_type: str) -> List[Dict[str, Any]]:
        return self.agent.alerts_of(alert_type)


def _values(readings: Dict[str, Reading]) -> Dict[str, Reading]:
    """Only the readings that actually carry a number."""
    return {name: r for name, r in readings.items() if r.value is not None}


# ------------------------------------------------------- the contract's test


def test_energy_marked_estimated_on_inverter() -> None:
    """On the inverter every published figure is ESTIMATED, with no exception.

    The named test from the Phase 3 contract. It asserts the whole shape of the
    fallback rather than one flag, because the failure this guards against is
    not "the module forgot to set a flag" -- it is a single measured-looking
    number surviving into a rupee figure, where nobody would ever catch it.

    Four things have to hold at once:

    1. the mode is detected from the grid/meter disagreement and nothing else;
    2. every value in :meth:`EnergyModule.readings` is ESTIMATED, and the
       snapshot the app renders labels every one of them;
    3. the figures really are the current-only estimate at the assumed voltage,
       carrying VA rather than W;
    4. what the customer gets is a runtime and a shed ranking -- not a kWh
       figure, which is not offered at all.
    """
    harness = Harness()
    assert harness.module.mode is SupplyMode.GRID

    harness.go_inverter()
    module = harness.module
    assert module.mode is SupplyMode.INVERTER
    assert module.estimating is True
    assert module.confidence is Confidence.ESTIMATED

    # (2) Every value, without exception. Iterated rather than spot-checked:
    # a new reading added later must fail this test until it is labelled.
    readings = module.readings()
    assert _values(readings), "the module published nothing at all"
    for name, reading in _values(readings).items():
        assert reading.confidence is Confidence.ESTIMATED, (
            f"{name} came back {reading.confidence.value} while the house is on "
            "battery; voltage and power-factor arithmetic is invalid on a "
            "modified sine wave, so there is no measured value to be had"
        )

    snapshot = module.snapshot()
    assert snapshot["mode"] == "inverter"
    assert snapshot["estimated"] is True
    assert snapshot["confidence"] == Confidence.ESTIMATED.value
    assert snapshot["assumed_voltage_v"] == ASSUMED_VOLTAGE_V
    for name, payload in snapshot["readings"].items():
        if payload["value"] is not None:
            assert payload["confidence"] == "estimated", name
    assert "estimated" in snapshot["disclosure"].lower()
    assert "current alone" in snapshot["disclosure"]

    # (3) The estimate is I x 230, and it is apparent power, not active power.
    house = module.house_power()
    assert house.value == pytest.approx(0.42 * ASSUMED_VOLTAGE_V, rel=1e-9)
    assert house.unit == "VA"
    assert module.circuit_power("sw_living.meter").value == pytest.approx(
        0.31 * ASSUMED_VOLTAGE_V, rel=1e-9
    )

    # (4) A runtime and a ranking; no kWh anywhere.
    runtime = module.battery_runtime()
    assert runtime.confidence is Confidence.ESTIMATED
    assert runtime.value is not None and runtime.value > 0.0
    assert runtime.unit == "min"
    assert module.shed_plan(), "an outage with loads running and nothing to shed"
    assert module.house_energy_kwh().confidence is Confidence.UNKNOWN
    assert "house_energy" not in readings
    assert "cost" not in snapshot


# --------------------------------------------------------------- detection


def test_grid_readings_are_measured() -> None:
    """On a clean sinusoid the meters mean what the datasheet says they mean."""
    module = Harness().module
    assert module.mode is SupplyMode.GRID
    assert module.confidence is Confidence.MEASURED

    house = module.house_power()
    assert house.value == pytest.approx(95.0)
    assert house.confidence is Confidence.MEASURED
    assert house.unit == "W"
    # Measured power, not current x an assumption: the mains is 232 V here, so
    # a module quietly estimating would be visibly out.
    assert house.value != pytest.approx(0.42 * ASSUMED_VOLTAGE_V)
    assert module.circuit_power("sw_living.meter").confidence is Confidence.MEASURED


def test_inverter_needs_both_halves_of_the_disagreement() -> None:
    """Neither observable alone means anything; the pair is the signal."""
    harness = Harness()

    # Load flowing with the mains up is just an ordinary evening.
    assert harness.module.load_seen() is True
    assert harness.module.mode is SupplyMode.GRID

    # Mains dead while the meters still see current: on battery.
    harness.go_inverter()
    assert harness.module.mode is SupplyMode.INVERTER
    assert "still see current" in harness.module.mode_reason

    # And the threshold is the firmware's own deadband, not a number invented
    # here -- below it the device itself publishes exactly 0.0.
    harness.db.publish("grid_voltage", GRID_LIVE_V - 0.1)
    assert harness.module.mode is SupplyMode.INVERTER
    harness.db.publish("grid_voltage", GRID_LIVE_V + 0.1)
    assert harness.module.mode is SupplyMode.GRID


def test_dark_house_is_outage_not_inverter() -> None:
    """No mains and nothing drawing is an outage, and has nothing to say.

    Distinguished from inverter mode because there is no battery to budget and
    no load to shed. A module that called this "inverter" would offer a runtime
    for a house that is not running on anything.
    """
    harness = Harness()
    harness.go_dark()
    assert harness.module.mode is SupplyMode.OUTAGE
    assert harness.module.house_power().value is None
    assert harness.module.battery_runtime().confidence is Confidence.UNKNOWN
    assert harness.module.shed_plan() == []


def test_unavailable_grid_sense_is_unknown_not_a_guess() -> None:
    """With no mains-side sense the hub does not know, and says so.

    Silence beats a wrong number: a hub that assumed "grid" here would keep
    reporting the meters' modified-sine voltage as measured, and a hub that
    assumed "inverter" would tell a customer on perfectly good mains that their
    battery was running down.
    """
    harness = Harness()
    harness.db.publish("grid_voltage", UNAVAILABLE)
    assert harness.module.mode is SupplyMode.UNKNOWN
    assert harness.module.confidence is Confidence.UNKNOWN
    assert harness.module.estimating is False
    assert harness.module.battery_runtime().value is None
    assert harness.module.house_energy_kwh().value is None


def test_zero_volts_is_a_measurement_not_an_unknown() -> None:
    """The mains sense reads a true 0.0 V, and that reading is MEASURED.

    This is the one place where zero must not be softened into "unknown". The
    sense circuit is powered, working, and correctly reporting that KSEB has
    nothing on the wire -- and it is the only evidence the inverter inference
    rests on. It is kept out of :meth:`EnergyModule.readings` for that reason:
    it is evidence about the supply, not a figure about consumption, and it
    would otherwise have to be relabelled as an estimate to satisfy a rule
    about derived values.
    """
    harness = Harness()
    harness.go_inverter()
    grid = harness.module.grid_voltage()
    assert grid.value == 0.0
    assert grid.confidence is Confidence.MEASURED
    assert "grid_voltage" not in harness.module.readings()
    assert harness.module.snapshot()["grid_voltage_v"] == 0.0


def test_mode_returns_to_grid_without_a_restart() -> None:
    """When mains comes back the readings are measured again, not latched.

    A hub that needed a restart to start trusting its meters again would spend
    the rest of the evening estimating after every KSEB blink.
    """
    harness = Harness()
    harness.go_inverter()
    assert harness.module.confidence is Confidence.ESTIMATED
    harness.advance(600.0)
    harness.go_grid(main_w=110.0)

    assert harness.module.mode is SupplyMode.GRID
    house = harness.module.house_power()
    assert house.confidence is Confidence.MEASURED
    assert house.value == pytest.approx(110.0)
    assert house.unit == "W"


# ----------------------------------------------------------------- estimation


def test_estimate_is_current_at_the_assumed_voltage() -> None:
    """The fallback is I x 230, stated in VA, and nothing more clever.

    Applying a power-factor guess would make the figure look like active power
    and would be inventing precision that current sensing cannot support. VA
    over-states the draw, so the runtime built on it is pessimistic -- the
    correct direction to be wrong in when somebody is deciding whether to start
    cooking.
    """
    harness = Harness()
    harness.go_inverter(main_a=2.0)
    reading = harness.module.circuit_power("db.meter_a")
    assert reading.value == pytest.approx(460.0)
    assert reading.unit == "VA"
    assert reading.confidence is Confidence.ESTIMATED

    current = harness.module.circuit_current("db.meter_a")
    assert current.value == pytest.approx(2.0)
    # Current survives a modified sine wave, but it is reported as estimated
    # alongside everything else: a table with one measured row and six
    # estimated ones is a table that gets misread.
    assert current.confidence is Confidence.ESTIMATED


def test_no_kwh_figure_while_on_battery() -> None:
    """No kWh is offered during an outage, per circuit or for the house.

    The meter cannot integrate on a waveform it cannot characterise, and the
    energy that is flowing came out of a battery KSEB billed for months ago.
    Any number here would be wrong in both directions at once.
    """
    harness = Harness()
    # Accrue some real energy on the grid first, so the refusal below is a
    # refusal rather than an empty accumulator.
    harness.db.publish("meter_a_energy", 1002.0)
    assert harness.module.house_energy_kwh().value == pytest.approx(2.0)

    harness.go_inverter()
    assert harness.module.house_energy_kwh().confidence is Confidence.UNKNOWN
    assert harness.module.energy_kwh("db.meter_b").value is None
    snapshot = harness.module.snapshot()
    assert not [key for key in snapshot["readings"] if key.endswith("energy")]

    # And it comes back, with the accrual intact, when the mains does.
    harness.go_grid()
    assert harness.module.house_energy_kwh().value == pytest.approx(2.0)


def test_unmetered_time_is_counted_not_inferred() -> None:
    """The gap has a measured length, because a bill has to be reconciled to it.

    A missing interval whose boundaries had to be inferred from absent readings
    is a gap nobody reconciles.
    """
    harness = Harness()
    harness.go_inverter()
    harness.advance(1800.0)
    harness.go_grid()
    assert harness.module.unmetered_s == pytest.approx(1800.0, abs=20.0)


# -------------------------------------------------------------------- battery


def test_battery_runtime_falls_as_the_outage_runs() -> None:
    """Runtime is a budget being spent, and it is spent by integration.

    Nothing publishes state of charge -- a 12,000-rupee inverter has no bus at
    all -- so the figure is the configured capacity less what has been drawn
    since the cut started. Every input is an assumption, which is why the
    reading is ESTIMATED and never anything else.
    """
    harness = Harness()
    harness.go_inverter(main_a=1.5)  # 345 VA
    first = harness.module.battery_runtime()
    assert first.value is not None
    # 1200 Wh at 345 VA through an 85% inverter: about 177 minutes.
    assert first.value == pytest.approx(1200.0 / (345.0 / 0.85) * 60.0, rel=0.02)

    harness.advance(3600.0)
    later = harness.module.battery_runtime()
    assert later.value is not None
    assert later.value < first.value - 50.0, "an hour on battery cost nothing"

    remaining = harness.module.battery_remaining_wh()
    assert remaining.value == pytest.approx(1200.0 - 345.0 / 0.85, rel=0.02)
    assert remaining.confidence is Confidence.ESTIMATED
    fraction = harness.module.battery_fraction()
    assert fraction.value is not None and 0.0 < fraction.value < 1.0


def test_battery_runtime_unknown_when_capacity_unrecorded() -> None:
    """An unsurveyed battery yields UNKNOWN, never a plausible-looking number.

    Guessing a capacity would produce a runtime that looks exactly like a
    measured one and is worth nothing. The honest answer is that nobody wrote
    the battery down.
    """
    harness = Harness(battery=None)
    harness.go_inverter()
    assert harness.module.mode is SupplyMode.INVERTER
    assert harness.module.battery_runtime().confidence is Confidence.UNKNOWN
    assert harness.module.battery_remaining_wh().value is None
    # The rest of the estimation still works: not knowing the battery is not a
    # reason to stop telling the customer what is drawing.
    assert harness.module.house_power().value is not None
    assert harness.module.shed_plan()


def test_a_second_cut_does_not_assume_a_full_battery() -> None:
    """Kerala cuts arrive in pairs; the battery does not refill in five minutes.

    A hub that reset to "full" between them would promise ninety minutes to
    somebody who had twenty.
    """
    harness = Harness()
    harness.go_inverter(main_a=1.5)
    harness.advance(1800.0)
    drawn_first = harness.module.battery_remaining_wh().value
    assert drawn_first is not None and drawn_first < 1200.0

    harness.go_grid()
    harness.advance(300.0)  # five minutes of charging at 150 W: 12.5 Wh back
    harness.go_inverter(main_a=1.5)

    remaining = harness.module.battery_remaining_wh().value
    assert remaining is not None
    assert remaining < 1200.0, "the battery was treated as full again"
    assert remaining == pytest.approx(drawn_first + 12.5, rel=0.05)


# -------------------------------------------------------------- load shedding


def test_shed_ranking_puts_the_geyser_first() -> None:
    """3 kW of water heating is the first thing to go, and by a mile.

    The ranking is by how little a load is missed per watt saved, not by watts
    alone -- but the geyser is both the largest and the least missed during a
    power cut, so it heads the list whenever it is running.
    """
    harness = Harness()
    harness.run_geyser()
    harness.go_inverter(main_a=13.42, geyser_a=13.0)

    plan = harness.module.shed_plan()
    assert plan, "the geyser is running on battery and nothing was suggested"
    assert plan[0].load.name == "geyser"
    assert plan[0].rank == 1
    assert plan[0].watts.value == pytest.approx(13.0 * ASSUMED_VOLTAGE_V)
    assert plan[0].watts.confidence is Confidence.ESTIMATED

    # Measured beats nameplate: the figure is the meter_b clamp, not the 3000 W
    # the survey wrote down.
    assert plan[0].watts.value != pytest.approx(3000.0)

    kinds = [c.load.kind for c in plan]
    assert kinds.index(LoadKind.GEYSER) < kinds.index(LoadKind.FAN)
    assert kinds.index(LoadKind.SOCKET) < kinds.index(LoadKind.LIGHT)


def test_pooja_lamp_never_appears_in_shed_ranking() -> None:
    """Not at any position, under any load, ever.

    ``rules.py`` refuses to automate a shrine lamp; this module refuses even to
    recommend switching one off. Five watts of LED buys nobody any runtime
    worth having, and a shrine going dark because software suggested it is a
    different kind of harm from a warm bathroom.
    """
    harness = Harness()
    harness.go_inverter()
    plan = harness.module.shed_plan()
    assert plan
    assert all(c.load.name != "pooja_lamp" for c in plan)
    assert all(c.load.kind is not LoadKind.POOJA_LAMP for c in plan)


def test_essential_load_never_recommended() -> None:
    """A load the customer declared essential is not the hub's to question."""
    harness = Harness()
    harness.go_inverter()
    plan = harness.module.shed_plan()
    assert all(c.load.name != "oxygen_concentrator" for c in plan)
    # Not because it is small -- it is 350 W, bigger than everything else here.
    assert any(c.watts.value is not None and c.watts.value < 350.0 for c in plan)


def test_load_that_is_already_off_is_not_recommended() -> None:
    """Telling somebody to switch off a load that is off wastes their attention.

    During an outage the customer reads perhaps two lines. Spending one of them
    on a geyser that is not running is how the screen loses its credibility.
    """
    harness = Harness()
    harness.go_inverter()  # geyser relay is off and meter_b reads 0 A
    plan = harness.module.shed_plan()
    assert all(c.load.name != "geyser" for c in plan)
    assert all(c.load.name != "ac_bed1" for c in plan)
    assert [c.load.name for c in plan][:1] == ["socket_living"]


def test_shed_plan_reports_minutes_gained() -> None:
    """Each suggestion says what it buys, alone and cumulatively.

    "Switch off the geyser" is advice. "Switch off the geyser and you go from
    nineteen minutes to three hours" is a decision somebody can make.
    """
    harness = Harness()
    harness.run_geyser()
    harness.go_inverter(main_a=13.42, geyser_a=13.0)

    before = harness.module.battery_runtime().value
    plan = harness.module.shed_plan()
    top = plan[0]
    assert before is not None and top.minutes_gained is not None
    assert top.minutes_gained > 60.0
    assert top.runtime_after_min is not None
    assert top.runtime_after_min > before
    # Both facts, in one line: the load is over the inverter's rating *and*
    # here is what switching it off buys.
    assert "minutes" in top.reason
    assert "trip" in top.reason

    payload = top.as_dict()
    assert payload["rank"] == 1
    assert payload["watts_confidence"] == "estimated"
    # Nothing in this payload is going to happen unless a person makes it.
    assert payload["advisory_only"] is True
    assert payload["switch_entity"] == "db.relay1"


def test_overload_is_called_out_separately_from_a_flat_battery() -> None:
    """An 800 W inverter does not carry a 3 kW geyser at all.

    It trips in seconds with charge still in the cells, which is a different
    and more urgent problem than running the battery down -- and a runtime
    figure alone would quietly imply the customer had nineteen minutes.
    """
    harness = Harness()
    harness.run_geyser()
    harness.go_inverter(main_a=13.42, geyser_a=13.0)

    assert harness.module.overloaded is True
    assert harness.module.snapshot()["overloaded"] is True
    assert "trip" in harness.module.shed_plan()[0].reason

    # Shed the geyser and the inverter is inside its rating again.
    harness.db.publish("meter_b_current", 0.0)
    harness.db.publish("meter_a_current", 0.42)
    assert harness.module.overloaded is False


# ------------------------------------------------------------- attribution


def test_attribution_leaves_the_remainder_visible() -> None:
    """What the incomer sees and no sub-meter claims is reported, not hidden.

    A fridge on an unmetered spur is exactly the load a customer would notice
    missing from a breakdown, and silently assigning it to the nearest circuit
    would be a confidently wrong answer to "where is my money going".
    """
    harness = Harness()
    # 95 W at the incomer, 72 W of it through the living-room module.
    attribution = harness.module.attribution()
    assert attribution["sw_living.meter"].value == pytest.approx(72.0)
    assert attribution["unattributed"].value == pytest.approx(23.0)
    # A floored difference between two chips sampling at different instants is
    # a derived quantity however good its inputs were.
    assert attribution["unattributed"].confidence is Confidence.ESTIMATED
    assert "db.meter_a" not in attribution  # the main is the total, not a part


def test_cost_attribution_is_a_share_of_the_whole_bill() -> None:
    """There is no per-circuit rate under a telescopic tariff.

    The price of a unit depends on how many units the *house* used this cycle,
    so the geyser's "rate" changes when the AC runs. The only defensible split
    is proportional, against the one bill the household will actually receive.
    """
    harness = Harness()
    harness.db.publish("meter_b_energy", 300.0)
    harness.sw.publish("meter_energy", 120.0)
    # 30 units through the geyser circuit, 10 through the living-room module.
    harness.db.publish("meter_b_energy", 330.0)
    harness.sw.publish("meter_energy", 130.0)
    harness.db.publish("meter_a_energy", 1050.0)

    cost = harness.module.cost_attribution()
    assert cost["units"] == pytest.approx(50.0)
    assert cost["energy_charge_inr"] > 0.0
    assert cost["circuits"]["db.meter_b"]["share"] == pytest.approx(0.75)
    assert cost["circuits"]["sw_living.meter"]["share"] == pytest.approx(0.25)
    # Rupees, quantised to paise the way a bill is printed.
    assert cost["circuits"]["db.meter_b"]["rupees"] == pytest.approx(
        cost["energy_charge_inr"] * 0.75, abs=0.01
    )
    # The bill is missing its Grade C components, so it is an estimate and the
    # disclosure travels with it rather than being left to the caller.
    assert cost["confidence"] == Confidence.ESTIMATED.value
    assert "fixed charge" in cost["disclosure"]


def test_cost_attribution_defers_to_the_tariff_module() -> None:
    """One number for "units this cycle", owned by the module that bills them.

    Two modules keeping separate running totals is two modules that will
    eventually disagree in front of a customer.
    """
    harness = Harness()
    tariff = TariffModule(energy_entity="db.meter_a_energy", tick_s=0.0)
    harness.agent.register("tariff", tariff)
    harness.db.publish("meter_a_energy", 1040.0)

    assert tariff.units_so_far == pytest.approx(40.0)
    assert harness.module.cost_attribution()["units"] == pytest.approx(40.0)


# ------------------------------------------------------------------ alerting


def test_inverter_alert_is_informational_and_carries_the_estimate() -> None:
    """Announced in the app, never pushed.

    A person standing in a house whose mains has just failed does not need a
    notification telling them so, and the two-per-month cap on non-critical
    pushes exists to protect the alerts that really do have to interrupt
    somebody. The live runtime belongs on the local WebSocket, which no push
    could keep up with anyway.
    """
    harness = Harness()
    harness.go_inverter()
    alerts = harness.alerts(INVERTER_MODE_ALERT)
    assert len(alerts) == 1
    assert alerts[0]["tier"] == AlertTier.INFORMATIONAL.value
    assert alerts[0]["confidence"] == Confidence.ESTIMATED.value
    assert "estimated" in alerts[0]["message"].lower()
    assert alerts[0]["runtime_min"] is not None
    assert alerts[0]["shed"]

    # One per episode, however many state pushes arrive.
    harness.go_inverter()
    harness.advance(120.0)
    assert len(harness.alerts(INVERTER_MODE_ALERT)) == 1


def test_battery_low_warns_once_with_something_to_do_about_it() -> None:
    """The warning names the load worth switching off, not just the number."""
    harness = Harness()
    harness.go_inverter(main_a=3.0)  # 690 VA: about 88 minutes of battery
    harness.advance(4800.0)

    alerts = harness.alerts(BATTERY_LOW_ALERT)
    assert len(alerts) == 1
    assert alerts[0]["tier"] == AlertTier.INFORMATIONAL.value
    assert alerts[0]["runtime_min"] <= harness.module.low_runtime_min
    assert alerts[0]["shed"]

    harness.advance(600.0)
    assert len(harness.alerts(BATTERY_LOW_ALERT)) == 1


def test_inverter_episode_is_logged_with_both_ends() -> None:
    """The gap is opened and closed deliberately, in the store, with a duration."""
    harness = Harness()
    harness.go_inverter()
    harness.advance(1800.0)
    harness.go_grid()

    assert harness.store is not None
    started = harness.store.events("energy.inverter_started")
    ended = harness.store.events("energy.inverter_ended")
    assert len(started) == 1 and len(ended) == 1
    assert ended[0]["duration_s"] == pytest.approx(1800.0, abs=20.0)
    assert ended[0]["battery_wh_drawn"] > 0.0

    assert len(harness.module.episodes) == 1
    episode = harness.module.episodes[0]
    assert episode["started_at"] is not None and episode["ended_at"] is not None
    assert episode["duration_s"] == pytest.approx(1800.0, abs=20.0)

    # Estimated watts are recorded under their own series name, so an estimate
    # can never be averaged in with a measurement.
    names = harness.store.series_names()
    assert "energy.house_power" in names
    assert "energy.house_power_estimated" in names


# ------------------------------------------------------------- the boundary


def test_energy_module_never_actuates() -> None:
    """No actuation path exists in this module, and the source proves it.

    Load shedding is a ranking handed to a person. The socket at the top of the
    list can have an immersion rod or a CPAP machine in it -- which is exactly
    why ``rules.py`` refuses to automate sockets -- and during an outage the
    customer is standing in their own house and is better placed to choose than
    the hub is.

    Checked against the AST rather than by grepping, so a comment mentioning
    ``command`` does not fail it and an obfuscated call does not pass it.
    """
    tree = ast.parse(inspect.getsource(energy_module))
    forbidden = {"command", "send_command", "switch_command", "turn_on", "turn_off"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in forbidden, f"{node.attr} at line {node.lineno}"
            # The agent's world raises deliberately; nothing here may reach for
            # it, because the hub may only read what arrives over the API.
            assert node.attr != "world", f"world access at line {node.lineno}"

    # And empirically: a full outage with everything running sends nothing.
    harness = Harness()
    harness.run_geyser()
    harness.go_inverter(main_a=13.42, geyser_a=13.0)
    harness.advance(3600.0)
    harness.go_grid()
    assert harness.db.commands == []
    assert harness.sw.commands == []


def test_module_survives_a_device_that_drops_off() -> None:
    """A dropped node reads unknown, not stale, and takes nothing down with it.

    From the hub's side a radio drop and a power loss are indistinguishable, so
    every cached value from that node becomes a guess and is blanked. The
    remaining meters carry on.
    """
    harness = Harness()
    harness.sw.drop()
    harness.module.evaluate()
    assert harness.module.mode is SupplyMode.GRID
    assert harness.module.circuit_power("sw_living.meter").value is None
    assert harness.module.house_power().value == pytest.approx(95.0)
    # The remainder now covers the whole house, because nothing else is claimed.
    assert harness.module.unattributed_power().value == pytest.approx(95.0)


# ------------------------------------------------------------ configuration


def test_circuits_are_discovered_from_the_api_entity_lists() -> None:
    """The hub's picture of the house is what the devices said they have.

    Keyed on the current sensor rather than the power sensor on purpose: power
    goes UNAVAILABLE on the inverter and current does not, so a circuit list
    built from power would shrink at exactly the moment it is needed.
    """
    module = Harness().module
    names = {circuit.name for circuit in module.circuits}
    assert names == {"db.meter_a", "db.meter_b", "sw_living.meter"}

    main = module.main
    assert main is not None and main.name == "db.meter_a"
    assert main.energy_entity == "db.meter_a_energy"
    assert main.power_entity == "db.meter_a_power"

    # An entity the device never published is not invented.
    living = module.circuit("sw_living.meter")
    assert living is not None
    assert living.current_entity == "sw_living.meter_current"


def test_from_config_reads_circuits_loads_and_battery() -> None:
    """A site config is data; nothing here is derived from a code path."""
    module = EnergyModule.from_config(
        {
            "energy": {
                "main_circuit": "db.meter_a",
                "circuits": [
                    {
                        "name": "db.meter_b",
                        "kind": "geyser",
                        "room": "bath1",
                        "switch_entity": "db.relay1",
                    }
                ],
                "loads": [
                    {
                        "name": "geyser",
                        "kind": "geyser",
                        "rated_w": 3000,
                        "circuit": "db.meter_b",
                    },
                    {"name": "cpap", "kind": "socket", "rated_w": 40, "essential": True},
                ],
                "battery": {
                    "usable_wh": 1200,
                    "efficiency": 0.85,
                    "max_output_w": 800,
                },
                "low_runtime_min": 20,
            }
        }
    )
    assert [c.name for c in module.circuits] == ["db.meter_b"]
    assert module.circuits[0].kind is LoadKind.GEYSER
    assert module.circuits[0].current_entity == "db.meter_b_current"
    assert module.circuits[0].energy_entity == "db.meter_b_energy"
    assert [load.name for load in module.loads] == ["geyser", "cpap"]
    assert module.loads[1].essential is True
    assert module.battery.budget_wh == pytest.approx(1200.0)
    assert module.low_runtime_min == 20.0


def test_unconfigured_install_still_ranks_its_circuits() -> None:
    """No load inventory is not a reason to show an empty screen in an outage."""
    harness = Harness(loads=())
    harness.go_inverter()
    plan = harness.module.shed_plan()
    assert [c.load.name for c in plan] == ["sw_living.meter"]
    assert plan[0].watts.value == pytest.approx(0.31 * ASSUMED_VOLTAGE_V)


def test_module_without_an_agent_does_nothing_rather_than_raising() -> None:
    """Constructed but unregistered, it is inert. A half-attached hub is a
    supported state during startup, not an exception."""
    module = EnergyModule()
    module.start()
    module.tick()
    module.stop()
    assert module.mode is SupplyMode.UNKNOWN
    assert module.house_power().value is None
    assert module.readings()["house_power"].confidence is Confidence.UNKNOWN
