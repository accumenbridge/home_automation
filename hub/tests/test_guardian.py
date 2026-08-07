"""Tests for the vacant-house duties.

The five that carry the product are named for what they protect rather than for
the method they call:

* :func:`test_humidity_above_75_starts_a_dry_cycle` -- the response to
  ``vacant_house_humidity_spike``, which proves a shut house crosses the mould
  line on its own before lunchtime on the first day.
* :func:`test_leak_shuts_the_main_and_never_reopens_itself` -- the one duty here
  measured in seconds, and the one that must never undo itself.
* :func:`test_pump_exercise_alerts_when_the_pump_does_not_start` -- the exercise
  is worth less than what it finds out.
* :func:`test_occupancy_simulation_replays_history_not_a_timer` -- a metronome
  advertises an empty house more clearly than a dark window does.
* :func:`test_occupancy_simulation_refuses_a_socket` -- the refusal is shared
  with the rule engine rather than restated, so it cannot drift.

The clock is the simulator's, so a weekly duty is tested by advancing a week and
a monthly one by advancing a month; the store is the real one, because the
occupancy pattern is read back out of its hourly rollup and a fake store would
be testing the fake.
"""

from __future__ import annotations

import ast
import pathlib
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import pytest

from veyviz_agent.climate import ACCommand
from veyviz_agent.guardian import (
    BATTERY_ALERT,
    DAMP_ALERT,
    DRY_MAX_INEFFECTIVE,
    DryZone,
    GuardianConfigurationError,
    GuardianModule,
    LEAK_ALERT,
    LeakSensor,
    OCCUPANCY_SERIES,
    OccupancyPattern,
    PUMP_ALERT,
    RECORD_ALERT,
    SimulatedChannel,
    VISIT_ALERT,
    _is_unknown,
    _leaks_from,
    _number,
    _truthy,
)
from veyviz_agent.rules import LoadKind
from veyviz_agent.store import Store
from veyviz_agent.types import Alert, AlertTier, Confidence, HouseMode, RoomState

# The hub may not import the simulator; a test may, and here it must -- both the
# UNAVAILABLE an unread entity produces and the clock a duty is scheduled on
# have to be the real ones.
from sim.clock import VirtualClock
from sim.esphome_api import UNAVAILABLE

IST = timezone(timedelta(hours=5, minutes=30), name="IST")
#: A Friday morning in the middle of the south-west monsoon.
MORNING = datetime(2025, 6, 20, 6, 0, tzinfo=IST)

GUARDIAN_PY = (
    pathlib.Path(__file__).resolve().parents[1] / "veyviz_agent" / "guardian.py"
)


# ------------------------------------------------------------------- fixtures


class FakeAgent:
    """Stands in for :class:`~veyviz_agent.agent.VeyvizAgent`.

    Exposes only what a module is allowed to use: ``state_of``, ``command``,
    ``raise_alert``, ``every``, ``clock``, ``store``, ``entities`` and
    ``modules``. No world, no clients.
    """

    def __init__(
        self,
        clock: VirtualClock,
        states: Optional[Dict[str, Any]] = None,
        store: Optional[Store] = None,
        entities: Optional[Dict[str, str]] = None,
    ) -> None:
        self.clock = clock
        self.site = "kochi"
        self.states: Dict[str, Any] = dict(states or {})
        self.store = store
        self.entities: Dict[str, str] = dict(entities or {})
        self.config: Dict[str, Any] = {}
        self.modules: Dict[str, Any] = {}
        self.commands: List[Tuple[str, Dict[str, Any]]] = []
        self.raised: List[Alert] = []

    def state_of(self, key: str) -> Any:
        return self.states.get(key, UNAVAILABLE)

    def command(self, key: str, **command: Any) -> None:
        self.commands.append((key, command))
        # The device would publish the new state back; doing it here keeps the
        # occupancy sampler honest about what it is reading.
        if "state" in command:
            self.states[key] = bool(command["state"])

    def every(self, period: float, callback: Any, *, name: str = "") -> Any:
        return self.clock.every(period, callback, name=name)

    def register(self, name: str, module: Any) -> Any:
        self.modules[name] = module
        module.agent = self
        return module

    def raise_alert(self, alert: Alert) -> Dict[str, Any]:
        if alert.at is None:
            alert.at = self.clock.now
        self.raised.append(alert)
        return alert.as_dict()

    def push(self, key: str, value: Any) -> None:
        """Deliver a state update the way the real agent fans one out."""
        self.states[key] = value
        for module in list(self.modules.values()):
            handler = getattr(module, "on_state", None)
            if handler is not None:
                handler(key, value)

    def alerts_of(self, alert_type: str) -> List[Alert]:
        return [a for a in self.raised if a.type == alert_type]

    def commands_to(self, key: str) -> List[Dict[str, Any]]:
        return [payload for target, payload in self.commands if target == key]


class FakeClimate:
    """The two things Guardian needs from the climate module."""

    def __init__(self, *units: str) -> None:
        self.units: Dict[str, Any] = {unit: object() for unit in units}
        self.sent: List[Tuple[str, ACCommand, str]] = []
        self.agent: Any = None

    def command(self, unit: str, command: ACCommand, *, reason: str = "hub") -> ACCommand:
        self.sent.append((unit, command, reason))
        return command

    def dry_commands(self) -> List[ACCommand]:
        return [command for _unit, command, _reason in self.sent]


class FakeOccupancy:
    """A body count Guardian can corroborate a caretaker visit against."""

    def __init__(self, bodies: int = 0) -> None:
        self.bodies = bodies
        self.agent: Any = None
        self.rooms: Tuple[str, ...] = ("living", "kitchen")

    def body_count(self) -> int:
        return self.bodies

    def room_state(self, room: str) -> RoomState:
        return RoomState.OCCUPIED if self.bodies else RoomState.EMPTY


class FakeEnergy:
    """Just the battery half of the energy module."""

    def __init__(self, fraction: Optional[float] = None, runtime_s: float = 1800.0) -> None:
        from veyviz_agent.types import Reading

        self.agent: Any = None
        self._reading = (
            Reading.unknown()
            if fraction is None
            else Reading(value=fraction, confidence=Confidence.ESTIMATED)
        )
        self._runtime = Reading(value=runtime_s, confidence=Confidence.ESTIMATED)

    def battery_fraction(self) -> Any:
        return self._reading

    def battery_runtime(self) -> Any:
        return self._runtime

    def set(self, fraction: float) -> None:
        from veyviz_agent.types import Reading

        self._reading = Reading(value=fraction, confidence=Confidence.ESTIMATED)


class FakeCloud:
    """An outbound queue. It never sends anything, which is the point."""

    def __init__(self) -> None:
        self.agent: Any = None
        self.queued: List[Tuple[str, Dict[str, Any]]] = []

    def queue(self, kind: str, payload: Dict[str, Any]) -> None:
        self.queued.append((kind, dict(payload)))


def build(
    *,
    start: datetime = MORNING,
    states: Optional[Dict[str, Any]] = None,
    entities: Optional[Dict[str, str]] = None,
    climate: bool = True,
    **kwargs: Any,
) -> Tuple[GuardianModule, FakeAgent, VirtualClock, Store]:
    """A Guardian wired to a fake agent, a real store and a virtual clock."""
    clock = VirtualClock(start=start)
    store = Store()
    agent = FakeAgent(clock, states=states, store=store, entities=entities)
    if climate:
        agent.register("climate", FakeClimate("ac_bed1"))
    kwargs.setdefault(
        "dry_zones",
        [DryZone(room="bed1", humidity_entity="presence_bed1.humidity", unit="ac_bed1")],
    )
    kwargs.setdefault("tick_s", 0.0)
    guardian = GuardianModule(**kwargs)
    agent.register("guardian", guardian)
    return guardian, agent, clock, store


def tap(agent: FakeAgent, uid: str, reads: float) -> None:
    """Present a fob the way the gate node publishes one: UID, then counter."""
    agent.push("gate.last_tag", uid)
    agent.push("gate.tag_reads_today", float(reads))


def vacant(guardian: GuardianModule) -> GuardianModule:
    guardian.note_house_mode(HouseMode.VACANT)
    return guardian


# ------------------------------------------------------------ state coercion


def test_unavailable_is_never_a_reading() -> None:
    """Rule 5, at the only place the hub is allowed to look at the sentinel."""
    assert _number(UNAVAILABLE) is None
    assert _truthy(UNAVAILABLE) is False
    assert _number(float("nan")) is None
    assert _number(True) is None  # a bool is not a humidity
    assert _number(78.5) == pytest.approx(78.5)
    assert _truthy("wet") is True
    # A hold the hub cannot read is absent, not false -- which is why it blocks.
    assert _is_unknown(UNAVAILABLE) is True
    assert _is_unknown(False) is False


# --------------------------------------------------------------- dry cycles


def test_humidity_above_75_starts_a_dry_cycle() -> None:
    """The response to ``vacant_house_humidity_spike``.

    The scenario establishes that a shut monsoon house crosses 75 % RH on its
    own, from the sensor the hub actually reads, with nothing switched anywhere.
    This is what Phase 3 does about it.
    """
    guardian, agent, _clock, _store = build()
    guardian.start()
    vacant(guardian)

    agent.push("presence_bed1.humidity", 78.4)

    climate = agent.modules["climate"]
    assert len(climate.sent) == 1
    unit, command, reason = climate.sent[0]
    assert unit == "ac_bed1"
    assert command.power is True
    assert command.mode == "dry"
    assert reason == "guardian_dry"
    assert guardian.drying == ("bed1",)


def test_dry_cycle_does_not_run_in_an_occupied_house() -> None:
    """A family at home runs their own air conditioner.

    Guardian is a set of duties for a house nobody is in. A hub that started a
    dry cycle over somebody's head would be arguing with the person holding the
    remote, and losing.
    """
    guardian, agent, _clock, _store = build()
    guardian.start()
    guardian.note_house_mode(HouseMode.HOME_AWAKE)

    agent.push("presence_bed1.humidity", 88.0)

    assert agent.modules["climate"].sent == []
    assert guardian.drying == ()


def test_dry_cycle_ignores_an_unavailable_sensor() -> None:
    """Silence beats a wrong number: no reading is not a low reading."""
    guardian, agent, _clock, _store = build()
    guardian.start()
    vacant(guardian)

    agent.push("presence_bed1.humidity", UNAVAILABLE)

    assert agent.modules["climate"].sent == []


def test_dry_cycle_stops_when_the_air_is_dry_again() -> None:
    guardian, agent, _clock, _store = build()
    guardian.start()
    vacant(guardian)
    agent.push("presence_bed1.humidity", 80.0)

    agent.push("presence_bed1.humidity", 63.0)

    climate = agent.modules["climate"]
    assert [command.power for command in climate.dry_commands()] == [True, False]
    cycle = guardian.cycle("bed1")
    assert cycle is not None and not cycle.running
    assert cycle.end_rh == pytest.approx(63.0)
    assert "dry again" in cycle.why


def test_dry_cycle_stops_after_its_hour_even_if_the_air_is_still_wet() -> None:
    """An unbounded cycle on an empty house has no way to stop itself."""
    guardian, agent, clock, _store = build()
    guardian.start()
    vacant(guardian)
    agent.push("presence_bed1.humidity", 80.0)

    clock.advance(3600.0)

    climate = agent.modules["climate"]
    assert [command.power for command in climate.dry_commands()] == [True, False]
    assert guardian.drying == ()


def test_a_second_cycle_waits_the_minimum_gap() -> None:
    """Air re-wets over hours. Chasing it every ten minutes short-cycles a
    compressor for three weeks with nobody there to hear it."""
    guardian, agent, clock, _store = build()
    guardian.start()
    vacant(guardian)
    agent.push("presence_bed1.humidity", 80.0)
    clock.advance(3600.0)  # the cycle ends on its deadline
    climate = agent.modules["climate"]
    assert len(climate.sent) == 2

    clock.advance(600.0)
    agent.push("presence_bed1.humidity", 84.0)
    assert len(climate.sent) == 2  # refused: inside the gap

    clock.advance(6 * 3600.0)
    agent.push("presence_bed1.humidity", 84.0)
    assert len(climate.sent) == 3
    assert climate.sent[-1][1].power is True


def test_persistent_damp_alerts_when_the_cycles_do_nothing() -> None:
    """The promise has stopped being kept, which is a SAFETY matter.

    Every command verified, the compressor drawing current, and the room still
    at 88 % because the unit is low on gas. Nothing else in the house would ever
    notice; the family find out in October when they open a wardrobe.
    """
    guardian, agent, clock, _store = build()
    guardian.start()
    vacant(guardian)

    for _ in range(DRY_MAX_INEFFECTIVE):
        agent.push("presence_bed1.humidity", 88.0)
        clock.advance(3600.0)  # the hour runs out with the RH unmoved
        clock.advance(6 * 3600.0)  # and the gap passes

    alerts = agent.alerts_of(DAMP_ALERT)
    assert len(alerts) == 1
    assert alerts[0].tier is AlertTier.SAFETY
    assert alerts[0].room == "bed1"
    assert alerts[0].detail["cycles"] == DRY_MAX_INEFFECTIVE


def test_a_cycle_that_works_clears_the_count() -> None:
    guardian, agent, clock, _store = build()
    guardian.start()
    vacant(guardian)

    agent.push("presence_bed1.humidity", 88.0)
    clock.advance(3600.0)
    assert guardian._ineffective["bed1"] == 1

    clock.advance(6 * 3600.0)
    agent.push("presence_bed1.humidity", 88.0)
    agent.push("presence_bed1.humidity", 62.0)  # the AC pulled it down
    assert guardian._ineffective["bed1"] == 0
    assert agent.alerts_of(DAMP_ALERT) == []


def test_a_dry_cycle_needs_a_climate_module_and_says_so() -> None:
    """Guardian does not speak infrared, and does not pretend to."""
    guardian, agent, _clock, store = build(climate=False)
    guardian.start()
    vacant(guardian)

    agent.push("presence_bed1.humidity", 90.0)

    assert guardian.drying == ()
    kinds = [event["kind"] for event in store.events()]
    assert "guardian.dry_cycle_unavailable" in kinds


def test_a_dry_cycle_for_a_unit_climate_has_never_heard_of_is_refused() -> None:
    """A zone naming a unit that is not commissioned is a configuration fault,
    and it is recorded as one rather than swallowed."""
    guardian, agent, _clock, store = build(
        dry_zones=[
            DryZone(room="bed2", humidity_entity="presence_bed2.humidity", unit="ac_bed2")
        ]
    )
    guardian.start()
    vacant(guardian)

    agent.push("presence_bed2.humidity", 90.0)

    assert agent.modules["climate"].sent == []
    skipped = store.events("guardian.dry_cycle_unavailable")
    assert skipped and "does not know this unit" in skipped[0]["why"]


def test_dry_zone_refuses_a_stop_above_its_start() -> None:
    with pytest.raises(GuardianConfigurationError):
        DryZone(
            room="bed1",
            humidity_entity="presence_bed1.humidity",
            unit="ac_bed1",
            start_rh=70.0,
            stop_rh=75.0,
        )


# --------------------------------------------------------------------- leaks


def test_leak_shuts_the_main_and_never_reopens_itself() -> None:
    """The latch is the feature.

    A leak detector is dry again within the hour of the water being switched
    off, which says nothing whatever about whether the hose was replaced. A
    valve that reopened on that evidence would put the house back exactly where
    it started, unattended, with the customer believing they were protected.
    """
    guardian, agent, clock, _store = build(
        leak_sensors=[LeakSensor(name="under_sink", entity="sw_living.leak1", room="kitchen")],
        main_valve_entity="db.main_valve",
    )
    guardian.start()
    vacant(guardian)

    agent.push("sw_living.leak1", True)

    assert agent.commands_to("db.main_valve") == [{"state": False}]
    assert guardian.main_shut is True
    alerts = agent.alerts_of(LEAK_ALERT)
    assert len(alerts) == 1
    assert alerts[0].tier is AlertTier.SAFETY
    assert alerts[0].room == "kitchen"

    # The sensor dries out. Nothing happens, for hours.
    agent.push("sw_living.leak1", False)
    clock.advance(6 * 3600.0)
    assert agent.commands_to("db.main_valve") == [{"state": False}]
    assert guardian.main_shut is True

    # Only a person reopens it.
    assert guardian.reopen_main(who="achan") is True
    assert agent.commands_to("db.main_valve")[-1] == {"state": True}
    assert guardian.main_shut is False


def test_leak_response_runs_in_an_occupied_house() -> None:
    """Water is water. Every other duty here is gated on an empty house; this
    one must not be, or the guard is off every time somebody could be hurt."""
    guardian, agent, _clock, _store = build(
        leak_sensors=[LeakSensor(name="utility_floor", entity="utility.leak")],
        main_valve_entity="db.main_valve",
    )
    guardian.start()
    guardian.note_house_mode(HouseMode.HOME_AWAKE)

    agent.push("utility.leak", True)

    assert guardian.main_shut is True
    assert len(agent.alerts_of(LEAK_ALERT)) == 1


def test_only_the_wet_edge_alerts() -> None:
    """A sensor that stays wet is one leak, not one leak every push."""
    guardian, agent, _clock, _store = build(
        leak_sensors=[LeakSensor(name="under_sink", entity="sw_living.leak1")],
        main_valve_entity="db.main_valve",
    )
    guardian.start()
    vacant(guardian)

    agent.push("sw_living.leak1", True)
    agent.push("sw_living.leak1", True)

    assert len(agent.alerts_of(LEAK_ALERT)) == 1


def test_a_leak_with_no_valve_fitted_still_tells_somebody() -> None:
    guardian, agent, _clock, _store = build(
        leak_sensors=[LeakSensor(name="under_sink", entity="sw_living.leak1")],
    )
    guardian.start()
    vacant(guardian)

    agent.push("sw_living.leak1", True)

    alerts = agent.alerts_of(LEAK_ALERT)
    assert len(alerts) == 1
    assert alerts[0].detail["main_shut"] is False
    assert "no motorised valve" in alerts[0].message


# ---------------------------------------------------------------------- pump


def _pump_kwargs() -> Dict[str, Any]:
    return {
        "pump_entity": "utility.pump",
        "pump_running_entity": "utility.pump_running",
        "pump_lockout_entity": "utility.pump_lockout",
        "tank_full_entity": "utility.tank_full",
    }


def test_pump_exercise_runs_and_then_stops() -> None:
    guardian, agent, clock, _store = build(
        states={
            "utility.pump_running": False,
            "utility.pump_lockout": False,
            "utility.tank_full": False,
        },
        **_pump_kwargs(),
    )
    guardian.start()
    vacant(guardian)

    assert guardian.exercise_pump() is True
    assert agent.commands_to("utility.pump") == [{"state": True}]

    agent.states["utility.pump_running"] = True
    clock.advance(30.0)

    assert agent.commands_to("utility.pump") == [{"state": True}, {"state": False}]
    assert agent.alerts_of(PUMP_ALERT) == []


def test_pump_exercise_alerts_when_the_pump_does_not_start() -> None:
    """The exercise is worth less than what it finds out.

    Nobody is in the house to notice that the pump stopped working, and nobody
    will be until they arrive to no water. The aux contact is the only witness.
    """
    guardian, agent, clock, _store = build(
        states={
            "utility.pump_running": False,
            "utility.pump_lockout": False,
            "utility.tank_full": False,
        },
        **_pump_kwargs(),
    )
    guardian.start()
    vacant(guardian)

    guardian.exercise_pump()
    clock.advance(30.0)

    alerts = agent.alerts_of(PUMP_ALERT)
    assert len(alerts) == 1
    assert alerts[0].tier is AlertTier.SAFETY
    # And it was still switched off afterwards.
    assert agent.commands_to("utility.pump")[-1] == {"state": False}


def test_pump_exercise_defers_to_the_node_interlock() -> None:
    """A contactor held open by the node's own dry-run interlock is the
    interlock working, not the pump failing."""
    guardian, agent, clock, store = build(
        states={
            "utility.pump_running": False,
            "utility.pump_lockout": True,
            "utility.tank_full": False,
        },
        **_pump_kwargs(),
    )
    guardian.start()
    vacant(guardian)

    assert guardian.exercise_pump() is False
    clock.advance(60.0)

    assert agent.commands_to("utility.pump") == []
    assert agent.alerts_of(PUMP_ALERT) == []
    skipped = [e for e in store.events("guardian.pump_exercise_skipped")]
    assert skipped and "interlock" in skipped[0]["why"]


def test_pump_exercise_refuses_while_the_main_is_shut() -> None:
    guardian, agent, _clock, _store = build(
        leak_sensors=[LeakSensor(name="utility_floor", entity="utility.leak")],
        main_valve_entity="db.main_valve",
        states={"utility.pump_running": False, "utility.tank_full": False},
        **_pump_kwargs(),
    )
    guardian.start()
    vacant(guardian)
    agent.push("utility.leak", True)

    assert guardian.exercise_pump() is False
    assert agent.commands_to("utility.pump") == []


def test_pump_exercise_refuses_in_an_occupied_house() -> None:
    guardian, agent, _clock, _store = build(
        states={"utility.pump_running": False, "utility.tank_full": False},
        **_pump_kwargs(),
    )
    guardian.start()
    guardian.note_house_mode(HouseMode.HOME_AWAKE)

    assert guardian.exercise_pump() is False


def test_the_exercise_is_weekly_and_survives_a_reboot() -> None:
    """A hub that restarted on Thursday must not push the week out to next
    Thursday, and must not run three exercises in an afternoon either."""
    kwargs = _pump_kwargs()
    guardian, agent, clock, store = build(
        states={
            "utility.pump_running": True,
            "utility.pump_lockout": False,
            "utility.tank_full": False,
        },
        **kwargs,
    )
    guardian.start()
    vacant(guardian)

    clock.advance(7 * 86400.0 + 60.0)
    assert len(agent.commands_to("utility.pump")) == 2  # on, then off
    last = store.get_config("guardian.pump_exercise.last")
    assert isinstance(last, datetime)

    # A second Guardian on the same store, standing in for a reboot.
    guardian.stop()
    second = GuardianModule(dry_zones=[], tick_s=0.0, **kwargs)
    agent.register("guardian2", second)
    second.start()
    second.note_house_mode(HouseMode.VACANT)
    clock.advance(86400.0)
    assert len(agent.commands_to("utility.pump")) == 2  # not due yet

    clock.advance(6 * 86400.0 + 120.0)
    assert len(agent.commands_to("utility.pump")) == 4


# --------------------------------------------------------------------- flush


def test_monthly_flush_pulses_every_valve_and_closes_it() -> None:
    """The close is armed before anything opens.

    A valve whose close depended on a later decision is a valve that stays open
    when that decision does not happen, and this one is plumbed into a cistern.
    """
    guardian, agent, clock, _store = build(
        flush_entities=["utility.flush_bath1", "utility.flush_bath2"],
    )
    guardian.start()
    vacant(guardian)

    assert guardian.flush() is True
    assert agent.commands_to("utility.flush_bath1") == [{"state": True}]
    assert agent.commands_to("utility.flush_bath2") == [{"state": True}]

    clock.advance(15.0)
    assert agent.commands_to("utility.flush_bath1")[-1] == {"state": False}
    assert agent.commands_to("utility.flush_bath2")[-1] == {"state": False}


def test_flush_is_monthly_on_the_clock() -> None:
    guardian, agent, clock, _store = build(flush_entities=["utility.flush_bath1"])
    guardian.start()
    vacant(guardian)

    clock.advance(29 * 86400.0)
    assert agent.commands_to("utility.flush_bath1") == []

    clock.advance(2 * 86400.0)
    assert agent.commands_to("utility.flush_bath1") == [{"state": True}, {"state": False}]


def test_flush_refuses_in_an_occupied_house() -> None:
    """Somebody living there flushes their own toilets."""
    guardian, agent, _clock, store = build(flush_entities=["utility.flush_bath1"])
    guardian.start()
    guardian.note_house_mode(HouseMode.HOME_AWAKE)

    assert guardian.flush() is False

    assert agent.commands_to("utility.flush_bath1") == []
    assert store.events("guardian.flush_skipped")


def test_flush_refuses_while_the_main_is_shut() -> None:
    guardian, agent, _clock, _store = build(
        flush_entities=["utility.flush_bath1"],
        leak_sensors=[LeakSensor(name="bath1", entity="utility.leak")],
        main_valve_entity="db.main_valve",
    )
    guardian.start()
    vacant(guardian)
    agent.push("utility.leak", True)

    assert guardian.flush() is False
    assert agent.commands_to("utility.flush_bath1") == []


# ------------------------------------------------------- occupancy simulation

CHANNEL = "sw_living.relay1"
#: The family's evening: the living-room light on from 19:00 to 22:00, dark the
#: rest of the day. Recorded as the hub would have recorded it while they were
#: living there.
EVENING_HOURS = (19, 20, 21)


def seed_pattern(
    store: Store,
    *,
    until: datetime,
    days: int = 28,
    hours: Tuple[int, ...] = EVENING_HOURS,
    channel: str = CHANNEL,
) -> None:
    """Fill the store with a household's own switching history."""
    for day in range(1, days + 1):
        midnight = (until - timedelta(days=day)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        for hour in range(24):
            for minute in (0, 30):
                at = midnight + timedelta(hours=hour, minutes=minute)
                store.record(
                    OCCUPANCY_SERIES,
                    1.0 if hour in hours else 0.0,
                    at,
                    channel=channel,
                )


def test_occupancy_simulation_replays_history_not_a_timer() -> None:
    """The whole point of the feature.

    A mechanical timer switching at 19:00:00 every night announces an empty
    house more clearly than a dark window does. What is replayed here is the
    household's own evening: the right hours, drawn from their own history, at a
    different minute every night.
    """
    pattern = OccupancyPattern(window_days=35, min_days=3, jitter_s=600.0, seed="kochi")
    guardian, _agent, clock, store = build(
        simulated=[SimulatedChannel(target=CHANNEL, room="living", kind=LoadKind.LIGHT)],
        pattern=pattern,
    )
    seed_pattern(store, until=clock.now)
    pattern.learn(store, CHANNEL, clock.now)

    starts: List[Tuple[int, int]] = []
    for day in range(7):
        day_start = (clock.now + timedelta(days=day)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        intervals = pattern.plan(CHANNEL, day_start, day_start + timedelta(days=1))
        assert intervals, "a learned evening must produce a plan"
        for opens, closes in intervals:
            # Nothing at 03:00, because the family were never up at 03:00.
            assert 18 <= opens.hour <= 22, opens
            assert closes > opens
        starts.append((intervals[0].__getitem__(0).hour, intervals[0][0].minute))

    # The signature of a timer is that this set has one element.
    assert len({minute for _hour, minute in starts}) >= 3, starts


def test_a_replayed_evening_is_switched_on_the_clock() -> None:
    """The plan is not a document: it reaches the relay."""
    pattern = OccupancyPattern(window_days=35, min_days=3, jitter_s=600.0, seed="kochi")
    guardian, agent, clock, store = build(
        simulated=[SimulatedChannel(target=CHANNEL, room="living", kind=LoadKind.LIGHT)],
        pattern=pattern,
    )
    seed_pattern(store, until=clock.now)
    guardian.start()
    vacant(guardian)

    clock.advance(24 * 3600.0)

    payloads = agent.commands_to(CHANNEL)
    assert payloads, "the evening should have been replayed"
    assert payloads[0] == {"state": True}
    assert payloads[-1] == {"state": False}


def test_occupancy_simulation_stays_dark_without_enough_history() -> None:
    """A house with no learned pattern is left dark, deliberately.

    Inventing one would produce exactly the metronome the feature exists to
    avoid, and a dark house is a better lie than an obviously mechanical one.
    """
    pattern = OccupancyPattern(window_days=35, min_days=3, seed="kochi")
    guardian, agent, clock, store = build(
        simulated=[SimulatedChannel(target=CHANNEL, room="living", kind=LoadKind.LIGHT)],
        pattern=pattern,
    )
    seed_pattern(store, until=clock.now, days=2)  # two evenings is not a pattern
    guardian.start()
    vacant(guardian)

    clock.advance(24 * 3600.0)

    assert agent.commands_to(CHANNEL) == []
    kinds = [event["kind"] for event in store.events()]
    assert "guardian.simulation_dark" in kinds


def test_occupancy_simulation_refuses_a_socket() -> None:
    """Shared with the rule engine rather than restated here.

    A socket can have an immersion rod in it. "The house looked lived in" is a
    much weaker reason to switch something than "the customer asked for it", so
    anything the engine refuses to automate is doubly refused here.
    """
    with pytest.raises(GuardianConfigurationError) as excinfo:
        SimulatedChannel(target="sw_living.relay3", kind=LoadKind.SOCKET)
    assert "immersion rod" in str(excinfo.value)

    with pytest.raises(GuardianConfigurationError):
        SimulatedChannel(target="sw_living.relay4", kind=LoadKind.POOJA_LAMP)


def test_occupancy_simulation_refuses_a_socket_from_the_site_config() -> None:
    """And the refusal is checked against the install survey, not against a
    label somebody typed twice."""
    config = {
        "loads": {
            "socket_living": {"kind": "socket", "target": "sw_living.relay3", "room": "living"},
        },
        "guardian": {"simulate": ["socket_living"]},
    }
    with pytest.raises(GuardianConfigurationError):
        GuardianModule.from_config(config)


def test_occupancy_simulation_respects_a_manual_hold() -> None:
    """A hold outlives the holiday.

    Three flips of the wall switch is the customer saying "leave this one
    alone", and a house nobody is in is the worst possible place to override it.
    """
    pattern = OccupancyPattern(window_days=35, min_days=3, seed="kochi")
    guardian, agent, clock, store = build(
        simulated=[SimulatedChannel(target=CHANNEL, room="living", kind=LoadKind.LIGHT)],
        pattern=pattern,
        entities={CHANNEL: "switch", "sw_living.hold1": "binary_sensor"},
        states={"sw_living.hold1": True},
    )
    seed_pattern(store, until=clock.now)
    guardian.start()
    vacant(guardian)

    clock.advance(24 * 3600.0)

    assert agent.commands_to(CHANNEL) == []
    kinds = [event["kind"] for event in store.events()]
    assert "guardian.simulation_held" in kinds


def test_the_pattern_does_not_learn_from_its_own_replay() -> None:
    """A pattern fed by its own output converges on a timer within a fortnight."""
    guardian, agent, clock, store = build(
        simulated=[SimulatedChannel(target=CHANNEL, room="living", kind=LoadKind.LIGHT)],
        tick_s=60.0,
    )
    agent.states[CHANNEL] = True
    vacant(guardian)
    guardian.start()

    clock.advance(600.0)
    assert store.series(OCCUPANCY_SERIES, clock.now - timedelta(hours=1)) == []

    guardian.note_house_mode(HouseMode.HOME_AWAKE)
    clock.advance(600.0)
    samples = store.series(OCCUPANCY_SERIES, clock.now - timedelta(hours=1))
    assert samples, "the family's own switching is what the pattern is made of"
    assert {value for _at, value in samples} == {1.0}


def test_an_unreadable_channel_is_not_recorded_as_off() -> None:
    guardian, agent, clock, store = build(
        simulated=[SimulatedChannel(target=CHANNEL, room="living", kind=LoadKind.LIGHT)],
        tick_s=60.0,
    )
    agent.states[CHANNEL] = UNAVAILABLE
    guardian.start()
    guardian.note_house_mode(HouseMode.HOME_AWAKE)

    clock.advance(600.0)

    assert store.series(OCCUPANCY_SERIES, clock.now - timedelta(hours=1)) == []


def test_the_pattern_leaves_an_hour_it_never_saw_alone() -> None:
    """``None`` is not zero. An hour with no history is not an hour the family
    were never up in; it is an hour nobody has watched."""
    pattern = OccupancyPattern(window_days=35, min_days=3, seed="kochi")
    _guardian, _agent, clock, store = build(pattern=pattern)
    seed_pattern(store, until=clock.now, days=28)
    pattern.learn(store, CHANNEL, clock.now)

    known = pattern.probability(CHANNEL, clock.now.replace(hour=20))
    assert known is not None and known > 0.9
    assert pattern.probability("sw_bed1.relay1", clock.now.replace(hour=20)) is None


# ------------------------------------------------------------- caretaker log


def test_a_visit_is_bracketed_by_two_taps_with_a_duration() -> None:
    """Two taps, one visit.

    An owner asking "how long was he there" is asking a question only a pair of
    taps can answer -- the radar loses him for twenty minutes in the utility
    room, which is the honest state of any real install.
    """
    guardian, agent, clock, store = build(
        tag_entity="gate.last_tag", tag_count_entity="gate.tag_reads_today"
    )
    occupancy = agent.register("presence", FakeOccupancy(bodies=0))
    guardian.start()
    vacant(guardian)

    tap(agent, "raju", 1)
    occupancy.bodies = 1
    guardian.note_presence("living", RoomState.OCCUPIED)
    clock.advance(2700.0)
    occupancy.bodies = 0
    # The same fob again: the text sensor does not change, and the counter is
    # the only thing that says a second tap happened at all.
    tap(agent, "raju", 2)

    visits = guardian.visits()
    assert len(visits) == 1
    assert visits[0].who == "raju"
    assert visits[0].duration_s == pytest.approx(2700.0)
    assert visits[0].corroborated is True
    assert agent.alerts_of(VISIT_ALERT) == []
    logged = store.events("guardian.visit")
    assert logged and logged[0]["duration_s"] == pytest.approx(2700.0)


def test_a_tap_with_nobody_behind_it_is_flagged_but_does_not_shout() -> None:
    """A fob presented from the porch is worth recording and not worth waking
    anybody for."""
    guardian, agent, clock, _store = build(
        tag_entity="gate.last_tag", tag_count_entity="gate.tag_reads_today"
    )
    agent.register("presence", FakeOccupancy(bodies=0))
    guardian.start()
    vacant(guardian)

    tap(agent, "raju", 1)
    clock.advance(600.0)
    tap(agent, "raju", 2)

    alerts = agent.alerts_of(VISIT_ALERT)
    assert len(alerts) == 1
    assert alerts[0].tier is AlertTier.INFORMATIONAL
    assert guardian.visits()[0].corroborated is False


def test_a_visit_nobody_tapped_out_of_is_closed_rather_than_left_open() -> None:
    guardian, agent, clock, _store = build(
        tag_entity="gate.last_tag",
        tag_count_entity="gate.tag_reads_today",
        tick_s=600.0,
    )
    agent.register("presence", FakeOccupancy(bodies=1))
    guardian.start()
    vacant(guardian)

    tap(agent, "raju", 1)
    clock.advance(13 * 3600.0)

    visit = guardian.visits()[0]
    assert not visit.open
    assert visit.closed_by == "no second tap"


def test_a_photo_is_queued_as_a_reference_never_uploaded() -> None:
    """Control never traverses the cloud, and neither does anything that could
    block on a monsoon 4G link."""
    guardian, agent, _clock, store = build(
        tag_entity="gate.last_tag", tag_count_entity="gate.tag_reads_today"
    )
    cloud = agent.register("cloud", FakeCloud())
    guardian.start()
    vacant(guardian)
    tap(agent, "raju", 1)

    assert guardian.attach_photo("visit-2025-06-20-0930.jpg") is True

    assert cloud.queued[0][0] == "guardian.visit_photo"
    assert cloud.queued[0][1]["reference"] == "visit-2025-06-20-0930.jpg"
    assert guardian.open_visit is not None
    assert guardian.open_visit.photos == ["visit-2025-06-20-0930.jpg"]
    assert store.events("guardian.visit_photo")


# ------------------------------------------------------------------- battery


def test_a_flat_battery_on_an_empty_house_alerts() -> None:
    guardian, agent, clock, _store = build(tick_s=60.0)
    energy = agent.register("energy", FakeEnergy(fraction=0.8))
    guardian.start()
    vacant(guardian)
    clock.advance(60.0)
    assert agent.alerts_of(BATTERY_ALERT) == []

    energy.set(0.2)
    clock.advance(120.0)

    alerts = agent.alerts_of(BATTERY_ALERT)
    assert len(alerts) == 1
    assert alerts[0].tier is AlertTier.SAFETY
    assert "fridge" in alerts[0].message


def test_a_flat_battery_in_an_occupied_house_is_not_guardians_business() -> None:
    """Somebody is standing next to it and the energy module already handles the
    outage. Guardian exists for the house nobody is in."""
    guardian, agent, clock, _store = build(tick_s=60.0)
    agent.register("energy", FakeEnergy(fraction=0.1))
    guardian.start()
    guardian.note_house_mode(HouseMode.HOME_AWAKE)

    clock.advance(120.0)

    assert agent.alerts_of(BATTERY_ALERT) == []


def test_an_unknown_battery_is_never_rendered_as_a_number() -> None:
    guardian, agent, clock, _store = build(tick_s=60.0)
    agent.register("energy", FakeEnergy(fraction=None))
    guardian.start()
    vacant(guardian)

    clock.advance(120.0)

    assert agent.alerts_of(BATTERY_ALERT) == []


# ---------------------------------------------------- monthly condition record


def test_the_condition_record_reports_the_month() -> None:
    guardian, agent, clock, store = build(
        tick_s=300.0,
        states={"presence_bed1.humidity": 82.0},
        flush_entities=["utility.flush_bath1"],
    )
    guardian.start()
    vacant(guardian)
    clock.advance(2 * 3600.0)  # ticks of humidity samples, and one whole dry cycle

    record = guardian.condition_record()

    assert record["humidity_max"]["bed1"] == pytest.approx(82.0)
    assert record["humidity_confidence"]["bed1"] == Confidence.MEASURED.value
    assert record["dry_cycles"] >= 1
    alerts = agent.alerts_of(RECORD_ALERT)
    assert len(alerts) == 1
    # Never pushed: the month it needed to interrupt somebody, a SAFETY alert
    # will already have done it.
    assert alerts[0].tier is AlertTier.INFORMATIONAL
    assert "Humidity: bed1 peaked at 82%" in alerts[0].message


def test_a_room_with_no_readings_is_unknown_not_zero() -> None:
    """Rule 5 again, in the place a customer reads."""
    guardian, agent, _clock, _store = build(tick_s=0.0)
    guardian.start()
    vacant(guardian)

    record = guardian.condition_record()

    assert record["humidity_max"]["bed1"] is None
    assert record["humidity_confidence"]["bed1"] == Confidence.UNKNOWN.value
    assert "No humidity readings at all from bed1" in agent.alerts_of(RECORD_ALERT)[0].message


# ------------------------------------------------------------------- config


def test_from_config_builds_the_whole_site() -> None:
    config = {
        "site": "kochi",
        "loads": {
            "light_living": {"kind": "light", "target": "sw_living.relay1", "room": "living"},
        },
        "guardian": {
            "dry_zones": {
                "bed1": {"humidity_entity": "presence_bed1.humidity", "unit": "ac_bed1"}
            },
            "leaks": {"under_sink": {"entity": "sw_living.leak1", "room": "kitchen"}},
            "main_valve_entity": "db.main_valve",
            "pump_entity": "utility.pump",
            "flush_entities": ["utility.flush_bath1"],
            "tag_entity": "gate.last_tag",
            "simulate": ["light_living"],
            "pattern_min_days": 3,
        },
    }
    guardian = GuardianModule.from_config(config)

    assert set(guardian.dry_zones) == {"bed1"}
    assert guardian.leak_sensors[0].room == "kitchen"
    assert guardian.simulated[0].target == "sw_living.relay1"
    assert guardian.simulated[0].kind is LoadKind.LIGHT
    assert guardian.pattern.min_days == 3


def test_from_config_refuses_an_unknown_setting() -> None:
    """A typo that fell back to a default would be a duty nobody wrote."""
    with pytest.raises(GuardianConfigurationError):
        GuardianModule.from_config({"guardian": {"main_vlave_entity": "db.main_valve"}})


def test_from_config_refuses_a_simulated_load_that_does_not_exist() -> None:
    with pytest.raises(GuardianConfigurationError):
        GuardianModule.from_config({"guardian": {"simulate": ["light_nowhere"]}})


def test_leaks_from_accepts_both_shapes() -> None:
    assert _leaks_from({"a": "x.y"})[0] == LeakSensor(name="a", entity="x.y")
    assert _leaks_from({"a": {"entity": "x.y", "room": "kitchen"}})[0].room == "kitchen"
    with pytest.raises(GuardianConfigurationError):
        _leaks_from({"a": {"entity": "x.y", "romm": "kitchen"}})
    with pytest.raises(GuardianConfigurationError):
        _leaks_from({"a": 3})


def test_two_dry_zones_in_one_room_are_refused() -> None:
    zone = DryZone(room="bed1", humidity_entity="a.b", unit="ac_bed1")
    with pytest.raises(GuardianConfigurationError):
        GuardianModule(dry_zones=[zone, zone])


# ----------------------------------------------------------------- lifecycle


def test_stop_does_not_darken_the_house() -> None:
    """The most visible thing this module could possibly do is switch every
    simulated load off at once, which is exactly what a watcher is looking for."""
    pattern = OccupancyPattern(window_days=35, min_days=3, seed="kochi")
    guardian, agent, clock, store = build(
        simulated=[SimulatedChannel(target=CHANNEL, room="living", kind=LoadKind.LIGHT)],
        pattern=pattern,
    )
    seed_pattern(store, until=clock.now)
    guardian.start()
    vacant(guardian)
    clock.advance(14 * 3600.0)  # into the replayed evening
    before = len(agent.commands_to(CHANNEL))

    guardian.stop()
    clock.advance(6 * 3600.0)

    assert len(agent.commands_to(CHANNEL)) == before


def test_leaving_vacancy_cancels_the_future_and_leaves_the_present() -> None:
    pattern = OccupancyPattern(window_days=35, min_days=3, seed="kochi")
    guardian, agent, clock, store = build(
        simulated=[SimulatedChannel(target=CHANNEL, room="living", kind=LoadKind.LIGHT)],
        pattern=pattern,
    )
    seed_pattern(store, until=clock.now)
    guardian.start()
    vacant(guardian)
    assert guardian.plan_for(CHANNEL)

    guardian.note_house_mode(HouseMode.HOME_AWAKE)

    assert guardian.plan_for(CHANNEL) == ()
    before = len(agent.commands_to(CHANNEL))
    clock.advance(24 * 3600.0)
    assert len(agent.commands_to(CHANNEL)) == before


def test_snapshot_says_what_guardian_is_doing() -> None:
    guardian, agent, _clock, _store = build()
    guardian.start()
    vacant(guardian)
    agent.push("presence_bed1.humidity", 91.0)

    snapshot = guardian.snapshot()

    assert snapshot["mode"] == HouseMode.VACANT.value
    assert snapshot["active"] is True
    assert snapshot["drying"] == ["bed1"]
    assert snapshot["main_shut"] is False


# ----------------------------------------------------------- architecture


def _module_ast() -> ast.Module:
    return ast.parse(GUARDIAN_PY.read_text())


def test_guardian_does_not_import_the_simulator() -> None:
    """The hub ships to real hardware. A hub that imported the simulator would
    be a hub that could not ship."""
    source = GUARDIAN_PY.read_text()
    assert "import sim" not in source
    assert "from sim" not in source


def test_guardian_makes_no_network_call() -> None:
    """Rule 1: control never traverses the cloud.

    Guardian queues a photo *reference* for the cloud module and does nothing
    else with it. Proved from the imports rather than asserted in a comment,
    because a comment cannot fail a build.
    """
    banned = {
        "socket",
        "ssl",
        "http",
        "http.client",
        "urllib",
        "urllib.request",
        "requests",
        "httpx",
        "aiohttp",
        "smtplib",
        "ftplib",
        "subprocess",
    }
    imported: List[str] = []
    for node in ast.walk(_module_ast()):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    assert not banned.intersection(imported), sorted(banned.intersection(imported))


def test_guardian_reads_no_wall_clock() -> None:
    """Every instant comes from ``agent.clock``.

    A weekly duty that read wall time could not be tested at all. Checked with
    :mod:`ast` rather than by searching the text, so a docstring may explain the
    rule without breaking the test that enforces it.
    """
    banned = {"now", "utcnow", "today", "time", "monotonic", "sleep"}
    roots = {"datetime", "date", "time"}
    found = [
        f"{node.func.value.id}.{node.func.attr}"
        for node in ast.walk(_module_ast())
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in roots
        and node.func.attr in banned
    ]
    assert found == []


# ================================================================== end to end


def test_guardian_drives_real_devices_over_the_native_api() -> None:
    """One pass against the simulator's actual API, not against a fake agent.

    Everything above talks to a hand-built agent. This talks to the real
    ``APIServer``/``APIClient`` and the real ``VeyvizAgent``, so the entity
    discovery, the UNAVAILABLE handling and the command path are the ones that
    will ship -- including the part that matters most here, which is that a
    device dropping off the network makes its leak sensor read unknown rather
    than dry.
    """
    from sim.esphome_api import APIClient, APIServer, DeviceInfo, EntityKind
    from veyviz_agent.agent import VeyvizAgent

    presence = APIServer(
        DeviceInfo("veyviz-presence-bed1", "presence", "aa:bb", "2025.1.0")
    )
    humidity = presence.add(
        "humidity", "Humidity", EntityKind.SENSOR, unit_of_measurement="%"
    )

    utility = APIServer(DeviceInfo("veyviz-utility", "utility", "cc:dd", "2025.1.0"))
    leak = utility.add("leak", "Leak", EntityKind.BINARY_SENSOR, state=False)
    valve = utility.add("main_valve", "Main Valve", EntityKind.SWITCH, state=True)
    valve.command_handler = lambda command: valve.publish(bool(command["state"]))

    clock = VirtualClock(start=MORNING)
    clients = {
        "presence_bed1": APIClient(presence, clock=clock),
        "utility": APIClient(utility, clock=clock),
    }
    for client in clients.values():
        client.connect()

    agent = VeyvizAgent(site="kochi", clock=clock, store=Store())
    climate = agent.register("climate", FakeClimate("ac_bed1"))
    guardian = agent.register(
        "guardian",
        GuardianModule(
            dry_zones=[
                DryZone(
                    room="bed1",
                    humidity_entity="presence_bed1.humidity",
                    unit="ac_bed1",
                )
            ],
            leak_sensors=[LeakSensor(name="utility_floor", entity="utility.leak", room="utility")],
            main_valve_entity="utility.main_valve",
            tick_s=300.0,
        ),
    )
    agent.attach(None, clients)
    guardian.note_house_mode(HouseMode.VACANT)

    # The monsoon does its work and the sensor publishes it over the wire.
    humidity.publish(58.0)
    assert climate.sent == []
    humidity.publish(79.2)
    assert climate.sent[0][1].mode == "dry"

    # A hose fails in the utility room.
    leak.publish(True)
    assert valve.state is False
    assert guardian.main_shut is True
    assert agent.alerts_of(LEAK_ALERT)

    # The node drops off the network. Every cached reading becomes UNAVAILABLE,
    # and the tick must not read that as a dry floor or a comfortable room.
    utility.drop_all("wifi down")
    presence.drop_all("wifi down")
    assert agent.state_of("utility.leak") is UNAVAILABLE
    before = len(agent.alerts())
    clock.advance(1800.0)
    assert len(agent.alerts()) == before

    agent.detach()
