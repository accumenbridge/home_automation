"""Who is in the house, where, and how still they are being.

This module is the ground truth that presence sensors *observe imperfectly*.
It contains no sensor behaviour of its own: it says "a body is in bed1 and has
not moved for 22 minutes", and it is the presence node's job to decide what a
PIR and a 24 GHz radar each make of that.

The two failure modes Phase 1 has to reproduce are both encoded here as
geometry, not as randomness:

* a PIR cannot see through a wall -- ever, at any range;
* a radar *can* bleed through a thin partition (a plasterboard bedroom divider)
  when its configured range reaches past it.

Both are deterministic.  "The neighbour's bedroom sometimes trips the sensor"
is not a flaky test, it is a reproducible consequence of where the wall is.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

__all__ = ["PartitionKind", "Person", "Occupancy", "DEFAULT_PIR_HOLD_S"]

#: Seconds a PIR keeps its output asserted after the last motion.
DEFAULT_PIR_HOLD_S = 5.0


class PartitionKind(str, Enum):
    """What stands between two rooms."""

    #: Brick or concrete.  Blocks infrared and radar alike.
    SOLID = "solid"
    #: Plasterboard, a glazed partition, a hollow-core door.  Opaque to
    #: infrared, semi-transparent to 24 GHz radar.
    THIN = "thin"
    #: No partition at all -- an open-plan boundary.  Blocks neither.
    OPEN = "open"


@dataclass
class Person:
    """One body in (or out of) the house.

    Args:
        name: stable identifier used by scenarios.
        room: room the person is in, or ``None`` when they are outside.
        known_phone: whether they carry a phone the hub recognises on WiFi.
        stationary_since: when they last stopped moving; ``None`` while moving.
    """

    name: str
    room: Optional[str] = None
    known_phone: bool = False
    stationary_since: Optional[datetime] = None
    last_motion: Optional[datetime] = None
    previous_room: Optional[str] = None
    #: Distance from the room's presence node, centimetres.  Assigned from the
    #: world's seeded RNG on every move so radar distance readings are
    #: reproducible without being constant.
    distance_cm: float = 200.0
    _occupancy: Any = field(default=None, repr=False, compare=False)

    @property
    def inside(self) -> bool:
        return self.room is not None

    def move_to(self, room: Optional[str], *, at: datetime) -> None:
        """Walk into ``room`` (or out of the house when ``room`` is ``None``).

        Motion is registered in *both* the room being left and the room being
        entered: a PIR in either one has something to see.
        """
        origin = self.room
        self.previous_room = origin
        self.room = room
        self.last_motion = at
        # Arriving somewhere and then doing nothing is the normal case, so the
        # stationary timer starts at the moment the move lands.  ``stir`` is
        # what a scenario uses to say the person is still fidgeting.
        self.stationary_since = at
        occupancy = self._occupancy
        if occupancy is not None:
            if origin is not None:
                occupancy.note_motion(origin, at)
            if room is not None:
                occupancy.note_motion(room, at)
                occupancy.place(self)

    def stir(self, *, at: datetime) -> None:
        """Move about inside the current room without leaving it."""
        self.last_motion = at
        self.stationary_since = at
        if self.room is not None and self._occupancy is not None:
            self._occupancy.note_motion(self.room, at)
            self._occupancy.place(self)

    def settle(self, *, at: datetime) -> None:
        """Stop moving.  Restarts the stationary timer without any motion."""
        self.stationary_since = at

    def stationary_for(self, *, now: datetime) -> float:
        """Seconds since this person last moved."""
        if self.stationary_since is None:
            return 0.0
        return max(0.0, (now - self.stationary_since).total_seconds())


class Occupancy:
    """The set of people in the house and what the walls let sensors see.

    Args:
        clock: simulation clock.
        rooms: mapping of room name to a room object exposing ``depth_cm``,
            ``can_pir_see`` and ``can_radar_see``.  Duck-typed on purpose so
            this module never has to import the thermal model.
        rng: seeded RNG used for body placement.  Never :mod:`random`'s global.
    """

    def __init__(
        self,
        clock: Any,
        rooms: Optional[Mapping[str, Any]] = None,
        *,
        rng: Optional[random.Random] = None,
    ) -> None:
        self.clock = clock
        self.rooms: Mapping[str, Any] = rooms if rooms is not None else {}
        self.rng = rng if rng is not None else random.Random(0)
        self.people: Dict[str, Person] = {}
        #: Last instant motion happened in each room.
        self.motion_at: Dict[str, datetime] = {}

    # ---------------------------------------------------------------- people

    def add(self, person: Person) -> Person:
        person._occupancy = self
        self.people[person.name] = person
        if person.room is not None:
            self.place(person)
            self.motion_at.setdefault(person.room, self.clock.now)
        return person

    def person(self, name: str) -> Person:
        try:
            return self.people[name]
        except KeyError:
            raise KeyError(
                f"no person {name!r}; have {sorted(self.people)}"
            ) from None

    def place(self, person: Person) -> None:
        """Give the person a reproducible position within their room."""
        room = self.rooms.get(person.room) if person.room else None
        depth = float(getattr(room, "depth_cm", 400.0)) if room is not None else 400.0
        person.distance_cm = round(self.rng.uniform(60.0, max(80.0, depth)), 1)

    def note_motion(self, room: str, at: datetime) -> None:
        self.motion_at[room] = at

    # ------------------------------------------------------------- questions

    def bodies_in(self, room: str) -> int:
        """People physically inside ``room``."""
        return sum(1 for p in self.people.values() if p.room == room)

    def total_bodies(self) -> int:
        """People anywhere inside the house."""
        return sum(1 for p in self.people.values() if p.inside)

    def moved_recently(self, room: str, within_s: float) -> bool:
        """Was there motion in ``room`` in the last ``within_s`` seconds?"""
        last = self.motion_at.get(room)
        if last is None:
            return False
        return (self.clock.now - last).total_seconds() <= within_s

    def stationary_in(self, room: str, for_s: float) -> bool:
        """Is somebody in ``room`` who has held still for ``for_s`` seconds?"""
        now = self.clock.now
        for person in self.people.values():
            if person.room != room:
                continue
            if person.stationary_since is None:
                continue
            if (now - person.stationary_since).total_seconds() >= for_s:
                return True
        return False

    # ------------------------------------------------- what a sensor can see

    def pir_rooms(self, room: str) -> List[str]:
        """Rooms a PIR mounted in ``room`` has line of sight into.

        Itself, plus anything on the far side of an ``OPEN`` boundary -- which
        is not a wall.  A ``THIN`` partition is still a wall as far as infrared
        is concerned, and blocks it completely.
        """
        here = self.rooms.get(room)
        visible = [room]
        if here is None:
            return visible
        for other in getattr(here, "adjacent", {}):
            if here.can_pir_see(other) and other != room:
                visible.append(other)
        return visible

    def radar_rooms(
        self, room: str, *, bleed_rooms: Sequence[str] = ()
    ) -> List[str]:
        """Rooms a radar in ``room`` can return targets from.

        ``bleed_rooms`` is the node's *configured* reach past a thin partition.
        A room only bleeds through if it is named here **and** the partition is
        actually thin -- naming a room behind a concrete wall buys nothing.
        """
        here = self.rooms.get(room)
        visible = [room]
        if here is None:
            return visible
        for other in getattr(here, "adjacent", {}):
            if other == room:
                continue
            if here.partition_to(other) is PartitionKind.OPEN:
                visible.append(other)
        for other in bleed_rooms:
            if other in visible or other == room:
                continue
            if here.can_radar_see(other, through_thin=True):
                visible.append(other)
        return visible

    def radar_bodies(
        self, room: str, *, bleed_rooms: Sequence[str] = ()
    ) -> int:
        """Targets a radar in ``room`` reports, bleed-through included."""
        return sum(self.bodies_in(r) for r in self.radar_rooms(room, bleed_rooms=bleed_rooms))

    def pir_bodies(self, room: str) -> int:
        return sum(self.bodies_in(r) for r in self.pir_rooms(room))

    def pir_triggered(self, room: str, *, hold_s: float = DEFAULT_PIR_HOLD_S) -> bool:
        """Would a PIR in ``room`` be asserting right now?

        Motion in a room an ``OPEN`` boundary away counts; motion behind any
        wall, thin or solid, does not.
        """
        return any(self.moved_recently(r, hold_s) for r in self.pir_rooms(room))

    def nearest_distance_cm(
        self, room: str, *, bleed_rooms: Sequence[str] = ()
    ) -> Optional[float]:
        """Distance to the closest target a radar in ``room`` can see.

        Bodies in another room are reported from behind the partition, so their
        apparent range includes the depth of the room the sensor is in -- which
        is exactly why a bleed-through target looks like a distant one.
        """
        here = self.rooms.get(room)
        own_depth = float(getattr(here, "depth_cm", 400.0)) if here is not None else 400.0
        best: Optional[float] = None
        for other in self.radar_rooms(room, bleed_rooms=bleed_rooms):
            offset = 0.0 if other == room else own_depth
            for person in self.people.values():
                if person.room != other:
                    continue
                candidate = offset + person.distance_cm
                if best is None or candidate < best:
                    best = candidate
        return best

    def people_in(self, room: str) -> List[Person]:
        return [p for p in self.people.values() if p.room == room]

    def __iter__(self) -> Iterable[Person]:  # pragma: no cover - convenience
        return iter(self.people.values())

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        inside = {p.name: p.room for p in self.people.values() if p.inside}
        return f"<Occupancy inside={inside}>"
