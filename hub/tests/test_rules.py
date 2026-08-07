"""Tests for the load-control policy engine.

The five tests the build contract names by hand are here under exactly those
names -- ``test_lights_do_not_turn_on_in_daylight``,
``test_sockets_never_presence_driven``, ``test_fan_ignores_walk_through``,
``test_pooja_lamp_cannot_be_automated`` and ``test_hold_blocks_automation`` --
because they are the policy, and a policy that is only asserted under a name
somebody invented later is a policy nobody can find.

Two things are checked in more than one way on purpose:

* The refusals are checked at construction, in the default rule builder, and
  through the site bindings. Three routes reach a socket -- a rule that admits
  it is one, a house description that contains one, and a rule that lies about
  what it is pointed at -- and all three have to be closed.
* Behaviour is checked against a hand-built fake agent *and* once end to end
  against the simulator's real ``APIServer``/``APIClient``, so the engine is
  proven against the actual UNAVAILABLE semantics and the actual command path
  rather than against a mock that agrees with it.
"""

from __future__ import annotations

import ast
import pathlib
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import pytest

from veyviz_agent.rules import (
    Action,
    AnyOf,
    ArrivalWithin,
    Between,
    Condition,
    DwellAtLeast,
    EntityIs,
    LearnedUsage,
    LoadBinding,
    LoadKind,
    LuxAbove,
    LuxBelow,
    NEVER_AUTOMATED,
    Not,
    Occupied,
    Rule,
    RuleConfigurationError,
    RuleEngine,
    SensorAbove,
    SensorBelow,
    SetLight,
    SetSwitch,
    SolarNight,
    TankLevelAbove,
    TankLevelBelow,
    TemperatureAbove,
    Trigger,
    TriggerKind,
    Unoccupied,
    default_rules,
    load_bindings,
    sun_times,
    unautomated,
    validate_rule,
)
from veyviz_agent.types import RoomState

# The hub may not import the simulator; a test may, and here it must -- the
# point of the end-to-end case is that UNAVAILABLE is the real one.
from sim.esphome_api import UNAVAILABLE, APIClient, APIServer, DeviceInfo, EntityKind

IST = timezone(timedelta(hours=5, minutes=30), name="IST")
NOON = datetime(2025, 6, 1, 12, 0, tzinfo=IST)
NIGHT = datetime(2025, 6, 1, 21, 0, tzinfo=IST)

RULES_PY = pathlib.Path(__file__).resolve().parents[1] / "veyviz_agent" / "rules.py"


# ------------------------------------------------------------------- fixtures


class FakeClock:
    """Just enough clock to satisfy the engine, with time under test control."""

    def __init__(self, start: datetime = NOON) -> None:
        self._now = start
        self.periodic: List[Tuple[float, Any, str]] = []
        self.cancelled: List[Any] = []

    @property
    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now = self._now + timedelta(seconds=seconds)

    def every(self, period: float, callback: Any, *, name: str = "") -> Any:
        handle = (period, callback, name)
        self.periodic.append(handle)
        return handle

    def after(self, delay: float, callback: Any, *, name: str = "") -> Any:
        return (delay, callback, name)

    def cancel(self, handle: Any) -> None:
        self.cancelled.append(handle)


class FakeAgent:
    """Stands in for :class:`~veyviz_agent.agent.VeyvizAgent`.

    Deliberately exposes only what the contract says a module may use:
    ``state_of``, ``command``, ``every``, ``clock``, ``entities``, ``config``,
    ``modules``. No world, no clients.
    """

    def __init__(
        self,
        clock: FakeClock,
        states: Optional[Dict[str, Any]] = None,
        entities: Optional[Dict[str, str]] = None,
        config: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.clock = clock
        self.entities: Dict[str, str] = dict(entities or {})
        # A connected node publishes every entity it has when the hub
        # subscribes, so an unheld channel reads False rather than unknown.
        # Only a dropped connection makes a hold unreadable, which is its own
        # test rather than the default state of every other one.
        self.states: Dict[str, Any] = {
            key: False for key in self.entities if ".hold" in key
        }
        self.states.update(states or {})
        self.config: Dict[str, Any] = dict(config or {})
        self.modules: Dict[str, Any] = {}
        self.commands: List[Tuple[str, Dict[str, Any]]] = []

    def state_of(self, key: str) -> Any:
        return self.states.get(key, UNAVAILABLE)

    def command(self, key: str, **command: Any) -> None:
        self.commands.append((key, command))

    def every(self, period: float, callback: Any, *, name: str = "") -> Any:
        return self.clock.every(period, callback, name=name)

    def register(self, name: str, module: Any) -> Any:
        self.modules[name] = module
        module.agent = self
        return module

    def commands_to(self, target: str) -> List[Dict[str, Any]]:
        return [payload for key, payload in self.commands if key == target]


class FakeOccupancy:
    """A presence module as far as the engine is concerned: one method."""

    def __init__(self) -> None:
        self.states: Dict[str, RoomState] = {}

    def room_state(self, room: str) -> RoomState:
        return self.states.get(room, RoomState.EMPTY)

    def set(self, room: str, state: RoomState) -> None:
        self.states[room] = state


class FakeArrivals:
    def __init__(self, eta: Optional[float] = None) -> None:
        self.eta = eta

    def minutes_to_arrival(self, room: str) -> Optional[float]:
        return self.eta


#: The reference house, as the hub sees it. Channel 3 of the living-room module
#: is the socket and channel 4 is the pooja lamp -- straight out of
#: sim/world/houses/default.yaml, because that is what the refusals must survive.
REFERENCE_CONFIG: Dict[str, Any] = {
    "sensors": {"living": "presence_living", "bed1": "presence_bed1"},
    "presence_sources": {"presence_living": "living", "presence_bed1": "bed1"},
    "loads": {
        "light_living": {
            "kind": "light",
            "target": "sw_living.relay1",
            "room": "living",
        },
        "fan_living": {"kind": "fan", "target": "sw_living.relay2", "room": "living"},
        "socket_living": {
            "kind": "socket",
            "target": "sw_living.relay3",
            "room": "living",
        },
        "pooja_lamp": {
            "kind": "pooja_lamp",
            "target": "sw_living.relay4",
            "room": "living",
        },
        "light_bed1": {"kind": "light", "target": "sw_bed1.relay1", "room": "bed1"},
        "fan_bed1": {"kind": "fan", "target": "sw_bed1.relay2", "room": "bed1"},
        "light_outdoor": {
            "kind": "outdoor",
            "target": "sw_bed1.relay3",
            "room": "outdoor",
        },
        "geyser": {"kind": "geyser", "target": "db.relay1", "room": "bath1"},
        "pump": {
            "kind": "pump",
            "target": "utility.pump",
            "room": "utility",
            "level_key": "utility.tank_level",
        },
        "ac_bed1": {"kind": "ac", "target": "db.relay2", "room": "bed1"},
    },
}

REFERENCE_ENTITIES: Dict[str, str] = {
    f"sw_living.relay{n}": "switch" for n in (1, 2, 3, 4)
}
REFERENCE_ENTITIES.update({f"sw_living.hold{n}": "switch" for n in (1, 2, 3, 4)})
REFERENCE_ENTITIES.update({f"sw_bed1.relay{n}": "switch" for n in (1, 2, 3, 4)})
REFERENCE_ENTITIES.update({f"sw_bed1.hold{n}": "switch" for n in (1, 2, 3, 4)})
REFERENCE_ENTITIES.update(
    {
        "presence_living.illuminance": "sensor",
        "presence_living.temperature": "sensor",
        "presence_bed1.illuminance": "sensor",
        "presence_bed1.temperature": "sensor",
        "db.relay1": "switch",
        "db.relay2": "switch",
        "utility.pump": "switch",
        "utility.tank_level": "sensor",
    }
)


def build_house(
    *, start: datetime = NOON, states: Optional[Dict[str, Any]] = None
) -> Tuple[RuleEngine, FakeAgent, FakeOccupancy, FakeClock]:
    """Engine loaded with the full default policy for the reference house."""
    clock = FakeClock(start)
    agent = FakeAgent(
        clock,
        states=states,
        entities=REFERENCE_ENTITIES,
        config=REFERENCE_CONFIG,
    )
    bindings = load_bindings(REFERENCE_CONFIG)
    occupancy = FakeOccupancy()
    engine = RuleEngine(
        default_rules(bindings), bindings=bindings, occupancy=occupancy
    )
    agent.register("rules", engine)
    engine.start()
    return engine, agent, occupancy, clock


def a_light_rule(**overrides: Any) -> Rule:
    spec: Dict[str, Any] = dict(
        name="living_light",
        load_kind=LoadKind.LIGHT,
        target="sw_living.relay1",
        room="living",
        trigger=Trigger(TriggerKind.PRESENCE, room="living"),
        conditions=(
            Occupied("living"),
            LuxBelow("presence_living.illuminance", 300.0),
        ),
        actions=(SetSwitch("sw_living.relay1", True),),
        off_conditions=(Unoccupied("living"),),
    )
    spec.update(overrides)
    return Rule(**spec)


# =========================================================== the five contract
# =========================================================== tests, by name


def test_lights_do_not_turn_on_in_daylight() -> None:
    """A confirmed occupant in a sunlit room is left in the daylight.

    This is ``daylight_no_lights`` with the hub attached: 1150 lx through the
    window, both presence sensors agreeing, and the lamp stays off. Then the sun
    goes down and the same rule, unchanged, lights the room -- because "nothing
    happened" is only meaningful next to a case where something does.
    """
    engine, agent, occupancy, _ = build_house(
        states={"presence_living.illuminance": 1150.0}
    )
    occupancy.set("living", RoomState.OCCUPIED)

    engine.evaluate()

    assert agent.commands_to("sw_living.relay1") == []
    assert engine.commands_to("sw_living.relay1") == ()

    # Dusk: same room, same occupant, same rule.
    agent.states["presence_living.illuminance"] = 80.0
    engine.evaluate()

    assert agent.commands_to("sw_living.relay1") == [{"state": True}]


def test_sockets_never_presence_driven() -> None:
    """Nothing automates a socket, by any of the three routes into one."""
    # 1. A rule that says what it is.
    with pytest.raises(RuleConfigurationError) as declared:
        Rule(
            name="socket_on_presence",
            load_kind=LoadKind.SOCKET,
            target="sw_living.relay3",
            trigger=Trigger(TriggerKind.PRESENCE, room="living"),
            conditions=(Occupied("living"),),
            actions=(SetSwitch("sw_living.relay3", True),),
        )
    assert "immersion rod" in str(declared.value)

    # 2. The reference house contains one, and the default policy leaves it out
    #    entirely -- no rule, not a disabled rule.
    bindings = load_bindings(REFERENCE_CONFIG)
    rules = default_rules(bindings)
    assert all(rule.target != "sw_living.relay3" for rule in rules)
    assert "socket_living" in {b.load for b in unautomated(bindings)}

    # 3. The dangerous one: a rule labelled "light" pointed at the socket
    #    channel. The declared kind is legal; the house says otherwise.
    engine = RuleEngine(bindings=bindings)
    mislabelled = a_light_rule(
        name="mislabelled",
        target="sw_living.relay3",
        actions=(SetSwitch("sw_living.relay3", True),),
    )
    with pytest.raises(RuleConfigurationError) as wired:
        engine.add(mislabelled)
    assert "socket" in str(wired.value)

    # And with the whole policy running in an occupied, dark room, the socket
    # channel is never commanded.
    engine, agent, occupancy, clock = build_house(
        states={
            "presence_living.illuminance": 40.0,
            "presence_living.temperature": 31.0,
        }
    )
    occupancy.set("living", RoomState.OCCUPIED)
    for _ in range(20):
        engine.evaluate()
        clock.advance(30.0)
    assert agent.commands_to("sw_living.relay1") == [{"state": True}]  # the light did
    assert agent.commands_to("sw_living.relay3") == []  # the socket never


def test_fan_ignores_walk_through() -> None:
    """Four seconds in a hot room is not a reason to start a fan.

    ``walk_through_no_dwell`` in the simulator proves the sensors clear cleanly;
    this proves the hub does nothing with them. The same room, held for four
    minutes, does start the fan -- otherwise this test would pass on an engine
    that had no fan rule at all.
    """
    engine, agent, occupancy, clock = build_house(
        states={
            "presence_living.temperature": 31.0,
            "presence_living.illuminance": 900.0,
        }
    )

    # She crosses the room. Both sensors are right; the room really is occupied.
    occupancy.set("living", RoomState.TRANSIENT)
    for _ in range(4):
        engine.evaluate()
        clock.advance(1.0)
    occupancy.set("living", RoomState.EMPTY)
    engine.evaluate()

    assert agent.commands_to("sw_living.relay2") == []

    # Somebody sits down instead.
    occupancy.set("living", RoomState.OCCUPIED)
    for _ in range(8):
        clock.advance(30.0)
        engine.evaluate()

    assert agent.commands_to("sw_living.relay2") == [{"state": True}]


def test_pooja_lamp_cannot_be_automated() -> None:
    """The shrine is not on the automation's list, and never becomes so."""
    with pytest.raises(RuleConfigurationError) as declared:
        Rule(
            name="pooja_schedule",
            load_kind=LoadKind.POOJA_LAMP,
            target="sw_living.relay4",
            trigger=Trigger(TriggerKind.SCHEDULE),
            conditions=(Between(dtime(18, 0), dtime(21, 0)),),
            actions=(SetSwitch("sw_living.relay4", True),),
        )
    message = str(declared.value)
    assert "pooja lamp is always on" in message
    assert "refused at load time" in message

    bindings = load_bindings(REFERENCE_CONFIG)
    assert all(rule.target != "sw_living.relay4" for rule in default_rules(bindings))
    assert "pooja_lamp" in {b.load for b in unautomated(bindings)}

    # Even a turn-*off* is refused. "Never automated" is not about polarity: a
    # tidy-up rule that switched the lamp off at midnight is the exact failure.
    engine = RuleEngine(bindings=bindings)
    with pytest.raises(RuleConfigurationError):
        engine.add(
            a_light_rule(
                name="lamp_off_at_midnight",
                target="sw_living.relay4",
                actions=(SetSwitch("sw_living.relay4", False),),
            )
        )


def test_hold_blocks_automation() -> None:
    """A manual hold means leave it alone, in both directions."""
    engine, agent, occupancy, clock = build_house(
        states={
            "presence_living.illuminance": 40.0,
            "sw_living.hold1": True,
        }
    )
    occupancy.set("living", RoomState.OCCUPIED)

    engine.evaluate()

    assert agent.commands_to("sw_living.relay1") == []
    held = engine.firings(outcome="held")
    assert [f.rule for f in held] == ["light_living.presence_light"]
    assert held[0].command == {"hold": "sw_living.hold1"}

    # Two hours later the node releases the hold by itself; the rule was left
    # un-applied, so it acts the moment it is allowed to.
    agent.states["sw_living.hold1"] = False
    engine.evaluate()
    assert agent.commands_to("sw_living.relay1") == [{"state": True}]

    # And the hold blocks the release just as firmly as the turn-on.
    agent.states["sw_living.hold1"] = True
    occupancy.set("living", RoomState.EMPTY)
    engine.evaluate()
    clock.advance(120.0)
    engine.evaluate()
    assert agent.commands_to("sw_living.relay1") == [{"state": True}]


# ================================================================ the refusals
# ================================================================ in detail


def test_every_never_automated_kind_is_refused() -> None:
    for kind in NEVER_AUTOMATED:
        with pytest.raises(RuleConfigurationError):
            Rule(
                name=f"{kind.value}_rule",
                load_kind=kind,
                target="sw_living.relay3",
                trigger=Trigger(TriggerKind.STATE, entity="x.y"),
                conditions=(EntityIs("x.y", True),),
                actions=(SetSwitch("sw_living.relay3", True),),
            )


def test_load_kind_cannot_be_invented() -> None:
    """The enum is the table. A load kind outside it does not exist."""
    with pytest.raises(ValueError):
        LoadKind("motor")
    assert sorted(k.value for k in LoadKind) == [
        "ac",
        "corridor",
        "fan",
        "geyser",
        "light",
        "outdoor",
        "pooja_lamp",
        "pump",
        "socket",
    ]


def test_load_bindings_rejects_an_unknown_kind() -> None:
    with pytest.raises(RuleConfigurationError) as excinfo:
        load_bindings({"loads": {"mystery": {"kind": "toaster", "target": "a.b"}}})
    assert "toaster" in str(excinfo.value)

    with pytest.raises(RuleConfigurationError):
        load_bindings({"loads": {"nameless": {"kind": "light"}}})


def test_a_rule_may_only_switch_the_load_it_names() -> None:
    """A rule that names one target and acts on another is a configuration bug."""
    with pytest.raises(RuleConfigurationError) as excinfo:
        a_light_rule(actions=(SetSwitch("sw_living.relay3", True),))
    assert "may only switch the load it names" in str(excinfo.value)


def test_duplicate_rule_names_are_refused() -> None:
    engine = RuleEngine()
    engine.add(a_light_rule())
    with pytest.raises(RuleConfigurationError):
        engine.add(a_light_rule())


# ============================================================ the policy table
# ============================================================ row by row


def test_light_rule_must_consult_daylight() -> None:
    with pytest.raises(RuleConfigurationError) as excinfo:
        a_light_rule(conditions=(Occupied("living"),))
    assert "lux" in str(excinfo.value)

    with pytest.raises(RuleConfigurationError):
        a_light_rule(conditions=(LuxBelow("presence_living.illuminance", 300.0),))


def test_light_stays_off_when_the_lux_sensor_says_nothing() -> None:
    """An unavailable reading is not a dark room.

    Silence beats a wrong number: a BH1750 that has dropped off the bus leaves
    the lamp alone rather than being read as zero lux at midday.
    """
    engine, agent, occupancy, _ = build_house(states={})
    occupancy.set("living", RoomState.OCCUPIED)
    assert agent.state_of("presence_living.illuminance") is UNAVAILABLE

    engine.evaluate()

    assert agent.commands_to("sw_living.relay1") == []


def test_light_releases_only_after_the_grace_window() -> None:
    engine, agent, occupancy, clock = build_house(
        states={"presence_living.illuminance": 40.0}
    )
    occupancy.set("living", RoomState.OCCUPIED)
    engine.evaluate()
    assert agent.commands_to("sw_living.relay1") == [{"state": True}]

    # The radar loses her for a moment. GRACE is not EMPTY, so nothing happens.
    occupancy.set("living", RoomState.GRACE)
    engine.evaluate()
    assert agent.commands_to("sw_living.relay1") == [{"state": True}]

    occupancy.set("living", RoomState.EMPTY)
    engine.evaluate()  # starts the grace timer, does not act
    clock.advance(30.0)
    engine.evaluate()
    assert agent.commands_to("sw_living.relay1") == [{"state": True}]

    clock.advance(45.0)
    engine.evaluate()
    assert agent.commands_to("sw_living.relay1") == [{"state": True}, {"state": False}]


def test_a_returning_occupant_cancels_the_pending_release() -> None:
    engine, agent, occupancy, clock = build_house(
        states={"presence_living.illuminance": 40.0}
    )
    occupancy.set("living", RoomState.OCCUPIED)
    engine.evaluate()
    occupancy.set("living", RoomState.EMPTY)
    engine.evaluate()
    clock.advance(50.0)
    occupancy.set("living", RoomState.OCCUPIED)
    engine.evaluate()
    clock.advance(600.0)
    engine.evaluate()
    assert agent.commands_to("sw_living.relay1") == [{"state": True}]


def test_corridor_is_dim_and_times_out() -> None:
    binding = LoadBinding(
        load="light_corridor",
        kind=LoadKind.CORRIDOR,
        target="sw_living.relay1",
        room="corridor",
    )
    (rule,) = default_rules([binding])
    assert rule.off_after_s == 300.0
    assert rule.actions[0].command() == {"state": True, "brightness": 0.2}

    clock = FakeClock(NIGHT)
    agent = FakeAgent(clock, entities=REFERENCE_ENTITIES)
    occupancy = FakeOccupancy()
    engine = RuleEngine([rule], occupancy=occupancy)
    agent.register("rules", engine)
    engine.start()

    # A corridor lights for a transit -- that is what a corridor is for.
    occupancy.set("corridor", RoomState.TRANSIENT)
    engine.evaluate()
    assert agent.commands_to("sw_living.relay1") == [{"state": True, "brightness": 0.2}]

    occupancy.set("corridor", RoomState.EMPTY)
    engine.evaluate()
    clock.advance(299.0)
    engine.evaluate()
    assert len(agent.commands_to("sw_living.relay1")) == 1
    clock.advance(2.0)
    engine.evaluate()
    assert agent.commands_to("sw_living.relay1")[-1] == {"state": False}


def test_corridor_never_full_brightness_at_night() -> None:
    """The ceiling is applied when the command is sent, not only at load time.

    A customer can approve a bright corridor and be entirely reasonable about
    it at four in the afternoon. The clamp is what stops that same approval
    putting a corridor at full brightness on the way to the bathroom at 3am.
    """
    bright = Rule(
        name="corridor_bright",
        load_kind=LoadKind.CORRIDOR,
        target="sw_living.relay1",
        room="corridor",
        trigger=Trigger(TriggerKind.PRESENCE, room="corridor"),
        conditions=(Occupied("corridor", min_state=RoomState.TRANSIENT),),
        actions=(SetLight("sw_living.relay1", True, brightness=1.0),),
        off_conditions=(Unoccupied("corridor"),),
        off_after_s=300.0,
    )

    night_clock = FakeClock(datetime(2025, 6, 1, 3, 0, tzinfo=IST))
    agent = FakeAgent(night_clock, entities=REFERENCE_ENTITIES)
    occupancy = FakeOccupancy()
    engine = RuleEngine([bright], occupancy=occupancy)
    agent.register("rules", engine)
    engine.start()
    occupancy.set("corridor", RoomState.TRANSIENT)
    engine.evaluate()

    assert agent.commands_to("sw_living.relay1") == [{"state": True, "brightness": 0.2}]
    assert [f.outcome for f in engine.firings()] == ["clamped"]

    # By day the same rule is left alone: the policy forbids full brightness at
    # night, not brightness.
    day_clock = FakeClock(NOON)
    day_agent = FakeAgent(day_clock, entities=REFERENCE_ENTITIES)
    day_engine = RuleEngine([bright], occupancy=occupancy)
    day_agent.register("rules", day_engine)
    day_engine.start()
    day_engine.evaluate()
    assert day_agent.commands_to("sw_living.relay1") == [
        {"state": True, "brightness": 1.0}
    ]


def test_corridor_rule_needs_a_timeout() -> None:
    base: Dict[str, Any] = dict(
        name="corridor",
        load_kind=LoadKind.CORRIDOR,
        target="sw_living.relay1",
        trigger=Trigger(TriggerKind.PRESENCE, room="corridor"),
        conditions=(Occupied("corridor", min_state=RoomState.TRANSIENT),),
        actions=(SetLight("sw_living.relay1", True, brightness=0.2),),
    )
    with pytest.raises(RuleConfigurationError):
        Rule(**base, off_after_s=0.0)
    with pytest.raises(RuleConfigurationError):
        Rule(**base, off_after_s=3600.0)
    with pytest.raises(RuleConfigurationError):
        Rule(**dict(base, conditions=()), off_after_s=300.0)


def test_outdoor_light_runs_on_the_sun_and_never_on_a_lux_sensor() -> None:
    bindings = load_bindings(REFERENCE_CONFIG)
    (outdoor,) = [r for r in default_rules(bindings) if r.target == "sw_bed1.relay3"]
    assert any(isinstance(c, SolarNight) for c in outdoor.conditions)

    # The typed lux condition is refused...
    with pytest.raises(RuleConfigurationError) as typed:
        Rule(
            name="porch",
            load_kind=LoadKind.OUTDOOR,
            target="sw_bed1.relay3",
            trigger=Trigger(TriggerKind.SOLAR),
            conditions=(
                SolarNight(9.9312, 76.2673),
                LuxBelow("presence_living.illuminance", 50.0),
            ),
            actions=(SetSwitch("sw_bed1.relay3", True),),
        )
    assert "hunts at dusk" in str(typed.value)

    # ...and so is the same mistake wearing a generic condition.
    with pytest.raises(RuleConfigurationError):
        Rule(
            name="porch2",
            load_kind=LoadKind.OUTDOOR,
            target="sw_bed1.relay3",
            trigger=Trigger(TriggerKind.SOLAR),
            conditions=(
                SolarNight(9.9312, 76.2673),
                SensorBelow("presence_living.illuminance", 50.0),
            ),
            actions=(SetSwitch("sw_bed1.relay3", True),),
        )

    # A rule with no sun in it at all is not an outdoor rule.
    with pytest.raises(RuleConfigurationError):
        Rule(
            name="porch3",
            load_kind=LoadKind.OUTDOOR,
            target="sw_bed1.relay3",
            trigger=Trigger(TriggerKind.SCHEDULE),
            conditions=(Between(dtime(18, 30), dtime(6, 0)),),
            actions=(SetSwitch("sw_bed1.relay3", True),),
        )


def test_outdoor_light_switches_between_sunset_and_sunrise() -> None:
    engine, agent, _, clock = build_house(start=datetime(2025, 6, 1, 12, 0, tzinfo=IST))
    engine.evaluate()
    assert agent.commands_to("sw_bed1.relay3") == []

    clock.advance(7 * 3600.0)  # 19:00 IST, sunset was 18:42
    engine.evaluate()
    assert agent.commands_to("sw_bed1.relay3") == [{"state": True}]

    clock.advance(12 * 3600.0)  # 07:00 next morning, sunrise was 06:02
    engine.evaluate()
    assert agent.commands_to("sw_bed1.relay3") == [{"state": True}, {"state": False}]


def test_fan_rule_must_require_temperature_and_dwell() -> None:
    base: Dict[str, Any] = dict(
        name="fan",
        load_kind=LoadKind.FAN,
        target="sw_living.relay2",
        trigger=Trigger(TriggerKind.PRESENCE, room="living"),
        actions=(SetSwitch("sw_living.relay2", True),),
    )
    with pytest.raises(RuleConfigurationError):  # no dwell
        Rule(
            **base,
            conditions=(
                Occupied("living"),
                TemperatureAbove("presence_living.temperature", 27.0),
            ),
        )
    with pytest.raises(RuleConfigurationError):  # no temperature
        Rule(
            **base,
            conditions=(Occupied("living"), DwellAtLeast("living", 180.0)),
        )
    with pytest.raises(RuleConfigurationError) as short:  # a dwell too short
        Rule(
            **base,
            conditions=(
                Occupied("living"),
                TemperatureAbove("presence_living.temperature", 27.0),
                DwellAtLeast("living", 20.0),
            ),
        )
    assert "walk-through" in str(short.value)


def test_fan_stays_off_in_a_cool_room() -> None:
    engine, agent, occupancy, clock = build_house(
        states={"presence_living.temperature": 24.0}
    )
    occupancy.set("living", RoomState.OCCUPIED)
    for _ in range(10):
        clock.advance(60.0)
        engine.evaluate()
    assert agent.commands_to("sw_living.relay2") == []


def test_ac_must_be_predictive_never_reactive() -> None:
    with pytest.raises(RuleConfigurationError) as excinfo:
        Rule(
            name="ac_reactive",
            load_kind=LoadKind.AC,
            target="db.relay2",
            trigger=Trigger(TriggerKind.STATE, entity="presence_bed1.temperature"),
            conditions=(TemperatureAbove("presence_bed1.temperature", 29.0),),
            actions=(SetSwitch("db.relay2", True),),
        )
    assert "started too late" in str(excinfo.value)

    engine, agent, _, _ = build_house()
    engine.evaluate()
    assert agent.commands_to("db.relay2") == []  # nothing predicted, nothing done

    engine._arrivals = FakeArrivals(eta=12.0)
    engine.evaluate()
    assert agent.commands_to("db.relay2") == [{"state": True}]


def test_geyser_runs_on_schedule_plus_learned_usage() -> None:
    with pytest.raises(RuleConfigurationError):
        Rule(
            name="geyser_always",
            load_kind=LoadKind.GEYSER,
            target="db.relay1",
            trigger=Trigger(TriggerKind.SCHEDULE),
            conditions=(LearnedUsage("geyser"),),
            actions=(SetSwitch("db.relay1", True),),
        )

    engine, agent, _, clock = build_house(
        start=datetime(2025, 6, 1, 4, 0, tzinfo=IST)
    )
    engine.evaluate()
    assert agent.commands_to("db.relay1") == []

    clock.advance(2 * 3600.0)  # 06:00, inside the 05:30-07:00 window
    engine.evaluate()
    assert agent.commands_to("db.relay1") == [{"state": True}]

    clock.advance(2 * 3600.0)  # 08:00
    engine.evaluate()
    assert agent.commands_to("db.relay1") == [{"state": True}, {"state": False}]


def test_learned_usage_can_veto_the_schedule() -> None:
    """History narrows the window; it never widens it."""

    class NobodyBathes:
        def usage_probability(self, appliance: str, at: datetime) -> Optional[float]:
            return 0.05

    engine, agent, _, _ = build_house(start=datetime(2025, 6, 1, 6, 0, tzinfo=IST))
    engine._usage = NobodyBathes()
    engine.evaluate()
    assert agent.commands_to("db.relay1") == []


def test_pump_runs_on_tank_level_only() -> None:
    with pytest.raises(RuleConfigurationError) as excinfo:
        Rule(
            name="pump_on_presence",
            load_kind=LoadKind.PUMP,
            target="utility.pump",
            trigger=Trigger(TriggerKind.PRESENCE, room="utility"),
            conditions=(
                Occupied("utility"),
                TankLevelBelow("utility.tank_level", 30.0),
            ),
            actions=(SetSwitch("utility.pump", True),),
        )
    assert "tank level only" in str(excinfo.value)

    with pytest.raises(RuleConfigurationError):
        Rule(
            name="pump_no_level",
            load_kind=LoadKind.PUMP,
            target="utility.pump",
            trigger=Trigger(TriggerKind.SCHEDULE),
            conditions=(Between(dtime(6, 0), dtime(7, 0)),),
            actions=(SetSwitch("utility.pump", True),),
        )


def test_pump_has_hysteresis_and_does_not_short_cycle() -> None:
    engine, agent, _, _ = build_house(states={"utility.tank_level": 20.0})
    engine.evaluate()
    assert agent.commands_to("utility.pump") == [{"state": True}]

    # Half full: above the start threshold, below the stop threshold. A rule
    # that simply released on "not below 30" would stop here and start again in
    # ten minutes, which is how a borewell motor dies.
    agent.states["utility.tank_level"] = 55.0
    engine.evaluate()
    assert agent.commands_to("utility.pump") == [{"state": True}]

    agent.states["utility.tank_level"] = 97.0
    engine.evaluate()
    assert agent.commands_to("utility.pump") == [{"state": True}, {"state": False}]


def test_the_default_policy_covers_every_automatable_load() -> None:
    bindings = load_bindings(REFERENCE_CONFIG)
    rules = default_rules(bindings)
    automated = {rule.load for rule in rules}
    expected = {b.load for b in bindings if b.automatable}
    assert automated == expected
    # ...and every rule survives its own validator, which is not tautological:
    # the builders and the checks are written separately and can disagree.
    for rule in rules:
        validate_rule(rule)


def test_a_load_without_its_sensor_gets_no_rule() -> None:
    """No lux sensor means no light rule, rather than a rule with no check."""
    bindings = load_bindings(
        {
            "loads": {
                "light_x": {"kind": "light", "target": "sw_x.relay1", "room": "x"},
                "fan_x": {"kind": "fan", "target": "sw_x.relay2", "room": "x"},
                "pump_x": {"kind": "pump", "target": "u.pump", "room": "u"},
            }
        }
    )
    assert default_rules(bindings) == ()


# =============================================================== the machinery


def test_rules_are_inert_data() -> None:
    """A rule can be compared, hashed and rendered without being run.

    The module is also scanned for ``eval``/``exec``/``compile``: "automations
    are data, never generated code" is only true if nothing here quietly grows
    a code path that turns a string into behaviour.
    """
    rule = a_light_rule()
    assert rule == a_light_rule()
    assert hash(rule.conditions) == hash(a_light_rule().conditions)
    assert rule.explain().startswith("When living is at least occupied")
    assert not hasattr(rule, "apply")

    tree = ast.parse(RULES_PY.read_text())
    called = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert not called & {"eval", "exec", "compile", "__import__"}


def test_rules_does_not_import_the_simulator() -> None:
    """The hub ships to real hardware; the simulator does not ship with it."""
    tree = ast.parse(RULES_PY.read_text())
    imported: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    assert not [name for name in imported if name.split(".")[0] == "sim"]


def test_rules_reads_no_wall_clock() -> None:
    """Enforced with the repo's own checker rather than a fresh opinion."""
    import sys

    sys.path.insert(0, str(RULES_PY.parents[2] / "tools"))
    try:
        import check_no_wallclock
    finally:
        sys.path.pop(0)
    violations, error = check_no_wallclock.check_file(RULES_PY)
    assert error is None
    assert violations == []


def test_triggers_decide_what_a_state_push_wakes() -> None:
    sources = {"presence_living": "living"}
    light = a_light_rule()
    assert light.watches("presence_living.illuminance", sources)
    assert light.watches("presence_living.pir", sources)  # its room's node
    assert not light.watches("presence_bed1.pir", sources)
    assert not light.watches("db.meter_a_power", sources)

    pump = [r for r in default_rules(load_bindings(REFERENCE_CONFIG)) if r.load == "pump"][0]
    assert pump.watches("utility.tank_level", {})
    assert not pump.watches("presence_living.pir", sources)
    assert not pump.time_driven()

    outdoor = [
        r for r in default_rules(load_bindings(REFERENCE_CONFIG)) if r.load == "light_outdoor"
    ][0]
    assert outdoor.time_driven()


def test_on_state_only_evaluates_interested_rules() -> None:
    engine, agent, occupancy, _ = build_house(
        states={"presence_living.illuminance": 40.0}
    )
    occupancy.set("living", RoomState.OCCUPIED)

    engine.on_state("db.meter_a_power", 120.0)
    assert agent.commands == []

    engine.on_state("presence_living.illuminance", 40.0)
    assert agent.commands_to("sw_living.relay1") == [{"state": True}]


def test_note_presence_acts_without_waiting_for_the_tick() -> None:
    engine, agent, occupancy, _ = build_house(
        states={"presence_living.illuminance": 40.0}
    )
    occupancy.set("living", RoomState.OCCUPIED)
    engine.note_presence("living", RoomState.OCCUPIED)
    assert agent.commands_to("sw_living.relay1") == [{"state": True}]


def test_start_schedules_a_tick_and_stop_cancels_it() -> None:
    clock = FakeClock()
    agent = FakeAgent(clock, entities=REFERENCE_ENTITIES)
    engine = RuleEngine([a_light_rule()])
    agent.register("rules", engine)
    engine.start()
    assert [name for _, _, name in clock.periodic] == ["rules"]
    engine.stop()
    assert clock.cancelled == [clock.periodic[0]]
    engine.stop()  # idempotent


def test_the_engine_finds_a_presence_module_without_importing_one() -> None:
    """Duck typing, so rules.py and presence.py can be tested apart."""
    clock = FakeClock()
    agent = FakeAgent(
        clock,
        states={"presence_living.illuminance": 40.0},
        entities=REFERENCE_ENTITIES,
    )
    occupancy = FakeOccupancy()
    occupancy.set("living", RoomState.OCCUPIED)
    agent.register("presence", occupancy)
    engine = RuleEngine([a_light_rule()])
    agent.register("rules", engine)
    engine.start()

    engine.evaluate()
    assert agent.commands_to("sw_living.relay1") == [{"state": True}]


def test_with_no_presence_module_the_house_is_empty() -> None:
    clock = FakeClock()
    agent = FakeAgent(
        clock,
        states={"presence_living.illuminance": 40.0},
        entities=REFERENCE_ENTITIES,
    )
    engine = RuleEngine([a_light_rule()])
    agent.register("rules", engine)
    engine.start()
    engine.evaluate()
    assert agent.commands == []


def test_dwell_prefers_the_presence_module_when_it_knows() -> None:
    """The module sees every transition; the engine only sees its own ticks."""

    class Knowing(FakeOccupancy):
        def __init__(self, since: datetime) -> None:
            super().__init__()
            self.since = since

        def occupied_since(self, room: str) -> Optional[datetime]:
            return self.since if self.states.get(room) else None

    clock = FakeClock(NOON)
    agent = FakeAgent(
        clock,
        states={"presence_living.temperature": 31.0},
        entities=REFERENCE_ENTITIES,
    )
    occupancy = Knowing(NOON - timedelta(minutes=40))
    occupancy.set("living", RoomState.OCCUPIED)
    bindings = load_bindings(REFERENCE_CONFIG)
    fan = [r for r in default_rules(bindings) if r.load == "fan_living"][0]
    engine = RuleEngine([fan], bindings=bindings, occupancy=occupancy)
    agent.register("rules", engine)
    engine.start()

    # First evaluation ever, and the fan starts: the engine's own dwell timer
    # would still read zero here.
    engine.evaluate()
    assert agent.commands_to("sw_living.relay2") == [{"state": True}]


def test_hold_that_reads_unavailable_blocks_a_known_channel() -> None:
    """An out-of-sight hold is not an absent hold."""
    engine, agent, occupancy, _ = build_house(
        states={"presence_living.illuminance": 40.0}
    )
    occupancy.set("living", RoomState.OCCUPIED)
    del agent.states["sw_living.hold1"]  # the node dropped off the network
    assert agent.state_of("sw_living.hold1") is UNAVAILABLE

    engine.evaluate()

    assert agent.commands_to("sw_living.relay1") == []
    assert engine.firings(outcome="held")


def test_a_channel_with_no_hold_entity_is_not_blocked_by_a_phantom_one() -> None:
    """The DB module's contactor has no hold channel; it must still switch."""
    engine, agent, _, clock = build_house(
        start=datetime(2025, 6, 1, 6, 0, tzinfo=IST)
    )
    geyser = engine.rule("geyser.morning_schedule")
    assert engine.hold_entity_for(geyser) is None
    engine.evaluate()
    assert agent.commands_to("db.relay1") == [{"state": True}]


def test_a_rule_may_opt_out_of_the_hold_check_explicitly() -> None:
    engine, agent, occupancy, _ = build_house(
        states={"presence_living.illuminance": 40.0, "sw_living.hold1": True}
    )
    opted_out = a_light_rule(name="no_hold", hold_entity="")
    engine.remove("light_living.presence_light")
    engine.add(opted_out)
    occupancy.set("living", RoomState.OCCUPIED)
    engine.evaluate()
    assert agent.commands_to("sw_living.relay1") == [{"state": True}]


def test_disabled_rules_are_skipped() -> None:
    engine, agent, occupancy, _ = build_house(
        states={"presence_living.illuminance": 40.0}
    )
    engine.remove("light_living.presence_light")
    engine.add(a_light_rule(name="off_duty", enabled=False))
    occupancy.set("living", RoomState.OCCUPIED)
    engine.evaluate()
    assert agent.commands == []


def test_the_firing_log_is_bounded() -> None:
    engine, agent, occupancy, clock = build_house(
        states={"presence_living.illuminance": 40.0}
    )
    engine._log_limit = 5
    for _ in range(30):
        occupancy.set("living", RoomState.OCCUPIED)
        engine.evaluate()
        occupancy.set("living", RoomState.EMPTY)
        engine.evaluate()  # arms the grace timer
        clock.advance(120.0)
        engine.evaluate()  # releases
    assert len(engine.firings()) == 5
    assert engine.firings()[0].as_dict()["rule"]


def test_explain_renders_the_whole_policy_in_words() -> None:
    engine, _, _, _ = build_house()
    lines = engine.explain()
    assert any("lux" not in line and "illuminance" in line for line in lines)
    assert any("after sunset and before sunrise" in line for line in lines)
    assert repr(engine).startswith("<RuleEngine")


# =================================================================== condition
# =================================================================== corners


def test_conditions_treat_an_unknown_reading_as_no() -> None:
    ctx = _context({"a.b": UNAVAILABLE})
    assert not SensorBelow("a.b", 10.0).holds(ctx)
    assert not SensorAbove("a.b", 10.0).holds(ctx)
    assert not EntityIs("a.b", True).holds(ctx)
    assert not EntityIs("missing.entity", "idle").holds(ctx)
    assert ctx.number("a.b") is None
    assert ctx.number("nan.value") is None


def test_entity_is_reads_binary_and_text_states() -> None:
    ctx = _context({"sw.hold1": "ON", "u.pump_lockout": "dry_run"})
    assert EntityIs("sw.hold1", True).holds(ctx)
    assert not EntityIs("sw.hold1", False).holds(ctx)
    assert EntityIs("u.pump_lockout", "dry_run").holds(ctx)
    assert not EntityIs("u.pump_lockout", "none").holds(ctx)


def test_time_window_wraps_midnight() -> None:
    overnight = Between(dtime(22, 0), dtime(6, 0))
    assert overnight.holds(_context({}, now=datetime(2025, 6, 1, 23, 0, tzinfo=IST)))
    assert overnight.holds(_context({}, now=datetime(2025, 6, 1, 2, 0, tzinfo=IST)))
    assert not overnight.holds(_context({}, now=NOON))

    daytime = Between(dtime(9, 0), dtime(17, 0))
    assert daytime.holds(_context({}, now=NOON))
    assert not daytime.holds(_context({}, now=NIGHT))


def test_combinators_compose_and_stay_inspectable() -> None:
    ctx = _context({"a.b": 5.0})
    both = AnyOf(SensorBelow("a.b", 1.0), SensorAbove("a.b", 4.0))
    assert both.holds(ctx)
    assert both.keys() == ("a.b", "a.b")
    assert not Not(both).holds(ctx)
    assert Not(Occupied("living")).rooms() == ("living",)
    assert AnyOf(Occupied("living")).rooms() == ("living",)
    assert "not (" in Not(both).describe()


def test_nested_conditions_cannot_smuggle_a_policy_violation() -> None:
    """Validation flattens the tree, so wrapping in AnyOf does not hide a lux."""
    with pytest.raises(RuleConfigurationError):
        Rule(
            name="porch_nested",
            load_kind=LoadKind.OUTDOOR,
            target="sw_bed1.relay3",
            trigger=Trigger(TriggerKind.SOLAR),
            conditions=(
                AnyOf(
                    SolarNight(9.9312, 76.2673),
                    LuxBelow("presence_living.illuminance", 50.0),
                ),
            ),
            actions=(SetSwitch("sw_bed1.relay3", True),),
        )


def test_arrival_and_dwell_conditions() -> None:
    ctx = _context({}, arrival=lambda room: 10.0, dwell=lambda room: 400.0)
    assert ArrivalWithin("bed1", 30.0).holds(ctx)
    assert not ArrivalWithin("bed1", 5.0).holds(ctx)
    assert DwellAtLeast("bed1", 180.0).holds(ctx)
    assert not DwellAtLeast("bed1", 600.0).holds(ctx)
    assert not ArrivalWithin("bed1", 30.0).holds(_context({}))


def test_learned_usage_answers_honestly_before_it_has_data() -> None:
    ctx = _context({})
    assert not LearnedUsage("geyser").holds(ctx)
    assert LearnedUsage("geyser", when_unknown=True).holds(ctx)
    known = _context({}, usage=lambda appliance: 0.8)
    assert LearnedUsage("geyser").holds(known)
    assert not LearnedUsage("geyser", threshold=0.9).holds(known)


def test_brightness_outside_the_unit_interval_is_refused() -> None:
    with pytest.raises(RuleConfigurationError):
        SetLight("sw.relay1", True, brightness=1.4)
    with pytest.raises(RuleConfigurationError):
        SetLight("sw.relay1", True, brightness=0.0)
    assert SetLight("sw.relay1", False, brightness=0.5).command() == {"state": False}
    assert SetLight("sw.relay1", True).describe().endswith("on")
    assert SetSwitch("sw.relay1", False).inverse() == SetSwitch("sw.relay1", True)
    assert SetLight("sw.relay1", True, 0.2).inverse() == SetLight("sw.relay1", False)


def test_occupancy_ordering() -> None:
    grace = _context({}, room=lambda room: RoomState.GRACE)
    assert not Occupied("living").holds(grace)
    assert Occupied("living", min_state=RoomState.TRANSIENT).holds(grace)
    assert not Unoccupied("living").holds(grace)
    assert Unoccupied("living").holds(_context({}))


def _context(
    states: Dict[str, Any],
    *,
    now: datetime = NOON,
    room: Any = None,
    dwell: Any = None,
    arrival: Any = None,
    usage: Any = None,
) -> Any:
    from veyviz_agent.rules import Context

    return Context(
        now=now,
        state_of=lambda key: states.get(key, UNAVAILABLE),
        room_state=room or (lambda r: RoomState.EMPTY),
        dwell=dwell or (lambda r: 0.0),
        arrival=arrival or (lambda r: None),
        usage=usage or (lambda a: None),
        tz=IST,
    )


def test_an_entity_the_hub_has_no_client_for_reads_as_nothing() -> None:
    """``agent.state_of`` answers None for an unknown device, not a default."""
    engine, agent, occupancy, _ = build_house()
    occupancy.set("living", RoomState.OCCUPIED)
    agent.states["presence_living.illuminance"] = None

    engine.evaluate()

    assert agent.commands_to("sw_living.relay1") == []
    assert engine.context().number("presence_living.illuminance") is None


def test_hold_states_are_read_however_the_device_spells_them() -> None:
    engine, agent, occupancy, _ = build_house(
        states={"presence_living.illuminance": 40.0}
    )
    occupancy.set("living", RoomState.OCCUPIED)

    for held, expected in ((1.0, True), (0, False), ("ON", True), ("off", False)):
        agent.states["sw_living.hold1"] = held
        assert engine.is_held("sw_living.hold1") is expected


def test_extend_loads_a_whole_rule_set() -> None:
    engine = RuleEngine()
    bindings = load_bindings(REFERENCE_CONFIG)
    engine.extend(default_rules(bindings))
    assert len(engine.rules) == len(default_rules(bindings))


def test_a_naive_clock_is_read_as_site_local() -> None:
    """A scenario timestamp without a zone must not make sunset ambiguous."""
    clock = FakeClock(datetime(2025, 6, 1, 12, 0))
    agent = FakeAgent(
        clock,
        states={"presence_living.illuminance": 40.0},
        entities=REFERENCE_ENTITIES,
    )
    occupancy = FakeOccupancy()
    occupancy.set("living", RoomState.OCCUPIED)
    engine = RuleEngine([a_light_rule()], occupancy=occupancy)
    agent.register("rules", engine)
    engine.start()

    engine.evaluate()

    assert agent.commands_to("sw_living.relay1") == [{"state": True}]
    assert engine.context().now.tzinfo is not None


def test_dwell_is_zero_in_a_room_nobody_has_entered() -> None:
    engine, _, _, _ = build_house()
    assert engine.context().dwell("living") == 0.0


def test_a_naive_occupied_since_is_read_in_the_clock_s_zone() -> None:
    class NaiveKnowing(FakeOccupancy):
        def occupied_since(self, room: str) -> Optional[datetime]:
            return datetime(2025, 6, 1, 11, 0)  # naive, 60 minutes before NOON

    clock = FakeClock(NOON)
    agent = FakeAgent(
        clock,
        states={"presence_living.temperature": 31.0},
        entities=REFERENCE_ENTITIES,
    )
    occupancy = NaiveKnowing()
    occupancy.set("living", RoomState.OCCUPIED)
    bindings = load_bindings(REFERENCE_CONFIG)
    fan = [r for r in default_rules(bindings) if r.load == "fan_living"][0]
    engine = RuleEngine([fan], bindings=bindings, occupancy=occupancy)
    agent.register("rules", engine)
    engine.start()

    assert engine.context().dwell("living") == pytest.approx(3600.0)
    engine.evaluate()
    assert agent.commands_to("sw_living.relay2") == [{"state": True}]


def test_an_engine_with_no_occupancy_source_believes_nothing() -> None:
    """Before ``start()`` resolves a provider, every room reads empty."""
    clock = FakeClock()
    agent = FakeAgent(
        clock,
        states={"presence_living.illuminance": 40.0},
        entities=REFERENCE_ENTITIES,
    )
    engine = RuleEngine([a_light_rule()])
    agent.register("rules", engine)  # note: start() not called
    engine.evaluate()
    assert agent.commands == []


def test_a_state_trigger_wakes_on_its_own_entity() -> None:
    rule = Rule(
        name="pump_on_float",
        load_kind=LoadKind.PUMP,
        target="utility.pump",
        trigger=Trigger(TriggerKind.STATE, entity="utility.sump_float"),
        conditions=(
            TankLevelBelow("utility.tank_level", 30.0),
            EntityIs("utility.sump_float", True),
        ),
        off_conditions=(TankLevelAbove("utility.tank_level", 95.0),),
        actions=(SetSwitch("utility.pump", True),),
    )
    assert rule.watches("utility.sump_float", {})
    assert not rule.watches("presence_living.pir", {})


def test_everything_can_render_itself_for_a_customer() -> None:
    """The approval screen shows these strings, so they have to exist."""
    described = [
        Occupied("living").describe(),
        Unoccupied("living").describe(),
        DwellAtLeast("living", 180.0).describe(),
        LuxBelow("p.illuminance", 300.0).describe(),
        LuxAbove("p.illuminance", 300.0).describe(),
        TemperatureAbove("p.temperature", 27.0).describe(),
        TankLevelBelow("u.tank_level", 30.0).describe(),
        EntityIs("u.pump_lockout", "none").describe(),
        Between(dtime(5, 30), dtime(7, 0)).describe(),
        SolarNight(9.9, 76.2).describe(),
        ArrivalWithin("bed1", 30.0).describe(),
        LearnedUsage("geyser").describe(),
        SetSwitch("sw.relay1", True).describe(),
        SetSwitch("sw.relay1", False).describe(),
        SetLight("sw.relay1", True, 0.2).describe(),
        SetLight("sw.relay1", False).describe(),
        Trigger(TriggerKind.PRESENCE, room="living").describe(),
        Trigger(TriggerKind.STATE, entity="u.tank_level").describe(),
        Trigger(TriggerKind.SOLAR).describe(),
        Condition().describe(),
        _AnAction().describe(),
    ]
    assert all(text and isinstance(text, str) for text in described)
    assert "20%" in SetLight("sw.relay1", True, 0.2).describe()


class _AnAction(Action):
    target = "sw.relay1"


# ========================================================================= sun


def test_sun_times_match_the_almanac_for_kochi() -> None:
    """Checked against published times, not against our own arithmetic."""
    june = sun_times(date(2025, 6, 1), 9.9312, 76.2673, IST)
    assert june.sunrise is not None and june.sunset is not None
    assert june.sunrise.strftime("%H:%M") == "06:02"
    assert june.sunset.strftime("%H:%M") == "18:42"

    december = sun_times(date(2025, 12, 21), 9.9312, 76.2673, IST)
    assert december.sunrise.strftime("%H:%M") == "06:36"
    assert december.sunset.strftime("%H:%M") == "18:09"

    # Kerala is close to the equator, so the day barely moves: about 67 minutes
    # between the longest day and the shortest. It moves enough, though, that a
    # rule with 18:30 hardcoded would be half an hour wrong twice a year, which
    # is exactly long enough for a customer to notice a dark porch.
    june_length = (june.sunset - june.sunrise).total_seconds()
    december_length = (december.sunset - december.sunrise).total_seconds()
    assert june_length - december_length == pytest.approx(67 * 60, abs=5 * 60)


def test_sun_times_survive_the_polar_cases() -> None:
    midnight_sun = sun_times(date(2025, 6, 21), 78.2, 15.6, timezone.utc)
    assert midnight_sun.always_up and not midnight_sun.always_down
    polar_night = sun_times(date(2025, 12, 21), 78.2, 15.6, timezone.utc)
    assert polar_night.always_down

    condition = SolarNight(78.2, 15.6)
    assert not condition.holds(
        _context({}, now=datetime(2025, 6, 21, 1, 0, tzinfo=timezone.utc))
    )
    assert condition.holds(
        _context({}, now=datetime(2025, 12, 21, 12, 0, tzinfo=timezone.utc))
    )


def test_solar_night_margin_brings_the_lamp_on_early() -> None:
    early = SolarNight(9.9312, 76.2673, margin_minutes=20.0)
    at_1830 = _context({}, now=datetime(2025, 6, 1, 18, 30, tzinfo=IST))
    assert early.holds(at_1830)
    assert not SolarNight(9.9312, 76.2673).holds(at_1830)


# ================================================================== end to end


def test_engine_drives_a_real_device_over_the_native_api() -> None:
    """One pass against the simulator's actual API, not against a fake.

    Everything above talks to a hand-built agent. This talks to the real
    ``APIServer``/``APIClient`` and the real ``VeyvizAgent``, so the UNAVAILABLE
    handling, the entity discovery that decides whether a hold channel exists,
    and the command path are the ones that will ship.
    """
    from sim.clock import VirtualClock
    from veyviz_agent.agent import VeyvizAgent

    switch = APIServer(
        DeviceInfo("veyviz-sw-living", "switch4", "aa:bb", "2025.1.0")
    )
    relay = switch.add("relay1", "Relay1", EntityKind.SWITCH, state=False)
    relay.command_handler = lambda command: relay.publish(bool(command["state"]))
    hold = switch.add("hold1", "Hold1", EntityKind.SWITCH, state=False)
    hold.command_handler = lambda command: hold.publish(bool(command["state"]))

    presence = APIServer(
        DeviceInfo("veyviz-presence-living", "presence", "cc:dd", "2025.1.0")
    )
    lux = presence.add(
        "illuminance", "Illuminance", EntityKind.SENSOR, unit_of_measurement="lx"
    )

    clock = VirtualClock(start=NOON)
    clients = {
        "sw_living": APIClient(switch, clock=clock),
        "presence_living": APIClient(presence, clock=clock),
    }
    for client in clients.values():
        client.connect()

    agent = VeyvizAgent(site="test", clock=clock, config=REFERENCE_CONFIG)
    occupancy = FakeOccupancy()
    agent.register("presence", occupancy)
    bindings = load_bindings(REFERENCE_CONFIG)
    engine = RuleEngine(
        [r for r in default_rules(bindings) if r.target == "sw_living.relay1"],
        bindings=bindings,
    )
    agent.register("rules", engine)
    agent.attach(None, clients)

    assert engine.hold_entity_for(engine.rule("light_living.presence_light")) == (
        "sw_living.hold1"
    )

    # Midday, occupied: the lux push arrives over the wire and nothing switches.
    occupancy.set("living", RoomState.OCCUPIED)
    lux.publish(1150.0)
    assert relay.state is False

    # Dusk.
    lux.publish(40.0)
    assert relay.state is True

    # The customer triple-flips the wall switch; the node publishes the hold.
    relay.publish(False)
    hold.publish(True)
    occupancy.set("living", RoomState.EMPTY)
    clock.advance(120.0)
    engine.evaluate()
    assert relay.state is False
    assert engine.firings(outcome="held")

    # The radio drops. Every cached reading becomes UNAVAILABLE, and a hub that
    # treated that as "dark" would switch the lamp on in the dark house.
    hold.publish(False)
    occupancy.set("living", RoomState.OCCUPIED)
    switch.drop_all("wifi down")
    presence.drop_all("wifi down")
    assert agent.state_of("presence_living.illuminance") is UNAVAILABLE
    engine.evaluate()
    assert relay.state is False

    agent.detach()
