"""Tests for house mode and the intruder rule.

The five tests the build contract names by hand are here under exactly those
names -- ``test_interior_not_armed_in_sleep_mode``,
``test_movement_alone_never_alerts``, ``test_guest_arrival_does_not_alert``,
``test_window_entry_while_armed_alerts`` and ``test_known_phone_suppresses`` --
because they are the policy, and a policy asserted only under a name somebody
invented later is a policy nobody can find.

The three Phase 1 scenarios they correspond to are reproduced here at unit
scale, with the same shape and the same arithmetic:

* ``night_wander_no_alert``  -> :func:`test_movement_alone_never_alerts` and
  :func:`test_interior_not_armed_in_sleep_mode`
* ``guest_arrival_no_alert`` -> :func:`test_guest_arrival_does_not_alert`
* ``window_entry_while_armed_alerts`` -> :func:`test_window_entry_while_armed_alerts`,
  down to the fields the scenario matches on (``armed``, ``bodies_before``,
  ``bodies_after``, ``entry_room``, ``entry_inferred_from``, ``action``).

Two failure modes get extra attention because they are the ones that end a
customer relationship rather than merely annoying somebody: a sleeping house
that re-arms its interior and alerts on a trip to the bathroom, and an armed
house that disarms itself for whoever walks in.
"""

from __future__ import annotations

import ast
import pathlib
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import pytest

from veyviz_agent.house_state import (
    ALERT_TYPE,
    ARMING,
    Aperture,
    ArmZone,
    DEFAULT_AWAY_AFTER_S,
    DEFAULT_SLEEP_AFTER_S,
    EntryEvent,
    HouseStateConfigurationError,
    HouseStateModule,
    Intrusion,
    RESPONSE,
    _apertures_from,
    _next_occurrence,
    _truthy,
    _within,
)
from veyviz_agent.types import Alert, AlertTier, HouseMode, RoomState

# The hub may not import the simulator; a test may, and here it must -- the
# UNAVAILABLE an unread entity produces has to be the real one.
from sim.esphome_api import UNAVAILABLE

IST = timezone(timedelta(hours=5, minutes=30), name="IST")
EVENING = datetime(2025, 6, 14, 21, 0, tzinfo=IST)

HOUSE_STATE_PY = (
    pathlib.Path(__file__).resolve().parents[1] / "veyviz_agent" / "house_state.py"
)


# ------------------------------------------------------------------- fixtures


class FakeClock:
    """Just enough clock to satisfy the module, with time under test control."""

    def __init__(self, start: datetime = EVENING) -> None:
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


class FakeStore:
    """The two store methods this module touches, and nothing else."""

    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        self.config: Dict[str, Any] = dict(config or {})
        self.events: List[Tuple[str, datetime, Dict[str, Any]]] = []

    def get_config(self, key: str, default: Any = None) -> Any:
        return self.config.get(key, default)

    def log_event(self, kind: str, at: datetime, **fields: Any) -> None:
        self.events.append((kind, at, fields))

    def kinds(self) -> List[str]:
        return [kind for kind, _at, _fields in self.events]


class FakeAgent:
    """Stands in for :class:`~veyviz_agent.agent.VeyvizAgent`.

    Exposes only what a module is allowed to use: ``state_of``, ``command``,
    ``raise_alert``, ``every``, ``clock``, ``store``, ``config``, ``modules``.
    No world, no clients.
    """

    def __init__(
        self,
        clock: FakeClock,
        states: Optional[Dict[str, Any]] = None,
        store: Optional[FakeStore] = None,
    ) -> None:
        self.clock = clock
        self.states: Dict[str, Any] = dict(states or {})
        self.store = store
        self.config: Dict[str, Any] = {}
        self.modules: Dict[str, Any] = {}
        self.commands: List[Tuple[str, Dict[str, Any]]] = []
        self.raised: List[Alert] = []

    def state_of(self, key: str) -> Any:
        return self.states.get(key, UNAVAILABLE)

    def command(self, key: str, **command: Any) -> None:  # pragma: no cover
        self.commands.append((key, command))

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

    def alerts_of(self, alert_type: str) -> List[Alert]:
        return [a for a in self.raised if a.type == alert_type]


class FakeOccupancy:
    """A presence module as far as house state is concerned.

    Same three surfaces the real one exposes -- ``rooms``, ``room_state``,
    ``body_count`` -- plus the ``snapshot`` with its bleed counter, which is the
    only evidence a three-node install has about a room with no node in it.
    """

    def __init__(self, rooms: Tuple[str, ...]) -> None:
        self.rooms = rooms
        self.states: Dict[str, RoomState] = {room: RoomState.EMPTY for room in rooms}
        self.bleed: Dict[str, int] = {room: 0 for room in rooms}

    def room_state(self, room: str) -> RoomState:
        return self.states.get(room, RoomState.EMPTY)

    def body_count(self) -> int:
        return sum(
            1 for state in self.states.values() if state is not RoomState.EMPTY
        )

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        return {
            room: {
                "state": self.states[room].value,
                "bleed_rejections": self.bleed[room],
            }
            for room in self.rooms
        }

    # -------------------------------------------------------------- driving

    def set(self, room: str, state: RoomState) -> None:
        self.states[room] = state

    def occupy(self, room: str) -> None:
        self.states[room] = RoomState.OCCUPIED

    def empty(self, room: str) -> None:
        self.states[room] = RoomState.EMPTY

    def bleed_into(self, room: str, times: int = 1) -> None:
        """The radar in ``room`` measured a return behind its partition."""
        self.bleed[room] = self.bleed.get(room, 0) + times


ROOMS = ("living", "kitchen", "bed1", "bed2", "bath1")


def build(
    *,
    clock: Optional[FakeClock] = None,
    states: Optional[Dict[str, Any]] = None,
    store: Optional[FakeStore] = None,
    rooms: Tuple[str, ...] = ROOMS,
    **kwargs: Any,
) -> Tuple[FakeAgent, FakeOccupancy, HouseStateModule]:
    """An agent with a presence stand-in and a started house-state module."""
    clock = clock or FakeClock()
    agent = FakeAgent(clock, states=states, store=store)
    occupancy = FakeOccupancy(rooms)
    agent.modules["presence"] = occupancy
    kwargs.setdefault("bedrooms", ("bed1", "bed2"))
    module = HouseStateModule(**kwargs)
    agent.register("house_state", module)
    module.start()
    return agent, occupancy, module


def settle(module: HouseStateModule, clock: FakeClock, seconds: float) -> None:
    """Advance time in tick-sized steps so the mode timers actually run."""
    step = 30.0
    remaining = float(seconds)
    while remaining > 0:
        clock.advance(min(step, remaining))
        remaining -= step
        module.tick()


# ------------------------------------------------------ the arming policy


def test_arming_policy_is_the_table_in_the_contract() -> None:
    """Four modes, and only the two empty-house ones arm the interior."""
    assert ARMING[HouseMode.HOME_AWAKE] == ()
    assert ARMING[HouseMode.HOME_ASLEEP] == (ArmZone.PERIMETER,)
    assert ArmZone.INTERIOR in ARMING[HouseMode.AWAY]
    assert ArmZone.INTERIOR in ARMING[HouseMode.VACANT]
    # Every mode must have a policy: a mode with no entry would arm nothing by
    # accident, which is the failure that cannot be seen from the outside.
    assert set(ARMING) == set(HouseMode)


def test_interior_not_armed_in_sleep_mode() -> None:
    """HOME_ASLEEP arms the perimeter and ignores the interior completely.

    Not de-prioritised, not thresholded: :meth:`interior_armed` is false and the
    presence inference is refused outright, so a person walking to their own
    bathroom at 2am is incapable of tripping anything.
    """
    clock = FakeClock(datetime(2025, 6, 14, 22, 30, tzinfo=IST))
    agent, occupancy, house = build(clock=clock)

    occupancy.occupy("bed1")
    house.tick()
    settle(house, clock, DEFAULT_SLEEP_AFTER_S + 60)
    assert house.mode is HouseMode.HOME_ASLEEP

    assert house.armed is True
    assert house.perimeter_armed is True
    assert house.interior_armed is False
    assert house.is_armed_for_room("living") is False
    assert house.is_armed_for_room("bed1") is False

    # 02:10. Amma gets up. The living room fills, the count rises, and the
    # interior is not evidence of anything.
    clock.advance(3 * 3600)
    occupancy.occupy("living")
    house.note_presence("living", RoomState.OCCUPIED)
    assert house.bodies == 2
    assert agent.alerts_of(ALERT_TYPE) == []
    assert house.mode is HouseMode.HOME_ASLEEP


def test_movement_alone_never_alerts() -> None:
    """The night wander, at unit scale: four room changes, no entry, no alert.

    The count does move -- amma leaving bed1 for the kitchen makes two rooms
    non-empty where one was -- which is exactly why the rule needs both terms.
    Nothing came through the envelope, so nothing is raised.
    """
    clock = FakeClock(datetime(2025, 6, 14, 22, 30, tzinfo=IST))
    agent, occupancy, house = build(clock=clock)
    occupancy.occupy("bed1")
    house.tick()
    settle(house, clock, DEFAULT_SLEEP_AFTER_S + 60)
    assert house.mode is HouseMode.HOME_ASLEEP

    clock.advance(3 * 3600 + 2400)  # 02:10
    for room in ("bath1", "kitchen", "living"):
        occupancy.occupy(room)
        house.note_presence(room, RoomState.OCCUPIED)
        clock.advance(120)
        occupancy.empty(room)
        house.note_presence(room, RoomState.EMPTY)

    assert agent.alerts_of(ALERT_TYPE) == []
    assert house.intrusion is None
    assert house.entries() == ()


def test_movement_in_an_armed_empty_house_alone_still_does_not_alert() -> None:
    """Even AWAY, a room churning between states with no new body is silence.

    A radar losing a still target and finding it again walks a room
    OCCUPIED -> GRACE -> OCCUPIED. The count never rises, so there is nothing to
    infer an entry from and nothing to say.
    """
    clock = FakeClock()
    agent, occupancy, house = build(clock=clock)
    occupancy.occupy("living")
    house.tick()
    house.set_mode(HouseMode.AWAY, why="the owner armed the house from the app")

    for state in (RoomState.GRACE, RoomState.OCCUPIED, RoomState.GRACE):
        clock.advance(60)
        occupancy.set("living", state)
        house.note_presence("living", state)

    assert house.bodies == 1
    assert agent.alerts_of(ALERT_TYPE) == []


def test_guest_arrival_does_not_alert() -> None:
    """A guest at an occupied, unarmed house: every term but arming is present.

    The front door opens, the body count goes 1 -> 2, and three people then move
    about for ninety minutes. Nothing is raised, because the residents never
    said they were not expecting anybody.
    """
    clock = FakeClock(datetime(2025, 6, 14, 19, 0, tzinfo=IST))
    agent, occupancy, house = build(
        clock=clock,
        apertures=(Aperture("front_door", "gate.front_door_contact", room="living"),),
    )
    occupancy.occupy("living")
    house.tick()
    assert house.mode is HouseMode.HOME_AWAKE
    assert house.armed is False

    # 19:40 -- the door opens and a body the house has never seen walks in.
    clock.advance(40 * 60)
    house.on_state("gate.front_door_contact", True)
    clock.advance(10)
    occupancy.occupy("kitchen")
    house.note_presence("kitchen", RoomState.OCCUPIED)
    assert house.bodies == 2

    # 19:45 to 21:10 -- movement, in quantity, in four rooms.
    for room in ("bath1", "living", "kitchen", "living"):
        clock.advance(15 * 60)
        occupancy.occupy(room)
        house.note_presence(room, RoomState.OCCUPIED)

    assert agent.alerts_of(ALERT_TYPE) == []
    # The entry was still recorded. The house saw it; it simply had no standing
    # to act on it, and an owner asking "did the door open" deserves a yes.
    assert [entry.aperture for entry in house.entries()] == ["front_door"]


def test_window_entry_while_armed_alerts() -> None:
    """Empty, armed, and the count goes nought to one. Exactly one notification.

    The alert carries every term of the rule, including the fields the scenario
    matches on, and names ``bed2`` -- a room with no node of its own -- because
    the bed1 radar placed a return behind the partition first.
    """
    clock = FakeClock()
    agent, occupancy, house = build(clock=clock, beyond_partition={"bed1": "bed2"})

    # 21:00 to 21:22: the family have gone and the house arms itself.
    settle(house, clock, DEFAULT_AWAY_AFTER_S + 120)
    assert house.mode is HouseMode.AWAY
    assert house.armed is True
    assert house.interior_armed is True
    assert agent.alerts_of(ALERT_TYPE) == []

    # 23:40:20 -- he is in bed2. The only sensor with any claim on that room is
    # the bed1 radar reaching through plasterboard, which presence rejects as
    # occupancy and counts as a bleed.
    clock.advance(2 * 3600)
    occupancy.bleed_into("bed1", 4)
    house.tick()
    assert house.bodies == 0
    assert agent.alerts_of(ALERT_TYPE) == []

    # 23:42:30 -- he steps into bed1 and the house finally has him.
    clock.advance(150)
    occupancy.occupy("bed1")
    house.note_presence("bed1", RoomState.OCCUPIED)

    alerts = agent.alerts_of(ALERT_TYPE)
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.tier is AlertTier.SAFETY
    fields = alert.as_dict()
    assert fields["armed"] is True
    assert fields["bodies_before"] == 0
    assert fields["bodies_after"] == 1
    assert fields["entry_room"] == "bed2"
    assert fields["entry_inferred_from"] == "presence"
    assert fields["action"] == RESPONSE == "notify"
    assert "siren" not in alert.message.lower()

    # He walks through three more rooms and trips every sensor in the house.
    for room in ("living", "kitchen", "bath1"):
        clock.advance(300)
        occupancy.occupy(room)
        house.note_presence(room, RoomState.OCCUPIED)
    assert len(agent.alerts_of(ALERT_TYPE)) == 1
    assert house.intrusion is not None


def test_known_phone_suppresses() -> None:
    """The same entry, with a handset the house knows on the network.

    Suppressed, recorded, and not pushed -- and the mode is untouched, because a
    phone is evidence and not an act.
    """
    clock = FakeClock()
    agent, occupancy, house = build(
        clock=clock,
        states={"gate.known_phone": True},
        known_phone_entities=("gate.known_phone",),
    )
    house.set_mode(HouseMode.AWAY, why="armed from the app")

    occupancy.occupy("bed1")
    house.note_presence("bed1", RoomState.OCCUPIED)

    assert agent.alerts_of(ALERT_TYPE) == []
    assert len(house.suppressions()) == 1
    suppression = house.suppressions()[0]
    assert "recognises" in suppression.why
    assert suppression.bodies_before == 0 and suppression.bodies_after == 1
    assert house.mode is HouseMode.AWAY


def test_an_unknown_phone_entity_reads_as_absent() -> None:
    """An entity the hub has never had a state for suppresses nothing.

    UNAVAILABLE is not "a phone is here". Silence beats a wrong number in the
    direction that matters: an unreadable sensor must not disable the alarm.
    """
    clock = FakeClock()
    agent, occupancy, house = build(
        clock=clock, known_phone_entities=("gate.known_phone",)
    )
    house.set_mode(HouseMode.AWAY)
    occupancy.occupy("bed1")
    house.note_presence("bed1", RoomState.OCCUPIED)
    assert len(agent.alerts_of(ALERT_TYPE)) == 1


# ------------------------------------------------------------ mode machine


def test_away_after_twenty_minutes_of_nobody() -> None:
    """Zero bodies for twenty minutes, and not a second sooner."""
    clock = FakeClock()
    agent, occupancy, house = build(clock=clock)
    occupancy.occupy("living")
    house.tick()
    assert house.mode is HouseMode.HOME_AWAKE

    occupancy.empty("living")
    house.note_presence("living", RoomState.EMPTY)
    settle(house, clock, DEFAULT_AWAY_AFTER_S - 120)
    assert house.mode is HouseMode.HOME_AWAKE
    settle(house, clock, 180)
    assert house.mode is HouseMode.AWAY
    assert house.armed is True


def test_sleep_needs_every_body_in_a_bedroom_for_thirty_minutes() -> None:
    """Bedroom-only occupancy, sustained. Somebody up in the living room is not sleep."""
    clock = FakeClock(datetime(2025, 6, 14, 22, 30, tzinfo=IST))
    agent, occupancy, house = build(clock=clock)

    occupancy.occupy("bed1")
    occupancy.occupy("living")
    house.tick()
    settle(house, clock, DEFAULT_SLEEP_AFTER_S + 60)
    assert house.mode is HouseMode.HOME_AWAKE

    occupancy.empty("living")
    house.note_presence("living", RoomState.EMPTY)
    settle(house, clock, DEFAULT_SLEEP_AFTER_S - 120)
    assert house.mode is HouseMode.HOME_AWAKE
    settle(house, clock, 180)
    assert house.mode is HouseMode.HOME_ASLEEP


def test_sleeping_house_never_decides_everybody_left() -> None:
    """The radar loses two still sleepers and the house stays asleep.

    There is no HOME_ASLEEP -> AWAY edge. If there were, the interior would
    re-arm at 3am and the first person out of bed would be an intruder.
    """
    clock = FakeClock(datetime(2025, 6, 14, 22, 30, tzinfo=IST))
    agent, occupancy, house = build(clock=clock)
    occupancy.occupy("bed1")
    house.tick()
    settle(house, clock, DEFAULT_SLEEP_AFTER_S + 60)
    assert house.mode is HouseMode.HOME_ASLEEP

    occupancy.empty("bed1")
    house.note_presence("bed1", RoomState.EMPTY)
    settle(house, clock, DEFAULT_AWAY_AFTER_S * 2)
    assert house.mode is HouseMode.HOME_ASLEEP
    assert house.interior_armed is False

    # And the person who gets up an hour later is still not an intruder.
    occupancy.occupy("bath1")
    house.note_presence("bath1", RoomState.OCCUPIED)
    assert agent.alerts_of(ALERT_TYPE) == []


def test_sleeping_house_wakes_at_its_waking_hour() -> None:
    """06:00 the following morning, not 06:00 by string comparison tonight."""
    clock = FakeClock(datetime(2025, 6, 14, 23, 5, tzinfo=IST))
    agent, occupancy, house = build(clock=clock, wake_at="06:00")
    house.set_mode(HouseMode.HOME_ASLEEP, why="everybody went to bed")

    clock.advance(3600)
    house.tick()
    assert house.mode is HouseMode.HOME_ASLEEP

    clock.advance(6 * 3600)  # 06:05
    house.tick()
    assert house.mode is HouseMode.HOME_AWAKE
    assert house.armed is False


def test_sleep_window_puts_an_occupied_house_to_sleep_without_the_dwell() -> None:
    """The 'or learned' half: inside a known sleep window, occupancy is sleep."""
    clock = FakeClock(datetime(2025, 6, 14, 23, 0, tzinfo=IST))
    agent, occupancy, house = build(clock=clock, sleep_window=["22:30", "06:00"])
    occupancy.occupy("living")
    house.tick()
    assert house.mode is HouseMode.HOME_ASLEEP
    # A stated window is also a stated waking hour.
    assert house.wake_at == dtime(6, 0)


def test_learned_sleep_window_comes_from_the_store() -> None:
    """A learned bedtime overrides the shipped default, and a broken one does not."""
    store = FakeStore({"house_state.sleep_window": ["21:00", "05:00"]})
    clock = FakeClock(datetime(2025, 6, 14, 21, 30, tzinfo=IST))
    agent, occupancy, house = build(clock=clock, store=store)
    assert house.sleep_window == (dtime(21, 0), dtime(5, 0))
    assert house.wake_at == dtime(5, 0)

    broken = FakeStore({"house_state.sleep_window": ["half past nine", "05:00"]})
    _agent, _occ, other = build(store=broken)
    assert other.sleep_window is None


def test_away_becomes_vacant_after_days() -> None:
    clock = FakeClock()
    agent, occupancy, house = build(clock=clock, vacant_after_s=3600.0)
    house.set_mode(HouseMode.AWAY, why="armed from the app")
    settle(house, clock, 3700)
    assert house.mode is HouseMode.VACANT
    assert house.vacant is True
    assert house.interior_armed is True


def test_armed_house_does_not_disarm_because_somebody_arrived() -> None:
    """An intruder must not be able to disarm the alarm by existing."""
    clock = FakeClock()
    agent, occupancy, house = build(clock=clock)
    house.set_mode(HouseMode.AWAY, why="armed from the app")
    occupancy.occupy("living")
    house.note_presence("living", RoomState.OCCUPIED)
    assert house.mode is HouseMode.AWAY
    assert house.armed is True
    assert house.occupied is True


def test_authorised_return_disarms_and_clears_the_intrusion() -> None:
    """A fob at the door is an act, not an observation, so it disarms."""
    clock = FakeClock()
    agent, occupancy, house = build(clock=clock)
    house.set_mode(HouseMode.AWAY, why="armed from the app")
    occupancy.occupy("living")
    house.note_presence("living", RoomState.OCCUPIED)
    assert house.intrusion is not None

    house.note_authorised("raju")
    assert house.mode is HouseMode.HOME_AWAKE
    assert house.armed is False
    assert house.intrusion is None


def test_authorisation_suppresses_the_entry_that_follows_it() -> None:
    """The caretaker taps his fob and then opens the door."""
    clock = FakeClock()
    agent, occupancy, house = build(clock=clock, authorisation_s=900.0)
    house.set_mode(HouseMode.VACANT, why="the family are away for a month")
    house.note_authorised("raju")
    # Authorising disarms, so re-arm the way a caretaker visit really goes: the
    # house is put back to vacant and he is still vouched for.
    house.set_mode(HouseMode.VACANT, why="back to vacant")

    clock.advance(60)
    occupancy.occupy("living")
    house.note_presence("living", RoomState.OCCUPIED)
    assert agent.alerts_of(ALERT_TYPE) == []
    assert "raju" in house.suppressions()[0].why

    # He leaves. Half an hour later the vouching has expired and the next body
    # to appear in the empty house is nobody the hub can account for.
    clock.advance(1800)
    occupancy.empty("living")
    house.note_presence("living", RoomState.EMPTY)
    occupancy.occupy("kitchen")
    house.note_presence("kitchen", RoomState.OCCUPIED)
    assert len(agent.alerts_of(ALERT_TYPE)) == 1


def test_scheduled_arrival_suppresses() -> None:
    """Somebody the house was told to expect is not an intruder."""
    clock = FakeClock()
    agent, occupancy, house = build(clock=clock)
    house.set_mode(HouseMode.AWAY, why="armed from the app")
    arrival = house.expect_arrival(clock.now + timedelta(minutes=10), who="raju")
    assert house.expected_arrivals() == (arrival,)

    clock.advance(600)
    occupancy.occupy("living")
    house.note_presence("living", RoomState.OCCUPIED)
    assert agent.alerts_of(ALERT_TYPE) == []
    assert "raju was expected" in house.suppressions()[0].why


def test_scheduled_arrival_does_not_cover_the_following_night() -> None:
    clock = FakeClock()
    agent, occupancy, house = build(clock=clock)
    house.set_mode(HouseMode.AWAY, why="armed from the app")
    house.expect_arrival(clock.now + timedelta(minutes=10), who="raju")

    clock.advance(6 * 3600)
    occupancy.occupy("bed1")
    house.note_presence("bed1", RoomState.OCCUPIED)
    assert len(agent.alerts_of(ALERT_TYPE)) == 1


# ------------------------------------------------------------ entry sources


def test_contact_entry_plus_a_count_rise_alerts_while_asleep() -> None:
    """The burglary the sleep mode must still catch: the perimeter is armed.

    Two people asleep in bed1, a door contact opens, and the count goes two to
    three. The interior is ignored; the envelope is not.
    """
    clock = FakeClock(datetime(2025, 6, 14, 22, 30, tzinfo=IST))
    agent, occupancy, house = build(
        clock=clock,
        apertures=(Aperture("front_door", "gate.front_door_contact", room="living"),),
    )
    occupancy.occupy("bed1")
    house.tick()
    settle(house, clock, DEFAULT_SLEEP_AFTER_S + 60)
    assert house.mode is HouseMode.HOME_ASLEEP

    house.on_state("gate.front_door_contact", "ON")
    assert agent.alerts_of(ALERT_TYPE) == []  # an opening alone is not enough

    clock.advance(30)
    occupancy.occupy("living")
    house.note_presence("living", RoomState.OCCUPIED)

    alerts = agent.alerts_of(ALERT_TYPE)
    assert len(alerts) == 1
    fields = alerts[0].as_dict()
    assert fields["entry_inferred_from"] == "contact"
    assert fields["aperture"] == "front_door"
    assert fields["entry_room"] == "living"
    assert fields["bodies_before"] == 1 and fields["bodies_after"] == 2


def test_an_aperture_alerts_on_the_opening_edge_only() -> None:
    """A contact republishing its state is not a second door opening."""
    clock = FakeClock()
    agent, occupancy, house = build(
        clock=clock,
        apertures=(Aperture("front_door", "gate.front_door_contact"),),
    )
    house.on_state("gate.front_door_contact", True)
    house.on_state("gate.front_door_contact", True)
    house.on_state("gate.front_door_contact", False)
    house.on_state("gate.front_door_contact", UNAVAILABLE)
    assert len(house.entries()) == 1
    # An entity nobody declared is ignored rather than guessed at.
    house.on_state("sw_living.relay1", True)
    assert len(house.entries()) == 1


def test_a_stale_entry_expires_before_the_count_rises() -> None:
    """A window left open at six is not the reason a body appears at midnight."""
    clock = FakeClock()
    agent, occupancy, house = build(clock=clock, entry_window_s=300.0)
    occupancy.occupy("bed1")
    house.tick()
    house.set_mode(HouseMode.AWAY, why="armed from the app")

    house.note_entry("living", source="contact", aperture="front_door")
    settle(house, clock, 600)
    occupancy.occupy("living")
    house.note_presence("living", RoomState.OCCUPIED)
    assert agent.alerts_of(ALERT_TYPE) == []


def test_inference_refuses_an_occupied_house() -> None:
    """Two to three, with no contact fitted, is a family spreading out.

    Phase 1 cannot tell that from a visitor, so it says nothing. This is the
    guard that keeps the 2am wander quiet even if the house were armed AWAY by
    mistake.
    """
    clock = FakeClock()
    agent, occupancy, house = build(clock=clock)
    occupancy.occupy("bed1")
    house.tick()
    house.set_mode(HouseMode.AWAY, why="armed from the app")

    occupancy.occupy("living")
    house.note_presence("living", RoomState.OCCUPIED)
    assert agent.alerts_of(ALERT_TYPE) == []


def test_vacant_alerts_on_an_opening_with_no_body_behind_it() -> None:
    """Maximum means an envelope that reads open is worth a word on its own."""
    clock = FakeClock()
    agent, occupancy, house = build(clock=clock)
    house.set_mode(HouseMode.VACANT, why="the family are in the Gulf")

    payload = house.note_entry("living", source="contact", aperture="front_door")
    assert payload is not None
    assert payload["bodies_before"] == payload["bodies_after"] == 0
    assert payload["action"] == "notify"
    # The same opening in an away house waits for a body.
    house.clear_intrusion()
    house.set_mode(HouseMode.AWAY, why="the family are back next door")
    house.note_entry("living", source="contact", aperture="front_door")
    assert len(agent.alerts_of(ALERT_TYPE)) == 1


def test_an_entry_never_disarms_the_house() -> None:
    """Opening a door is not an authorisation, in any mode."""
    clock = FakeClock()
    agent, occupancy, house = build(clock=clock)
    house.set_mode(HouseMode.HOME_ASLEEP, why="everybody went to bed")
    house.note_entry("living", source="contact", aperture="front_door")
    assert house.mode is HouseMode.HOME_ASLEEP
    assert house.perimeter_armed is True


def test_one_intrusion_is_one_alert_until_it_is_cleared() -> None:
    clock = FakeClock()
    agent, occupancy, house = build(clock=clock)
    house.set_mode(HouseMode.AWAY, why="armed from the app")
    occupancy.occupy("bed1")
    house.note_presence("bed1", RoomState.OCCUPIED)
    assert len(agent.alerts_of(ALERT_TYPE)) == 1

    occupancy.empty("bed1")
    house.note_presence("bed1", RoomState.EMPTY)
    occupancy.occupy("living")
    house.note_presence("living", RoomState.OCCUPIED)
    assert len(agent.alerts_of(ALERT_TYPE)) == 1

    house.clear_intrusion()
    assert house.intrusion is None
    occupancy.empty("living")
    house.note_presence("living", RoomState.EMPTY)
    occupancy.occupy("kitchen")
    house.note_presence("kitchen", RoomState.OCCUPIED)
    assert len(agent.alerts_of(ALERT_TYPE)) == 2


def test_attribution_falls_back_to_the_room_that_went_occupied() -> None:
    """Without a described partition, the alert names where the hub had them."""
    clock = FakeClock()
    agent, occupancy, house = build(clock=clock, beyond_partition={"bed1": "bed2"})
    house.set_mode(HouseMode.AWAY, why="armed from the app")
    occupancy.occupy("living")
    house.note_presence("living", RoomState.OCCUPIED)
    assert agent.alerts_of(ALERT_TYPE)[0].as_dict()["entry_room"] == "living"


def test_a_stale_bleed_count_is_not_a_sighting() -> None:
    """A hub restarting beside a node with a lifetime bleed count says nothing.

    Only an increase observed by this process is evidence, and the alert names
    bed1 -- where the body actually was -- rather than bed2.
    """
    clock = FakeClock()
    agent = FakeAgent(clock)
    occupancy = FakeOccupancy(ROOMS)
    occupancy.bleed_into("bed1", 400)
    agent.modules["presence"] = occupancy
    house = HouseStateModule(bedrooms=("bed1", "bed2"), beyond_partition={"bed1": "bed2"})
    agent.register("house_state", house)
    house.start()
    house.set_mode(HouseMode.AWAY, why="armed from the app")

    occupancy.occupy("bed1")
    house.note_presence("bed1", RoomState.OCCUPIED)
    assert agent.alerts_of(ALERT_TYPE)[0].as_dict()["entry_room"] == "bed1"


def test_first_reading_is_not_an_arrival() -> None:
    """A hub restarting into an occupied armed house has not seen anybody arrive."""
    clock = FakeClock()
    agent = FakeAgent(clock)
    occupancy = FakeOccupancy(ROOMS)
    occupancy.occupy("living")
    agent.modules["presence"] = occupancy
    house = HouseStateModule(initial_mode="away")
    agent.register("house_state", house)
    house.start()
    assert house.bodies == 1
    assert agent.alerts_of(ALERT_TYPE) == []


# ------------------------------------------------------------- module wiring


def test_module_finds_its_occupancy_source_by_duck_typing() -> None:
    clock = FakeClock()
    agent, occupancy, house = build(clock=clock)
    assert house._occupancy is occupancy
    # And with nothing to read, the house believes in nobody rather than
    # inventing an occupant.
    bare_agent = FakeAgent(clock)
    bare = HouseStateModule()
    bare_agent.register("house_state", bare)
    bare.start()
    assert bare.bodies == 0
    assert bare.mode is HouseMode.HOME_AWAKE


def test_an_occupancy_source_with_only_room_state_still_counts() -> None:
    """The count falls back to non-empty rooms when nothing offers ``body_count``.

    A lower bound derived the same way the presence module derives it, so a
    partial occupancy source degrades to a smaller answer rather than to none.
    """

    class Minimal:
        def __init__(self) -> None:
            self.states: Dict[str, RoomState] = {}

        def room_state(self, room: str) -> RoomState:
            return self.states.get(room, RoomState.EMPTY)

    clock = FakeClock()
    agent = FakeAgent(clock)
    minimal = Minimal()
    agent.modules["presence"] = minimal
    house = HouseStateModule(rooms=("living", "bed1"))
    agent.register("house_state", house)
    house.start()
    assert house.bodies == 0

    minimal.states["living"] = RoomState.OCCUPIED
    house.tick()
    assert house.bodies == 1
    assert house.snapshot()["rooms"] == {"living": "occupied", "bed1": "empty"}


def test_a_known_phone_push_is_re_evaluated() -> None:
    """A handset appearing on the network is a state push like any other."""
    clock = FakeClock()
    agent, occupancy, house = build(
        clock=clock, known_phone_entities=("gate.known_phone",)
    )
    house.set_mode(HouseMode.AWAY, why="armed from the app")
    agent.states["gate.known_phone"] = True
    house.on_state("gate.known_phone", True)
    assert house.mode is HouseMode.AWAY  # evidence, not an act: it does not disarm

    occupancy.occupy("living")
    house.note_presence("living", RoomState.OCCUPIED)
    assert agent.alerts_of(ALERT_TYPE) == []


def test_a_presence_module_registered_later_is_still_found() -> None:
    """Registration order is not policy, so it must not decide what the house sees."""
    clock = FakeClock()
    agent = FakeAgent(clock)
    house = HouseStateModule()
    agent.register("house_state", house)
    house.start()
    assert house.bodies == 0

    occupancy = FakeOccupancy(ROOMS)
    occupancy.occupy("living")
    agent.modules["presence"] = occupancy
    house.tick()
    assert house.bodies == 1


def test_start_schedules_a_tick_and_stop_cancels_it() -> None:
    clock = FakeClock()
    agent, occupancy, house = build(clock=clock, tick_s=15.0)
    assert clock.periodic and clock.periodic[0][0] == 15.0
    house.stop()
    assert clock.cancelled
    # Stopping twice is not an error; a hub shutting down does it more than once.
    house.stop()


def test_mode_changes_reach_the_store_and_the_other_modules() -> None:
    class Listener:
        def __init__(self) -> None:
            self.modes: List[HouseMode] = []

        def note_house_mode(self, mode: HouseMode) -> None:
            self.modes.append(mode)

    class Rude:
        def note_house_mode(self, mode: HouseMode) -> None:
            raise RuntimeError("a downstream module blew up")

    store = FakeStore()
    clock = FakeClock()
    agent, occupancy, house = build(clock=clock, store=store)
    listener = Listener()
    agent.modules["listener"] = listener
    agent.modules["rude"] = Rude()

    house.set_mode(HouseMode.AWAY, why="armed from the app")
    assert listener.modes == [HouseMode.AWAY]
    assert "house.mode" in store.kinds()
    # Setting the mode it is already in is not a change.
    house.set_mode(HouseMode.AWAY)
    assert listener.modes == [HouseMode.AWAY]


def test_on_mode_change_callback_fires() -> None:
    seen: List[str] = []
    clock = FakeClock()
    agent, occupancy, house = build(
        clock=clock, on_mode_change=lambda change: seen.append(change.mode.value)
    )
    house.set_mode(HouseMode.AWAY)
    house.disarm()
    assert seen == ["away", "home_awake"]


def test_events_are_logged_for_the_owner_to_read_back() -> None:
    store = FakeStore()
    clock = FakeClock()
    agent, occupancy, house = build(clock=clock, store=store)
    house.set_mode(HouseMode.AWAY, why="armed from the app")
    house.note_entry("living", source="contact", aperture="front_door")
    occupancy.occupy("living")
    house.note_presence("living", RoomState.OCCUPIED)
    kinds = store.kinds()
    assert "house.entry" in kinds
    assert "house.intruder" in kinds
    house.note_authorised("raju")
    assert "house.authorised" in store.kinds()


def test_snapshot_describes_the_whole_house() -> None:
    clock = FakeClock()
    agent, occupancy, house = build(clock=clock)
    occupancy.occupy("living")
    house.tick()
    house.set_mode(HouseMode.AWAY, why="armed from the app")
    snapshot = house.snapshot()
    assert snapshot["mode"] == "away"
    assert snapshot["armed"] is True
    assert sorted(snapshot["zones"]) == ["interior", "perimeter"]
    assert snapshot["rooms"]["living"] == "occupied"
    assert snapshot["bedrooms"] == ["bed1", "bed2"]
    assert snapshot["intrusion"] is None
    assert repr(house).startswith("<HouseStateModule away")


def test_module_survives_a_presence_snapshot_that_raises() -> None:
    class Broken(FakeOccupancy):
        def snapshot(self) -> Dict[str, Dict[str, Any]]:
            raise RuntimeError("no")

    clock = FakeClock()
    agent = FakeAgent(clock)
    occupancy = Broken(ROOMS)
    agent.modules["presence"] = occupancy
    house = HouseStateModule(beyond_partition={"bed1": "bed2"})
    agent.register("house_state", house)
    house.start()
    house.tick()
    assert house.mode is HouseMode.HOME_AWAKE


# -------------------------------------------------------------- configuration


def test_from_config_reads_the_site_description() -> None:
    config = {
        "house_state": {
            "bedrooms": ["bed1", "bed2"],
            "beyond_partition": {"bed1": "bed2"},
            "sleep_window": ["22:30", "06:00"],
            "apertures": {
                "front_door": {"entity": "gate.front_door_contact", "room": "living"},
                "bed2_window": "sw_bed1.window_contact",
            },
            "known_phone_entities": ["gate.known_phone"],
            "away_after_s": 900,
        }
    }
    house = HouseStateModule.from_config(config)
    assert house.bedrooms == ("bed1", "bed2")
    assert house.away_after_s == 900.0
    assert house.beyond_partition == {"bed1": "bed2"}
    assert {a.name for a in house.apertures} == {"front_door", "bed2_window"}
    assert house.apertures[0].room == "living"
    assert house.apertures[1].room is None
    # A site with no section at all is a valid site.
    assert HouseStateModule.from_config({}).bedrooms == ()


def test_from_config_refuses_an_unknown_setting() -> None:
    with pytest.raises(HouseStateConfigurationError) as exc:
        HouseStateModule.from_config({"house_state": {"bedroom": ["bed1"]}})
    assert "bedroom" in str(exc.value)


@pytest.mark.parametrize(
    "spec",
    [
        {"front_door": {"room": "living"}},
        {"front_door": 17},
        ["front_door"],
        {"front_door": {"entity": "gate.x", "colour": "blue"}},
    ],
)
def test_apertures_that_cannot_be_read_are_refused(spec: Any) -> None:
    with pytest.raises(HouseStateConfigurationError):
        _apertures_from(spec)


def test_bad_times_and_modes_are_refused_at_load_time() -> None:
    with pytest.raises(HouseStateConfigurationError):
        HouseStateModule(wake_at="tea time")
    with pytest.raises(HouseStateConfigurationError):
        HouseStateModule(wake_at="25:00")
    with pytest.raises(HouseStateConfigurationError):
        HouseStateModule(sleep_window=["22:30"])
    with pytest.raises(HouseStateConfigurationError):
        HouseStateModule(initial_mode="holiday")
    with pytest.raises(HouseStateConfigurationError):
        HouseStateModule(away_after_s=0)


def test_helpers() -> None:
    """The small readers, checked directly because everything else rests on them."""
    assert _truthy(True) and _truthy("ON") and _truthy(1) and _truthy("open")
    assert not _truthy(UNAVAILABLE)
    assert not _truthy(float("nan"))
    assert not _truthy(None)
    assert not _truthy(0.0)

    midnight_crossing = (dtime(22, 30), dtime(6, 0))
    assert _within(datetime(2025, 6, 14, 23, 0, tzinfo=IST), midnight_crossing)
    assert _within(datetime(2025, 6, 15, 5, 0, tzinfo=IST), midnight_crossing)
    assert not _within(datetime(2025, 6, 15, 12, 0, tzinfo=IST), midnight_crossing)
    daytime = (dtime(9, 0), dtime(17, 0))
    assert _within(datetime(2025, 6, 15, 12, 0, tzinfo=IST), daytime)
    assert not _within(datetime(2025, 6, 15, 20, 0, tzinfo=IST), daytime)

    asleep_at = datetime(2025, 6, 14, 23, 5, tzinfo=IST)
    assert _next_occurrence(asleep_at, dtime(6, 0)) == datetime(
        2025, 6, 15, 6, 0, tzinfo=IST
    )
    assert _next_occurrence(asleep_at, dtime(23, 30)) == datetime(
        2025, 6, 14, 23, 30, tzinfo=IST
    )


def test_intrusion_message_reads_like_a_sentence() -> None:
    entry = EntryEvent(at=EVENING, room="bed2", source="presence")
    intrusion = Intrusion(
        at=EVENING,
        mode=HouseMode.AWAY,
        entry=entry,
        bodies_before=0,
        bodies_after=1,
    )
    message = intrusion.message()
    assert "bed2" in message and "0 to 1" in message and "away" in message
    assert intrusion.as_dict()["entry_at"] == EVENING
    observed = EntryEvent(at=EVENING, room=None, source="contact", aperture="front_door")
    assert observed.observed is True
    assert "contact on the envelope" in Intrusion(
        at=EVENING,
        mode=HouseMode.VACANT,
        entry=observed,
        bodies_before=0,
        bodies_after=0,
    ).message()


# ----------------------------------------------------------------- end to end


def test_window_entry_end_to_end_through_the_real_api_and_presence() -> None:
    """The whole path, with nothing faked below this module.

    A real :class:`~veyviz_agent.agent.VeyvizAgent` on a real virtual clock, a
    real presence stack reading a real ``APIServer`` over a real ``APIClient``,
    and the two modules finding each other by duck typing exactly as they do on
    a hub. The fakes above prove the policy; this proves the wiring -- that the
    count the alert quotes came off an entity that a device published.
    """
    from sim.clock import VirtualClock
    from sim.esphome_api import APIClient, APIServer, DeviceInfo, EntityKind

    from veyviz_agent.agent import VeyvizAgent
    from veyviz_agent.presence import PresenceModule, ZoneConfig

    clock = VirtualClock(start=datetime(2025, 6, 14, 21, 0, tzinfo=IST))
    server = APIServer(
        DeviceInfo(
            name="presence_bed1",
            model="veyviz-presence",
            mac_address="aa:bb:cc:dd:ee:01",
            esphome_version="2025.7.0",
        )
    )
    for object_id, kind in (
        ("pir", EntityKind.BINARY_SENSOR),
        ("mmwave_presence", EntityKind.BINARY_SENSOR),
        ("mmwave_moving", EntityKind.BINARY_SENSOR),
        ("mmwave_still", EntityKind.BINARY_SENSOR),
        ("mmwave_moving_distance", EntityKind.SENSOR),
        ("mmwave_still_distance", EntityKind.SENSOR),
        ("mmwave_detection_distance", EntityKind.SENSOR),
        ("mmwave_moving_energy", EntityKind.SENSOR),
        ("mmwave_still_energy", EntityKind.SENSOR),
    ):
        server.add(object_id, object_id.replace("_", " ").title(), kind)
    client = APIClient(server, clock=clock)
    client.connect()

    agent = VeyvizAgent(site="kochi", clock=clock)
    agent.register(
        "presence",
        PresenceModule(
            [ZoneConfig(room="bed1", device="presence_bed1", cutoff_cm=420.0)]
        ),
    )
    house = agent.register(
        "house_state",
        HouseStateModule(bedrooms=("bed1",), beyond_partition={"bed1": "bed2"}),
    )
    agent.attach(clients={"presence_bed1": client})

    # Twenty-two minutes of an empty house and it arms itself.
    clock.advance(DEFAULT_AWAY_AFTER_S + 120)
    assert house.mode is HouseMode.AWAY
    assert agent.alerts_of(ALERT_TYPE) == []

    # 23:40 -- a still return at 499 cm in a 420 cm room. That is bed2, through
    # the partition, and presence refuses it as occupancy of bed1.
    clock.advance(2 * 3600)
    server.entity("mmwave_presence").publish(True)
    server.entity("mmwave_still").publish(True)
    server.entity("mmwave_still_distance").publish(499.0)
    server.entity("mmwave_still_energy").publish(64.0)
    clock.advance(60)
    assert house.bodies == 0
    assert agent.alerts_of(ALERT_TYPE) == []

    # 23:42 -- he steps into bed1 and the PIR, which cannot see through a wall,
    # confirms a body in this room.
    server.entity("mmwave_still_distance").publish(280.0)
    server.entity("pir").publish(True)
    clock.advance(1)

    alerts = agent.alerts_of(ALERT_TYPE)
    assert len(alerts) == 1
    assert alerts[0]["armed"] is True
    assert alerts[0]["bodies_before"] == 0
    assert alerts[0]["bodies_after"] == 1
    assert alerts[0]["entry_room"] == "bed2"
    assert alerts[0]["entry_inferred_from"] == "presence"
    assert alerts[0]["action"] == "notify"
    assert alerts[0]["tier"] == AlertTier.SAFETY.value

    # And a dropped connection does not re-raise it: UNAVAILABLE is not a body.
    server.drop_all("wifi")
    clock.advance(600)
    assert len(agent.alerts_of(ALERT_TYPE)) == 1
    agent.detach()


# ----------------------------------------------------------------- boundaries


def test_house_state_never_actuates() -> None:
    """This module notifies. It has no actuation path and no siren anywhere.

    Checked from the AST rather than by reading it, because "there is no siren"
    is a promise that has to survive every future edit to this file.
    """
    tree = ast.parse(HOUSE_STATE_PY.read_text())

    called = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert "command" not in called
    assert "send_command" not in called
    assert "switch_command" not in called

    # Nothing is fetched by name either -- getattr(agent, "command") would be an
    # actuation path the check above cannot see.
    fetched = {
        node.args[1].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "getattr"
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
        and isinstance(node.args[1].value, str)
    }
    assert not fetched & {"command", "send_command", "world", "clients"}

    # And the word "siren" appears only in the module docstring, where the
    # design explains why there is not one. Nothing below it names a siren,
    # because there is nothing below it that could sound one.
    source = HOUSE_STATE_PY.read_text().lower()
    docstring, _, code = source.partition("from __future__")
    assert "siren" in docstring
    assert "siren" not in code


def test_module_never_reads_the_world_or_wall_time() -> None:
    """Every instant comes from the injected clock; nothing touches ``world``."""
    source = HOUSE_STATE_PY.read_text()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in {"now", "today", "utcnow"}:
            # ``agent.clock.now`` and ``ExpectedArrival.at`` are fine; a bare
            # ``datetime.now`` is not.
            if isinstance(node.value, ast.Name):
                assert node.value.id != "datetime", "wall clock in house_state"
    assert ".world" not in source
