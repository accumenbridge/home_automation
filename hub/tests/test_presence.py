"""Tests for :mod:`veyviz_agent.presence`.

Four of these are named in the Phase 3 contract and each one is a Phase 1
scenario turned into an assertion about the hub:

* :func:`test_pir_must_confirm_before_turn_on` -- radar alone, however strong
  and however long, may not energise anything.
* :func:`test_radar_bleed_through_does_not_occupy` -- the bed2 sleeper who lights
  bed1's radar at 499 cm for twenty minutes while bed1's PIR stays dark.
* :func:`test_still_person_stays_occupied` -- the reader the PIR cannot see, and
  the radar blink that must not put them in the dark.
* :func:`test_walk_through_never_reaches_occupied` -- four seconds across a
  bedroom, both sensors correct, nothing switched.

No test reads wall time and no test imports the hub's own clock implementation:
:class:`FakeClock` below is a discrete-event scheduler over an explicit epoch,
which is also why twenty simulated minutes cost a handful of callbacks. The
tests do import ``sim`` -- for its ``UNAVAILABLE`` sentinel only, so that the
hub's handling of an unavailable reading is proved against the real object
rather than against a stand-in that happens to be falsy.
"""

from __future__ import annotations

import ast
import heapq
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

from sim.esphome_api import UNAVAILABLE

from veyviz_agent.agent import VeyvizAgent
from veyviz_agent.clock import IST
from veyviz_agent.presence import (
    DEFAULT_DWELL_S,
    DEFAULT_GRACE_S,
    Evidence,
    PresenceConfigurationError,
    PresenceModule,
    Transition,
    Zone,
    ZoneConfig,
    presence_sources,
)
from veyviz_agent.types import RoomState

#: Fixed epoch. A test that starts "now" is a test that behaves differently in
#: June and December.
START = datetime(2025, 6, 1, 22, 0, 0, tzinfo=IST)

#: The nine object ids ``firmware/packages/presence.yaml`` publishes, written
#: out rather than imported from the module under test: they are ESPHome's, not
#: ours, and a test that derived them from the hub could not catch the hub
#: getting them wrong.
NODE_ENTITIES: Tuple[str, ...] = (
    "pir",
    "mmwave_presence",
    "mmwave_moving",
    "mmwave_still",
    "mmwave_moving_distance",
    "mmwave_still_distance",
    "mmwave_detection_distance",
    "mmwave_moving_energy",
    "mmwave_still_energy",
)

#: bed1 is 420 cm deep and its node reaches 600 cm. That gap is the whole
#: commissioning fault, and 420 is the cutoff that closes it.
BED1_DEPTH_CM = 420.0
#: Where the neighbour in bed2 is measured from bed1's sensor, per the scenario.
NEIGHBOUR_CM = 499.0

PRESENCE_SOURCE = Path(__file__).resolve().parents[1] / "veyviz_agent" / "presence.py"


# --------------------------------------------------------------------- clocks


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
    methods wide, and a test double that implements exactly those four proves
    the hub needs nothing more.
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
        heapq.heappush(
            self._heap, (self._now + timedelta(seconds=delay), self._next_seq(), timer)
        )
        return timer

    def _next_seq(self) -> int:
        """Tie-breaker so two timers due at the same instant never compare."""
        self._seq += 1
        return self._seq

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
                heapq.heappush(
                    self._heap,
                    (
                        when + timedelta(seconds=timer.period),
                        self._next_seq(),
                        timer,
                    ),
                )
        self._now = target

    @property
    def pending(self) -> int:
        return sum(1 for _when, _seq, timer in self._heap if not timer.cancelled)


# --------------------------------------------------------------------- device


@dataclass(frozen=True)
class _Update:
    """The shape ``VeyvizAgent._on_state`` unpacks."""

    object_id: str
    state: Any


class FakeNode:
    """One presence node, with the API client's surface and nothing else.

    Mirrors ``sim.esphome_api.APIClient`` where it matters: the state cache is
    updated *before* listeners fire, and :meth:`drop` blanks every cached value
    without pushing anything -- which is exactly what a real drop looks like
    from the hub's side, and why a periodic safety tick has to exist.
    """

    def __init__(self, name: str, object_ids: Tuple[str, ...]) -> None:
        self.name = name
        self.connected = True
        self.states: Dict[str, Any] = {oid: UNAVAILABLE for oid in object_ids}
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
        """Radio down: every cached value becomes a guess, and silently."""
        self.connected = False
        for object_id in self.states:
            self.states[object_id] = UNAVAILABLE


# -------------------------------------------------------------------- fixture


class Harness:
    """An agent with one bed1 presence node and the module under test."""

    def __init__(self, **zone: Any) -> None:
        settings: Dict[str, Any] = {
            "room": "bed1",
            "device": "presence_bed1",
            "cutoff_cm": BED1_DEPTH_CM,
        }
        settings.update(zone)
        tick_s = settings.pop("tick_s", 30.0)
        self.clock = FakeClock(START)
        self.node = FakeNode("presence_bed1", NODE_ENTITIES)
        self.agent = VeyvizAgent(site="test", clock=self.clock)
        self.seen: List[Transition] = []
        self.presence = PresenceModule(
            [ZoneConfig(**settings)],
            tick_s=tick_s,
            on_transition=self.seen.append,
        )
        self.agent.register("presence", self.presence)
        self.agent.attach(clients={"presence_bed1": self.node})

    # -------------------------------------------------------------- stimulus

    def pir(self, asserted: bool) -> None:
        self.node.publish("pir", asserted)

    def radar(
        self,
        *,
        moving: bool = False,
        still: bool = False,
        moving_cm: float = 0.0,
        still_cm: float = 0.0,
        moving_energy: float = 0.0,
        still_energy: float = 0.0,
    ) -> None:
        """Publish one complete radar frame.

        The five sensors go out before the three binary sensors, because that is
        the order the firmware's filter chains produce: the binaries are
        unfiltered edges and the sensors are throttled to 1 Hz, so a hub reading
        a distance on a binary edge is reading the frame it belongs to.
        """
        self.node.publish("mmwave_moving_energy", moving_energy)
        self.node.publish("mmwave_still_energy", still_energy)
        self.node.publish("mmwave_moving_distance", moving_cm)
        self.node.publish("mmwave_still_distance", still_cm)
        self.node.publish(
            "mmwave_detection_distance",
            min([d for d in (moving_cm, still_cm) if d > 0.0], default=0.0),
        )
        self.node.publish("mmwave_moving", moving)
        self.node.publish("mmwave_still", still)
        self.node.publish("mmwave_presence", moving or still)

    def radar_clear(self) -> None:
        self.radar()

    def walks_in(self) -> None:
        """A body crossing bed1: both sensors, correctly, say yes."""
        self.radar(moving=True, moving_cm=180.0, moving_energy=91.0)
        self.pir(True)

    def sits_still(self) -> None:
        """The same body, motionless: only the stationary gates hold them."""
        self.pir(False)
        self.radar(still=True, still_cm=250.0, still_energy=64.0)

    def neighbour_in_bed2(self) -> None:
        """The bleed-through: a real person, a real return, the wrong room."""
        self.radar(still=True, still_cm=NEIGHBOUR_CM, still_energy=26.0)

    # ---------------------------------------------------------------- readout

    def advance(self, seconds: float) -> None:
        self.clock.advance(seconds)

    @property
    def state(self) -> RoomState:
        return self.presence.room_state("bed1")

    @property
    def zone(self) -> Zone:
        return self.presence.zone("bed1")

    def states_seen(self) -> List[RoomState]:
        return [t.state for t in self.seen]


@pytest.fixture()
def house() -> Harness:
    return Harness()


# ==================================================================== contract
# The four tests the Phase 3 contract names.


def test_pir_must_confirm_before_turn_on(house: Harness) -> None:
    """Radar inside the room, unambiguously, is still not a reason to act.

    This is the weaker of the two radar cases and therefore the harder one: the
    target is at 180 cm in a 420 cm room, so no geometry rules it out and no
    threshold is marginal. The only thing standing between it and a lit bedroom
    is the rule that infrared gets the casting vote on turning things on.
    """
    house.radar(moving=True, moving_cm=180.0, moving_energy=95.0)
    house.radar(still=True, still_cm=180.0, still_energy=88.0)
    # Twice the dwell, and then some. A dwell timer applied to radar alone gets
    # *more* confident with time, which is the opposite of a safeguard.
    house.advance(10 * 60)

    assert house.state is RoomState.EMPTY
    assert house.presence.may_turn_on("bed1") is False
    assert house.presence.is_occupied("bed1") is False
    assert house.presence.body_count() == 0
    assert house.seen == []
    assert house.zone.radar_only_rejections > 0

    # The same room, the same radar, plus one PIR pulse: now it may act.
    house.pir(True)
    assert house.state is RoomState.TRANSIENT
    assert house.presence.may_turn_on("bed1") is True
    house.advance(DEFAULT_DWELL_S + 1)
    assert house.state is RoomState.OCCUPIED


def test_radar_bleed_through_does_not_occupy(house: Harness) -> None:
    """``mmwave_neighbour_bleed_through``, as the hub sees it.

    Twenty minutes of held stationary presence at 499 cm in a 420 cm room, with
    the PIR eighty millimetres away dark for every second of it. Both guards
    refuse it independently -- the PIR rule and the geometry -- and the test
    asserts both, because either one alone is a single point of failure for the
    most embarrassing bug this product could ship.
    """
    house.neighbour_in_bed2()
    for _ in range(20):
        house.advance(60)
        assert house.state is RoomState.EMPTY, "radar alone occupied a room"

    assert house.presence.may_turn_on("bed1") is False
    assert house.presence.transitions() == ()
    assert house.presence.body_count() == 0
    # Geometry: the return is provably behind the partition and was counted as
    # such, rather than merely failing to match something.
    assert house.zone.bleed_rejections > 0
    # And it never even reached the "radar without a PIR" refusal, because it
    # was not accepted as a return from this room in the first place.
    assert house.zone.radar_only_rejections == 0

    evidence = house.presence.evidence("bed1")
    assert evidence.radar_reported is True
    assert evidence.still_distance_cm == NEIGHBOUR_CM
    assert evidence.still_in_room is False
    assert evidence.holds is False


def test_still_person_stays_occupied(house: Harness) -> None:
    """``person_sits_still_20min``, plus the radar blink that follows it.

    A PIR cannot see somebody reading in a chair, so the radar is the only
    sensor holding the room -- and a stationary return sits close enough to the
    module's gate threshold that it can dip below it for a few seconds. GRACE is
    what makes that dip survivable: the room stays usefully occupied, the light
    stays on, and evidence returning restores OCCUPIED without the load ever
    having been released.
    """
    house.walks_in()
    house.advance(DEFAULT_DWELL_S + 5)
    assert house.state is RoomState.OCCUPIED

    house.sits_still()
    for _ in range(20):
        house.advance(60)
        assert house.state is RoomState.OCCUPIED, "a still person went dark"

    # The module loses the stationary target for twenty seconds.
    house.radar_clear()
    assert house.state is RoomState.GRACE
    assert house.presence.is_occupied("bed1") is True
    assert house.presence.may_turn_on("bed1") is True

    house.advance(20)
    assert house.state is RoomState.GRACE

    house.sits_still()
    assert house.state is RoomState.OCCUPIED
    assert RoomState.EMPTY not in house.states_seen()


def test_walk_through_never_reaches_occupied(house: Harness) -> None:
    """``walk_through_no_dwell``: four seconds across bed1, nothing switched.

    Both sensors fire, both are right, the person is in the right room -- and it
    is still not a reason to do anything, because they are gone before a relay
    could finish clicking. The fix is a dwell requirement before the turn-on,
    not a longer off-delay, which is why the transit drops straight to EMPTY
    with no grace window to extend it.
    """
    house.walks_in()
    assert house.state is RoomState.TRANSIENT

    house.advance(4)
    house.radar_clear()  # she is out; no residual stationary target
    assert house.state is RoomState.TRANSIENT, "the PIR hold still covers her"

    house.advance(5)
    house.pir(False)  # the monostable drops, five seconds after the last motion
    assert house.state is RoomState.EMPTY

    house.advance(5 * 60)
    assert house.state is RoomState.EMPTY
    assert RoomState.OCCUPIED not in house.states_seen()
    assert house.states_seen() == [RoomState.TRANSIENT, RoomState.EMPTY]
    assert house.presence.occupied_since("bed1") is None
    assert house.presence.may_turn_on("bed1") is False


# ================================================================= transitions


def test_grace_expires_to_empty(house: Harness) -> None:
    house.walks_in()
    house.advance(DEFAULT_DWELL_S + 1)
    house.pir(False)
    house.radar_clear()
    assert house.state is RoomState.GRACE

    house.advance(DEFAULT_GRACE_S - 5)
    assert house.state is RoomState.GRACE, "grace ended early"

    house.advance(10)
    assert house.state is RoomState.EMPTY
    assert house.presence.is_occupied("bed1") is False
    assert house.zone.pir_confirmed is False


def test_grace_does_not_restart_the_dwell(house: Harness) -> None:
    """A person whose radar blinked did not leave and come back.

    The rule engine measures the fan's three-minute dwell from ``occupied_since``
    and a blink that reset it would keep a comfort rule permanently just short
    of firing.
    """
    house.walks_in()
    arrived = house.clock.now
    house.advance(DEFAULT_DWELL_S + 1)
    house.sits_still()

    house.advance(60)
    house.radar_clear()
    house.advance(30)
    house.sits_still()

    assert house.state is RoomState.OCCUPIED
    assert house.presence.occupied_since("bed1") == arrived
    assert house.presence.dwell("bed1") >= DEFAULT_DWELL_S + 91


def test_occupied_since_is_the_dwell_origin_the_rule_engine_reads(
    house: Harness,
) -> None:
    """``rules.RuleEngine._dwell`` prefers this over its own bookkeeping."""
    assert house.presence.occupied_since("bed1") is None
    house.walks_in()
    arrived = house.clock.now
    assert house.presence.occupied_since("bed1") == arrived
    assert house.presence.confirmed_at("bed1") is None

    house.advance(DEFAULT_DWELL_S + 1)
    assert house.presence.confirmed_at("bed1") == arrived + timedelta(
        seconds=DEFAULT_DWELL_S
    )
    assert house.presence.occupied_since("bed1") == arrived


def test_dwell_promotes_exactly_at_the_threshold() -> None:
    house = Harness(dwell_s=10.0, tick_s=0.0)
    house.walks_in()
    house.advance(9.5)
    assert house.state is RoomState.TRANSIENT
    house.advance(0.5)
    assert house.state is RoomState.OCCUPIED


def test_pir_alone_can_hold_a_room_the_radar_cannot_see(house: Harness) -> None:
    """Motion with no radar return at all still keeps the room.

    Either sensor holds an occupancy that a PIR started; only the PIR may start
    one. A radar that has failed, or a body outside its lobe, must not evict
    somebody who is visibly moving.
    """
    house.pir(True)
    house.advance(DEFAULT_DWELL_S + 1)
    assert house.state is RoomState.OCCUPIED
    house.advance(30 * 60)
    assert house.state is RoomState.OCCUPIED


def test_last_motion_tracks_the_pir(house: Harness) -> None:
    assert house.presence.last_motion("bed1") is None
    house.pir(True)
    first = house.clock.now
    assert house.presence.last_motion("bed1") == first
    house.advance(120)
    house.pir(False)
    house.pir(True)
    assert house.presence.last_motion("bed1") == first + timedelta(seconds=120)


def test_body_count_and_occupied_rooms_span_the_house() -> None:
    clock = FakeClock(START)
    agent = VeyvizAgent(site="test", clock=clock)
    nodes = {
        "presence_bed1": FakeNode("presence_bed1", NODE_ENTITIES),
        "presence_living": FakeNode("presence_living", NODE_ENTITIES),
    }
    presence = PresenceModule(
        [
            ZoneConfig(room="bed1", device="presence_bed1", cutoff_cm=BED1_DEPTH_CM),
            ZoneConfig(room="living", device="presence_living", cutoff_cm=520.0),
        ],
        tick_s=30.0,
    )
    agent.register("presence", presence)
    agent.attach(clients=nodes)

    assert presence.body_count() == 0
    assert presence.rooms == ("bed1", "living")

    nodes["presence_living"].publish("pir", True)
    assert presence.body_count() == 1
    assert presence.occupied_rooms() == ()  # TRANSIENT is not settled occupancy

    clock.advance(DEFAULT_DWELL_S + 1)
    assert presence.occupied_rooms() == ("living",)

    nodes["presence_bed1"].publish("pir", True)
    assert presence.body_count() == 2
    assert presence.room_state("bed1") is RoomState.TRANSIENT
    assert presence.room_state("kitchen") is RoomState.EMPTY  # no node there


# ==================================================================== evidence


def test_no_target_zero_is_not_a_target(house: Harness) -> None:
    """An LD2410 range field with no target carries a uint16 zero, not silence.

    Read as a distance it would place a body 0 cm from the sensor -- inside the
    module's own blind zone, where no return can exist -- which is how a room
    with nobody in it ends up permanently occupied.
    """
    house.radar(still=True, still_cm=0.0, still_energy=70.0)
    evidence = house.presence.evidence("bed1")
    assert evidence.still_in_room is False
    assert evidence.beyond_cutoff is False
    assert house.state is RoomState.EMPTY


def test_unavailable_readings_never_occupy(house: Harness) -> None:
    """``UNAVAILABLE`` is falsy, unorderable and must not be read as presence."""
    for object_id in NODE_ENTITIES:
        house.node.publish(object_id, UNAVAILABLE)
    evidence = house.presence.evidence("bed1")
    assert evidence.pir is False
    assert evidence.holds is False
    assert evidence.still_distance_cm is None
    assert evidence.still_energy is None
    assert house.state is RoomState.EMPTY


def test_a_silent_node_expires_an_occupancy(house: Harness) -> None:
    """A dropped node stops pushing; something must still expire the room.

    The API client blanks its cache on a drop without emitting an update, so
    without the safety tick the last thing the hub heard -- "occupied" -- would
    be the last thing it ever believed, and the lights would never go off again.
    """
    house.walks_in()
    house.advance(DEFAULT_DWELL_S + 1)
    assert house.state is RoomState.OCCUPIED

    house.node.drop()
    house.advance(35)
    assert house.state is RoomState.GRACE
    house.advance(DEFAULT_GRACE_S + 5)
    assert house.state is RoomState.EMPTY


def test_energy_gate_rejects_a_weak_return() -> None:
    """A site may demand more than the module's own gate threshold.

    Raising the gate can only make the hub more conservative, never less: the
    module's flag is still required, the energy is an additional hurdle.
    """
    house = Harness(still_energy_gate=40.0)
    house.walks_in()
    house.advance(DEFAULT_DWELL_S + 1)
    house.pir(False)
    house.radar(still=True, still_cm=250.0, still_energy=26.0)
    assert house.state is RoomState.GRACE

    house.radar(still=True, still_cm=250.0, still_energy=55.0)
    assert house.state is RoomState.OCCUPIED


def test_energy_gate_refuses_a_missing_energy_reading() -> None:
    house = Harness(moving_energy_gate=30.0)
    house.node.publish("mmwave_moving_distance", 180.0)
    house.node.publish("mmwave_moving_energy", UNAVAILABLE)
    house.node.publish("mmwave_moving", True)
    evidence = house.presence.evidence("bed1")
    assert evidence.moving_in_room is False


def test_a_zone_without_a_cutoff_accepts_an_unplaced_target() -> None:
    """No cutoff means no geometry, which is honest only where reach is short.

    With a cutoff configured the same missing range is refused, because a target
    the hub cannot place is a target it must not count.
    """
    open_zone = Harness(cutoff_cm=None)
    open_zone.node.publish("mmwave_still_distance", UNAVAILABLE)
    open_zone.node.publish("mmwave_still_energy", 70.0)
    open_zone.node.publish("mmwave_still", True)
    assert open_zone.presence.evidence("bed1").still_in_room is True

    walled = Harness(cutoff_cm=BED1_DEPTH_CM)
    walled.node.publish("mmwave_still_distance", UNAVAILABLE)
    walled.node.publish("mmwave_still_energy", 70.0)
    walled.node.publish("mmwave_still", True)
    assert walled.presence.evidence("bed1").still_in_room is False


def test_a_far_moving_target_is_also_bleed(house: Harness) -> None:
    """The neighbour walking, not only the neighbour sleeping."""
    house.radar(moving=True, moving_cm=NEIGHBOUR_CM, moving_energy=48.0)
    evidence = house.presence.evidence("bed1")
    assert evidence.moving_in_room is False
    assert evidence.beyond_cutoff is True
    assert house.state is RoomState.EMPTY


def test_states_are_coerced_and_never_guessed_at(house: Harness) -> None:
    """The wire carries strings and NaNs as well as bools and floats.

    Home Assistant renders a binary sensor as ``"on"``/``"off"`` and real
    ESPHome signals a missing sensor state with a NaN, so both have to land
    somewhere deliberate: ``"on"`` is presence, a NaN is *no reading at all*
    rather than a zero that would quietly pass an energy gate.
    """
    house.node.publish("pir", "on")
    assert house.presence.evidence("bed1").pir is True
    assert house.state is RoomState.TRANSIENT

    house.node.publish("pir", "off")
    house.node.publish("mmwave_still", 1)  # a non-bool truthy flag
    house.node.publish("mmwave_still_distance", 250)  # an int, not a float
    house.node.publish("mmwave_still_energy", float("nan"))
    evidence = house.presence.evidence("bed1")
    assert evidence.pir is False
    assert evidence.still_in_room is True
    assert evidence.still_distance_cm == 250.0
    assert evidence.still_energy is None

    # A numeric entity carrying text is not a number. Home Assistant renders
    # every state as a string, and a hub that parsed one back would be trusting
    # a presentation layer for a range measurement.
    house.node.publish("mmwave_still_distance", "250")
    assert house.presence.evidence("bed1").still_distance_cm is None


def test_a_nan_energy_fails_a_configured_gate() -> None:
    house = Harness(still_energy_gate=20.0)
    house.node.publish("mmwave_still_distance", 250.0)
    house.node.publish("mmwave_still_energy", float("nan"))
    house.node.publish("mmwave_still", True)
    assert house.presence.evidence("bed1").still_in_room is False


def test_evidence_round_trips_to_a_dict(house: Harness) -> None:
    house.walks_in()
    payload = house.presence.evidence("bed1").as_dict()
    assert payload["pir"] is True
    assert payload["moving_in_room"] is True
    assert payload["moving_distance_cm"] == 180.0
    assert set(payload) >= {"at", "still_energy", "detection_distance_cm"}


# ====================================================================== wiring


def test_transitions_are_logged_and_bounded() -> None:
    house = Harness(dwell_s=5.0, grace_s=5.0, tick_s=0.0)
    house.presence._log_limit = 4
    for _ in range(6):
        house.walks_in()
        house.advance(6)
        house.pir(False)
        house.radar_clear()
        house.advance(6)

    log = house.presence.transitions()
    assert len(log) == 4
    assert house.presence.transitions("kitchen") == ()
    assert log[-1].as_dict()["state"] == RoomState.EMPTY.value
    assert "->" in str(log[-1])


def test_the_rule_engine_is_told_without_being_imported(house: Harness) -> None:
    """Presence pushes to anything exposing ``note_presence``, by duck typing."""
    noted: List[Tuple[str, RoomState]] = []

    class FakeRules:
        def note_presence(self, room: str, state: RoomState) -> None:
            noted.append((room, state))

    house.agent.register("rules", FakeRules())
    house.walks_in()
    house.advance(DEFAULT_DWELL_S + 1)

    assert noted == [
        ("bed1", RoomState.TRANSIENT),
        ("bed1", RoomState.OCCUPIED),
    ]


def test_a_broken_listener_does_not_stop_presence_tracking(house: Harness) -> None:
    """A raise inside a clock callback would kill the scheduler for the house."""

    class AngryRules:
        def note_presence(self, room: str, state: RoomState) -> None:
            raise RuntimeError("rule engine fell over")

    house.agent.register("rules", AngryRules())
    house.walks_in()
    house.advance(DEFAULT_DWELL_S + 1)
    assert house.state is RoomState.OCCUPIED


def test_transitions_are_written_to_the_store(house: Harness) -> None:
    events: List[Tuple[str, datetime, Dict[str, Any]]] = []

    class FakeStore:
        def log_event(self, kind: str, at: datetime, **fields: Any) -> None:
            events.append((kind, at, fields))

    house.agent.store = FakeStore()
    house.walks_in()
    house.advance(DEFAULT_DWELL_S + 1)

    kinds = [kind for kind, _at, _fields in events]
    assert kinds == ["presence.transient", "presence.occupied"]
    assert events[0][2]["room"] == "bed1"
    assert events[0][2]["previous"] == "empty"
    assert "why" in events[0][2]


def test_unrelated_state_updates_are_ignored(house: Harness) -> None:
    house.presence.on_state("db.geyser_power", 3000.0)
    house.presence.on_state("presence_bed1.humidity", 61.0)
    assert house.presence.transitions() == ()
    assert house.state is RoomState.EMPTY


def test_stop_cancels_every_timer(house: Harness) -> None:
    house.walks_in()
    assert house.state is RoomState.TRANSIENT
    house.presence.stop()

    house.advance(10 * 60)
    assert house.state is RoomState.TRANSIENT, "a cancelled timer still fired"
    assert house.clock.pending == 0


def test_stopping_twice_and_ticking_afterwards_are_harmless(
    house: Harness,
) -> None:
    """``detach`` may run after ``stop``, and a queued tick may land after both.

    Nothing here should re-arm a timer: a module that rescheduled itself on the
    way out would keep a stopped hub running against devices it has released.
    """
    house.walks_in()
    house.presence.stop()
    house.presence.stop()
    house.presence.tick()

    assert house.clock.pending == 0
    house.advance(10 * 60)
    assert house.state is RoomState.TRANSIENT


def test_detach_stops_the_module(house: Harness) -> None:
    house.walks_in()
    house.agent.detach()
    house.advance(10 * 60)
    assert house.state is RoomState.TRANSIENT


def test_start_reads_what_the_nodes_are_already_publishing() -> None:
    """A hub restarting into an occupied house starts from the sensors.

    Registering after ``attach`` runs ``start`` immediately, which is the
    restart path: the node has been publishing for hours and the hub has just
    come up with an empty state machine.
    """
    clock = FakeClock(START)
    agent = VeyvizAgent(site="test", clock=clock)
    node = FakeNode("presence_bed1", NODE_ENTITIES)
    node.states["pir"] = True
    agent.attach(clients={"presence_bed1": node})

    presence = PresenceModule(
        [ZoneConfig(room="bed1", device="presence_bed1", cutoff_cm=BED1_DEPTH_CM)]
    )
    agent.register("presence", presence)
    assert presence.room_state("bed1") is RoomState.TRANSIENT


def test_a_module_with_no_agent_reads_nothing() -> None:
    """Constructed but unregistered, the module must not explode."""
    presence = PresenceModule(
        [ZoneConfig(room="bed1", device="presence_bed1")], tick_s=0.0
    )
    presence.start()
    assert presence.room_state("bed1") is RoomState.EMPTY
    assert presence.dwell("bed1") == 0.0
    presence.stop()


# ====================================================================== config


def test_zone_config_derives_the_firmware_entity_names() -> None:
    zone = ZoneConfig(room="bed1", device="presence_bed1")
    assert zone.pir_entity == "presence_bed1.pir"
    assert zone.still_distance_entity == "presence_bed1.mmwave_still_distance"
    assert set(zone.keys()) == {f"presence_bed1.{oid}" for oid in NODE_ENTITIES}
    assert zone.dwell_s == DEFAULT_DWELL_S
    assert zone.grace_s == DEFAULT_GRACE_S


def test_an_entity_may_live_on_another_node() -> None:
    """A retrofit sometimes has the PIR on a board of its own."""
    zone = ZoneConfig(
        room="bed1", device="presence_bed1", pir_entity="sw_bed1.pir_input"
    )
    assert zone.pir_entity == "sw_bed1.pir_input"
    assert "sw_bed1.pir_input" in zone.keys()


@pytest.mark.parametrize(
    "settings",
    [
        {"room": ""},
        {"device": ""},
        {"dwell_s": 0.0},
        {"dwell_s": -5.0},
        {"grace_s": -1.0},
        {"cutoff_cm": 0.0},
        {"still_energy_gate": 140.0},
        {"moving_energy_gate": -1.0},
    ],
)
def test_a_zone_that_cannot_be_commissioned_is_refused(
    settings: Dict[str, Any]
) -> None:
    base: Dict[str, Any] = {"room": "bed1", "device": "presence_bed1"}
    base.update(settings)
    with pytest.raises(PresenceConfigurationError):
        ZoneConfig(**base)


def test_from_config_builds_zones_with_shared_defaults() -> None:
    presence = PresenceModule.from_config(
        {
            "presence": {
                "tick_s": 15.0,
                "grace_s": 90.0,
                "zones": {
                    "bed1": {"node": "presence_bed1", "cutoff_cm": 420.0},
                    "living": {"device": "presence_living", "dwell_s": 45.0},
                },
            }
        }
    )
    assert presence.tick_s == 15.0
    assert presence.zone("bed1").config.grace_s == 90.0
    assert presence.zone("bed1").config.cutoff_cm == 420.0
    assert presence.zone("living").config.dwell_s == 45.0
    assert presence.zone("living").config.grace_s == 90.0
    assert presence_sources(z.config for z in [presence.zone("bed1")]) == {
        "presence_bed1": "bed1"
    }


def test_from_config_falls_back_to_presence_sources() -> None:
    presence = PresenceModule.from_config(
        {"presence_sources": {"presence_bed1": "bed1", "presence_living": "living"}}
    )
    assert presence.rooms == ("bed1", "living")
    assert presence.zone("bed1").config.cutoff_cm is None
    assert presence.tick_s == 30.0


def test_from_config_with_nothing_configured_has_no_zones() -> None:
    presence = PresenceModule.from_config({})
    assert presence.rooms == ()
    assert presence.body_count() == 0
    assert presence.snapshot() == {}


def test_a_mistyped_setting_is_refused_not_ignored() -> None:
    """A silently ignored ``cuttoff_cm`` leaves a node bleeding next door."""
    with pytest.raises(PresenceConfigurationError) as excinfo:
        PresenceModule.from_config(
            {"presence": {"zones": {"bed1": {"device": "x", "cuttoff_cm": 420}}}}
        )
    assert "cuttoff_cm" in str(excinfo.value)


def test_two_nodes_may_not_claim_one_room() -> None:
    with pytest.raises(PresenceConfigurationError):
        PresenceModule(
            [
                ZoneConfig(room="bed1", device="presence_bed1"),
                ZoneConfig(room="bed1", device="presence_bed1_spare"),
            ]
        )


def test_a_zone_must_name_its_node() -> None:
    with pytest.raises(PresenceConfigurationError):
        ZoneConfig.from_mapping("bed1", {})


def test_snapshot_reports_the_diagnostics_an_installer_needs(
    house: Harness,
) -> None:
    house.neighbour_in_bed2()
    house.advance(60)
    dump = house.presence.snapshot()["bed1"]
    assert dump["state"] == "empty"
    assert dump["device"] == "presence_bed1"
    assert dump["bleed_rejections"] > 0
    assert dump["pir_confirmed"] is False


def test_zone_is_a_pure_machine_that_needs_no_agent() -> None:
    """The policy can be tested by handing it readings, and is."""
    zone = Zone(ZoneConfig(room="bed1", device="presence_bed1", dwell_s=10.0))
    at = START

    def reading(**kwargs: Any) -> Evidence:
        base: Dict[str, Any] = {
            "pir": False,
            "moving_in_room": False,
            "still_in_room": False,
            "beyond_cutoff": False,
            "radar_reported": False,
        }
        base.update(kwargs)
        return Evidence(at=base.pop("at", at), **base)

    assert zone.dwell(at) == 0.0
    assert zone.deadline() is None
    assert zone.observe(reading(still_in_room=True)) is None
    assert zone.state is RoomState.EMPTY
    assert zone.radar_only_rejections == 1

    first = zone.observe(reading(pir=True))
    assert first is not None and first.state is RoomState.TRANSIENT
    assert zone.deadline() == at + timedelta(seconds=10.0)

    later = reading(at=at + timedelta(seconds=10), still_in_room=True)
    promoted = zone.observe(later)
    assert promoted is not None and promoted.state is RoomState.OCCUPIED
    assert zone.deadline() is None
    assert repr(zone).startswith("<Zone 'bed1'")


# ================================================================ architecture


def _presence_ast() -> ast.Module:
    return ast.parse(PRESENCE_SOURCE.read_text(encoding="utf-8"))


def test_presence_never_imports_sim() -> None:
    """The hub ships to real hardware. A simulator import could not ship."""
    imported: List[str] = []
    for node in ast.walk(_presence_ast()):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    assert not [name for name in imported if name.split(".")[0] == "sim"]


def test_presence_reads_no_wall_clock() -> None:
    """Everything schedules on ``agent.clock``; nothing reads ``time``."""
    tree = _presence_ast()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert not [a for a in node.names if a.name.split(".")[0] == "time"]
        if isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] != "time"
        if isinstance(node, ast.Attribute) and node.attr in {"now", "utcnow", "today"}:
            # ``datetime.now()`` and friends. ``self.agent.clock.now`` is the
            # only legal source of the current time and reads as ``clock.now``.
            value = node.value
            if isinstance(value, ast.Name):
                assert value.id != "datetime", "presence.py read the wall clock"


def test_presence_never_touches_the_simulator_world() -> None:
    """``agent.world`` raises on purpose; nothing here may reach for it."""
    for node in ast.walk(_presence_ast()):
        if isinstance(node, ast.Attribute):
            assert node.attr != "world"
