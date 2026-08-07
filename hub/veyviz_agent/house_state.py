"""What the house believes is happening, and the one rule that may alert on it.

THE RULE, IN FULL
-----------------
    **Movement alone never alerts. An entry event together with an increase in
    the total body count, while the house is armed, does.**

Nothing else in this file matters as much as that sentence, so it is worth
saying why each term is there and why nothing else is.

*Movement* is discarded first because it is the signal that is always present
and never diagnostic. A fan turning, a cat, a curtain in a draught, a 24 GHz
radar bleeding through a plasterboard partition from the room next door, and a
resident walking to their own bathroom at 02:14 all produce it, identically. A
system with a movement term wakes a family at two in the morning, and the family
disarms it at night from then on -- which is the only time of day it was ever
going to matter. There is no movement term here and there must never be one.

*Conservation of bodies* replaces it. Bodies do not appear in sealed rooms: if
the number of people the house can account for went up, somebody came in. If it
did not, the thing moving in the kitchen is a person the house had already
counted, and the house does not need to know which one -- deliberately, because
finding out would need a camera or a wearable and this product ships neither.

*Arming state* is the third term and the only one the sensors cannot supply. It
is the residents saying "we are not expecting anybody". A guest walking into an
occupied house produces every signal a burglar produces -- an aperture opens, a
new body appears, three people then move about for ninety minutes -- and the
only thing that separates them is that two residents were sitting in the room
the guest walked into and had not armed anything. A system that alerts on its
owners' friends is switched off inside a week, at which point it protects
nothing at all.

THE FOUR MODES
--------------
======================  ==========================================  ==================
Mode                    Reached when                                Armed
======================  ==========================================  ==================
``HOME_AWAKE``          people are up                               nothing
``HOME_ASLEEP``         all bodies in bedrooms 30+ min, or learned  perimeter only
``AWAY``                zero bodies for 20 minutes                  everything
``VACANT``              away for days, or the owner said so         maximum
======================  ==========================================  ==================

``HOME_ASLEEP`` does not merely de-prioritise the interior. It **ignores it
completely**: :meth:`HouseStateModule.interior_armed` is false, the
presence-based entry inference is refused outright, and no interior observation
of any strength can produce an alert. Someone walking to their own bathroom at
2am is incapable of tripping anything, by construction rather than by threshold.

Two consequences of that follow and both are deliberate:

* **A sleeping house never decides everybody left.** ``HOME_ASLEEP`` has no edge
  to ``AWAY``. People asleep are exactly the people a PIR-gated presence stack
  loses -- they stop moving for eight hours -- and a house that quietly re-armed
  its interior at 3am because the radar dropped a still body would then alert on
  the first person who got up. The house wakes on its waking hour, on a
  recognised person, or on the owner saying so, and by no other route.
* **An armed house that gains a body does not become a home.** ``AWAY`` and
  ``VACANT`` are left only by an *authorised* return -- a fob tap, the app, a
  recognised phone -- never by somebody merely being detected. Otherwise an
  intruder would disarm the alarm by existing.

INFERRING AN ENTRY WITHOUT A CONTACT SENSOR
-------------------------------------------
Phase 1 fits no reed switches, so "a window opened" cannot be read off any
entity. What the hub can read is that a house it had observed to contain nobody
now contains somebody. That is why the arithmetic is not corroboration for an
entry signal -- it *is* the entry signal, and the alert says so in
``entry_inferred_from``.

The inference is only drawn where it is sound, which is a house whose residents
have said it is empty (``AWAY`` or ``VACANT``) and whose count was **zero**. In
an occupied house a room going from empty to occupied is a resident crossing the
hall, and treating that as an entry is precisely the 2am failure above. When
Phase 2 fits contacts, an observed opening carries the alert instead, a count
that rises from two to three while armed becomes alertable, and the rule itself
does not change.

NOTIFY, NEVER SIREN
-------------------
There is no siren in this system and this module commands nothing at all -- it
has no call to ``agent.command`` and ``test_house_state_never_actuates`` proves
it from the source. The house has inferred, from two sensors, that an
unidentified person is inside; the population of people who produce exactly that
pattern includes a caretaker who forgot his fob and a son back early from
Bangalore. A notification puts the one person who can tell those apart into the
decision. A siren acts on the guess, cannot be recalled, wakes a street at
midnight, and the owner who would have to apologise for it is asleep in another
time zone. Escalation is the owner's to command from the app, having looked.

TIME
----
Every instant comes from ``agent.clock``. There is no ``datetime.now()`` here: a
twenty-minute away timer and a thirty-minute sleep timer that read wall time
could not be tested in a suite that has to run in under a second.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta
from enum import Enum
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from veyviz_agent.types import Alert, AlertTier, HouseMode, RoomState

_LOG = logging.getLogger("veyviz.house_state")

__all__ = [
    "HouseStateConfigurationError",
    "ArmZone",
    "ARMING",
    "ALERT_TYPE",
    "RESPONSE",
    "DEFAULT_AWAY_AFTER_S",
    "DEFAULT_SLEEP_AFTER_S",
    "DEFAULT_VACANT_AFTER_S",
    "DEFAULT_ENTRY_WINDOW_S",
    "DEFAULT_ARRIVAL_WINDOW_S",
    "DEFAULT_AUTHORISATION_S",
    "DEFAULT_TICK_S",
    "DEFAULT_WAKE_AT",
    "Aperture",
    "EntryEvent",
    "ExpectedArrival",
    "ModeChange",
    "Intrusion",
    "Suppression",
    "HouseStateModule",
]


# ------------------------------------------------------------------ constants

#: Twenty minutes of nobody, anywhere, before the house calls itself empty. Long
#: enough to ride out a still occupant the radar has briefly lost; short enough
#: that the house is armed before a car has reached the main road.
DEFAULT_AWAY_AFTER_S = 1200.0

#: Thirty minutes of every accounted-for body being in a bedroom. Not "the
#: lights are off" and not a clock time, because households differ and the ones
#: that differ most -- shift workers, a new baby -- are the ones a fixed
#: bedtime would serve worst.
DEFAULT_SLEEP_AFTER_S = 1800.0

#: Three days away before a house is treated as vacant of its own accord. The
#: owner saying so is the usual route; this exists so a family who left for a
#: fortnight without pressing anything still gets the guardian duties.
DEFAULT_VACANT_AFTER_S = 72 * 3600.0

#: How long an observed opening stays relevant to a body count that rises after
#: it. Five minutes covers somebody stepping in and being seen by the first node
#: they pass; much longer and an evening's comings and goings all overlap.
DEFAULT_ENTRY_WINDOW_S = 300.0

#: Either side of a scheduled arrival. A caretaker booked for 10:00 who turns up
#: at 10:20 is the caretaker.
DEFAULT_ARRIVAL_WINDOW_S = 1800.0

#: How long an explicit identification -- an NFC fob at the door, an app unlock
#: -- vouches for what happens next. Fifteen minutes is a person coming in and
#: settling, not an afternoon.
DEFAULT_AUTHORISATION_S = 900.0

#: Mode timers are minutes long, so a half-minute poll resolves them finely
#: enough. Everything that must be prompt -- an aperture opening, a body count
#: rising -- arrives as a push and is evaluated immediately.
DEFAULT_TICK_S = 30.0

#: When a sleeping house wakes if nothing else wakes it first.
DEFAULT_WAKE_AT = dtime(6, 0)

#: The alert type the scenario runner and the app match on. Fixed here so it
#: cannot drift.
ALERT_TYPE = "intruder"

#: The only response this module has, recorded on every alert it raises so the
#: absence of escalation is auditable rather than merely true today.
RESPONSE = "notify"

#: Bounded logs -- a hub that runs for a year must not accumulate the SD card.
DEFAULT_LOG_LIMIT = 500

_TRUE_WORDS = frozenset({"on", "true", "yes", "1", "open", "detected"})


class HouseStateConfigurationError(ValueError):
    """A house description the module refuses to commission.

    Raised while the configuration is read, which is load time. A mistyped key
    that silently fell back to a default would give a site an arming policy
    nobody wrote and nobody could find.
    """


class ArmZone(str, Enum):
    """The two things that can be armed, kept apart because sleep needs them apart."""

    #: The envelope: doors, windows, and -- where no contact is fitted -- a body
    #: appearing in a house the hub had observed to be empty.
    PERIMETER = "perimeter"
    #: Rooms. Armed only when the residents are not in them.
    INTERIOR = "interior"


#: The arming policy, as data, in one place. ``HOME_ASLEEP`` maps to the
#: perimeter alone: that empty interior is the night-wander guarantee.
ARMING: Dict[HouseMode, Tuple[ArmZone, ...]] = {
    HouseMode.HOME_AWAKE: (),
    HouseMode.HOME_ASLEEP: (ArmZone.PERIMETER,),
    HouseMode.AWAY: (ArmZone.PERIMETER, ArmZone.INTERIOR),
    HouseMode.VACANT: (ArmZone.PERIMETER, ArmZone.INTERIOR),
}

#: Modes in which the presence-based entry inference may be drawn at all. Both
#: are modes the residents entered by saying, or by demonstrating over twenty
#: minutes, that nobody is home.
_INFERENCE_MODES: Tuple[HouseMode, ...] = (HouseMode.AWAY, HouseMode.VACANT)


# -------------------------------------------------------------- state reading


def _truthy(value: Any) -> bool:
    """Read a binary entity state without inventing an answer for an unknown one.

    ``UNAVAILABLE`` from the device API is neither a bool nor a number and falls
    through to ``False``: a contact that is not reporting is not reporting an
    opening. Duck-typed rather than imported, because the hub must not import
    the simulator and the same idea arrives from real firmware as a NaN with
    ``missing_state`` set.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in _TRUE_WORDS
    if isinstance(value, (int, float)):
        number = float(value)
        return not math.isnan(number) and bool(number)
    return False


def _parse_time(value: Any, *, what: str) -> dtime:
    """Accept ``"22:30"``, ``"22:30:00"`` or a :class:`datetime.time`."""
    if isinstance(value, dtime):
        return value
    if isinstance(value, str):
        parts = value.strip().split(":")
        try:
            numbers = [int(part) for part in parts]
        except ValueError:
            numbers = []
        if 2 <= len(numbers) <= 3 and all(n >= 0 for n in numbers):
            try:
                return dtime(*numbers)
            except ValueError:
                pass
    raise HouseStateConfigurationError(
        f"{what}: {value!r} is not a time of day; write it as \"22:30\""
    )


def _next_occurrence(after: datetime, at: dtime) -> datetime:
    """The first instant strictly after ``after`` whose local time is ``at``.

    Written out rather than compared as ``now.time() >= wake_at`` because the
    interesting case crosses midnight: a house that fell asleep at 23:05 with a
    06:00 waking hour must wake seven hours later, not immediately because
    23:05 is already past 06:00.
    """
    candidate = after.replace(
        hour=at.hour, minute=at.minute, second=at.second, microsecond=0
    )
    if candidate <= after:
        candidate = candidate + timedelta(days=1)
    return candidate


# ------------------------------------------------------------------- vocabulary


@dataclass(frozen=True)
class Aperture:
    """One opening on the envelope that the hub can actually read.

    Args:
        name: what the customer calls it -- ``front_door``, ``bed2_window``.
        entity: the ``device.object_id`` of its contact.
        room: the room it opens into, where the site knows.
    """

    name: str
    entity: str
    room: Optional[str] = None


@dataclass(frozen=True)
class EntryEvent:
    """Something came through the envelope, or is believed to have.

    Args:
        at: when.
        room: where the body appeared, as far as the house can tell.
        source: ``"contact"`` for a fitted sensor, ``"presence"`` for the
            inference, ``"manual"`` for an entry another module asserted.
        aperture: the opening's name, when one was read.
    """

    at: datetime
    room: Optional[str]
    source: str
    aperture: Optional[str] = None

    @property
    def observed(self) -> bool:
        """Was this read off a sensor, rather than inferred from arithmetic?"""
        return self.source != "presence"

    def as_dict(self) -> Dict[str, Any]:
        return {
            "at": self.at,
            "room": self.room,
            "source": self.source,
            "aperture": self.aperture,
        }


@dataclass(frozen=True)
class ExpectedArrival:
    """Somebody the house has been told to expect.

    A caretaker booked for Tuesday morning is not an intruder on Tuesday
    morning, and the house should not have to work that out from his gait.
    """

    at: datetime
    who: str = ""
    window_s: float = DEFAULT_ARRIVAL_WINDOW_S

    def covers(self, when: datetime) -> bool:
        return abs((when - self.at).total_seconds()) <= self.window_s


@dataclass(frozen=True)
class ModeChange:
    """The house changing its mind, with the reason in plain language."""

    at: datetime
    previous: HouseMode
    mode: HouseMode
    why: str

    def as_dict(self) -> Dict[str, Any]:
        return {
            "at": self.at,
            "previous": self.previous.value,
            "mode": self.mode.value,
            "why": self.why,
        }

    def __str__(self) -> str:  # pragma: no cover - log formatting
        return f"{self.previous.value} -> {self.mode.value} ({self.why})"


@dataclass(frozen=True)
class Intrusion:
    """One raised intrusion, carrying the whole of its own justification.

    Every term of the rule is a field here, because "why did my house alert" is
    a question the owner will certainly ask and an alert that cannot show its
    count going up was raised by some other rule, whatever its payload claims.
    """

    at: datetime
    mode: HouseMode
    entry: EntryEvent
    bodies_before: int
    bodies_after: int

    def as_dict(self) -> Dict[str, Any]:
        """The alert payload. Flat, because the scenario runner matches flat."""
        return {
            "armed": True,
            "mode": self.mode.value,
            "bodies_before": self.bodies_before,
            "bodies_after": self.bodies_after,
            "entry_room": self.entry.room,
            "entry_inferred_from": self.entry.source,
            "entry_at": self.entry.at,
            "aperture": self.entry.aperture,
            "action": RESPONSE,
        }

    def message(self) -> str:
        """Plain language, because a customer reads this at midnight."""
        where = f" in {self.entry.room}" if self.entry.room else ""
        how = (
            "a contact on the envelope opened"
            if self.entry.observed
            else "somebody appeared in a house the hub had observed to be empty"
        )
        return (
            f"Somebody may have entered{where}: {how} and the number of people "
            f"the house can account for went from {self.bodies_before} to "
            f"{self.bodies_after} while it was armed "
            f"({self.mode.value.replace('_', ' ')})."
        )


@dataclass(frozen=True)
class Suppression:
    """An entry that satisfied the rule and was recognised instead of raised.

    Kept and exposed rather than dropped: an owner who asks "did anything happen
    while we were out" deserves "yes, at 10:04, and we knew who it was".
    """

    at: datetime
    why: str
    entry: EntryEvent
    bodies_before: int
    bodies_after: int

    def as_dict(self) -> Dict[str, Any]:
        return {
            "at": self.at,
            "why": self.why,
            "entry_room": self.entry.room,
            "entry_inferred_from": self.entry.source,
            "bodies_before": self.bodies_before,
            "bodies_after": self.bodies_after,
        }


# --------------------------------------------------------------- fallback view


class _NullOccupancy:
    """What the module believes before a presence module is registered.

    Nobody, anywhere. A house-state machine that invented occupants would arm
    and disarm itself at random; one that invents nobody simply never leaves
    ``HOME_AWAKE`` into ``AWAY`` on evidence it does not have -- it gets there on
    a genuine, observed zero.
    """

    rooms: Tuple[str, ...] = ()

    def room_state(self, room: str) -> RoomState:
        return RoomState.EMPTY

    def body_count(self) -> int:
        return 0


_CONFIG_KEYS = frozenset(
    {
        "bedrooms",
        "rooms",
        "apertures",
        "known_phone_entities",
        "beyond_partition",
        "away_after_s",
        "sleep_after_s",
        "vacant_after_s",
        "entry_window_s",
        "arrival_window_s",
        "authorisation_s",
        "tick_s",
        "wake_at",
        "sleep_window",
        "initial_mode",
    }
)


# --------------------------------------------------------------------- module


class HouseStateModule:
    """House mode, arming policy and the intruder rule, as an agent module.

    Registered like any other::

        house = agent.register("house_state", HouseStateModule.from_config(config))

    It finds its occupancy source by duck typing -- any registered module with
    ``body_count`` or ``room_state`` -- so neither this module nor ``presence``
    imports the other and either can be tested with the other absent.

    Args:
        bedrooms: rooms that count as somewhere people sleep. Sleep detection is
            impossible without this and falls back to ``sleep_window`` alone.
        rooms: the rooms to watch. Defaults to whatever the occupancy source
            reports.
        apertures: fitted envelope contacts. Empty in Phase 1, which is why the
            presence inference exists.
        known_phone_entities: binary entities that are true while a handset the
            house recognises is on the local network. Used to *suppress*, never
            to disarm -- an entity stuck on would otherwise leave a house that
            can never arm, which is a security hole wearing a convenience hat.
        beyond_partition: ``zone room -> the room behind its partition``. A radar
            return the presence stack rejected as beyond its cutoff is a body in
            that named room, which is how an alert can say ``bed2`` in a house
            whose only node there is the bed1 radar reaching through plasterboard.
        away_after_s: zero bodies for this long means away.
        sleep_after_s: bedroom-only occupancy for this long means asleep.
        vacant_after_s: away for this long means vacant.
        entry_window_s: how long an observed opening stays relevant to a count
            that rises after it.
        arrival_window_s: default tolerance around a scheduled arrival.
        authorisation_s: how long an explicit identification vouches.
        wake_at: when a sleeping house wakes if nothing wakes it first.
        sleep_window: ``(start, end)`` local times. Inside it an occupied house
            is asleep without waiting for the bedroom dwell -- the "or learned"
            half of the policy, which :meth:`start` also reads from the store.
        initial_mode: what the house believes at boot. ``HOME_AWAKE`` by
            default: a hub that restarted must not arm a house on no evidence.
        tick_s: mode-timer poll. Zero disables it, which is correct only in a
            test that drives :meth:`tick` itself.
        occupancy: an explicit occupancy source, for tests.
        on_mode_change: optional callback for every mode change.
    """

    #: Injected by ``agent.register``.
    agent: Any = None

    def __init__(
        self,
        *,
        bedrooms: Iterable[str] = (),
        rooms: Iterable[str] = (),
        apertures: Iterable[Aperture] = (),
        known_phone_entities: Iterable[str] = (),
        beyond_partition: Optional[Mapping[str, str]] = None,
        away_after_s: float = DEFAULT_AWAY_AFTER_S,
        sleep_after_s: float = DEFAULT_SLEEP_AFTER_S,
        vacant_after_s: float = DEFAULT_VACANT_AFTER_S,
        entry_window_s: float = DEFAULT_ENTRY_WINDOW_S,
        arrival_window_s: float = DEFAULT_ARRIVAL_WINDOW_S,
        authorisation_s: float = DEFAULT_AUTHORISATION_S,
        wake_at: Any = DEFAULT_WAKE_AT,
        sleep_window: Optional[Sequence[Any]] = None,
        initial_mode: Any = HouseMode.HOME_AWAKE,
        tick_s: float = DEFAULT_TICK_S,
        occupancy: Any = None,
        on_mode_change: Optional[Callable[[ModeChange], None]] = None,
        log_limit: int = DEFAULT_LOG_LIMIT,
    ) -> None:
        self.bedrooms: Tuple[str, ...] = tuple(dict.fromkeys(bedrooms))
        self._rooms: Tuple[str, ...] = tuple(dict.fromkeys(rooms))
        self.apertures: Tuple[Aperture, ...] = tuple(apertures)
        self.known_phone_entities: Tuple[str, ...] = tuple(known_phone_entities)
        self.beyond_partition: Dict[str, str] = dict(beyond_partition or {})
        self.away_after_s = float(away_after_s)
        self.sleep_after_s = float(sleep_after_s)
        self.vacant_after_s = float(vacant_after_s)
        self.entry_window_s = float(entry_window_s)
        self.arrival_window_s = float(arrival_window_s)
        self.authorisation_s = float(authorisation_s)
        self.tick_s = float(tick_s)
        self.wake_at: dtime = _parse_time(wake_at, what="wake_at")
        self.sleep_window: Optional[Tuple[dtime, dtime]] = self._parse_window(
            sleep_window
        )
        if sleep_window is not None:
            # A stated sleep window is also a stated waking hour; two settings
            # disagreeing about when the night ends is a bug waiting to be filed.
            self.wake_at = self.sleep_window[1]

        for name, value in (
            ("away_after_s", self.away_after_s),
            ("sleep_after_s", self.sleep_after_s),
            ("vacant_after_s", self.vacant_after_s),
            ("entry_window_s", self.entry_window_s),
        ):
            if value <= 0.0:
                raise HouseStateConfigurationError(
                    f"{name} must be positive; {value!r} would make the house "
                    "change its mind on the strength of a single reading"
                )

        self._mode: HouseMode = _as_mode(initial_mode)
        self._mode_since: Optional[datetime] = None
        self._by_aperture: Dict[str, Aperture] = {a.entity: a for a in self.apertures}
        self._aperture_state: Dict[str, bool] = {}

        self._occupancy = occupancy
        #: ``None`` until the first reading, so a hub that boots into an occupied
        #: house does not read its own first sample as three people arriving.
        self._bodies: Optional[int] = None
        self._room_states: Dict[str, RoomState] = {}
        self._zero_since: Optional[datetime] = None
        self._bedrooms_only_since: Optional[datetime] = None
        #: ``room behind a partition -> when a return was last placed there``.
        self._sightings: Dict[str, datetime] = {}
        self._bleed_counts: Dict[str, int] = {}

        self._pending_entries: List[EntryEvent] = []
        self._entries: List[EntryEvent] = []
        self._mode_changes: List[ModeChange] = []
        self._intrusions: List[Intrusion] = []
        self._suppressions: List[Suppression] = []
        self._intrusion: Optional[Intrusion] = None
        self._authorised_at: Optional[datetime] = None
        self._authorised_who: str = ""
        self._arrivals: List[ExpectedArrival] = []

        self._on_mode_change = on_mode_change
        self._log_limit = int(log_limit)
        self._handle: Any = None
        self._running = False

    # ------------------------------------------------------------- assembly

    @staticmethod
    def _parse_window(
        window: Optional[Sequence[Any]],
    ) -> Optional[Tuple[dtime, dtime]]:
        if window is None:
            return None
        values = list(window)
        if len(values) != 2:
            raise HouseStateConfigurationError(
                f"sleep_window must be [start, end]; got {window!r}"
            )
        return (
            _parse_time(values[0], what="sleep_window start"),
            _parse_time(values[1], what="sleep_window end"),
        )

    @classmethod
    def from_config(cls, config: Mapping[str, Any], **kwargs: Any) -> "HouseStateModule":
        """Build from a site config.

        The shape, which is the hub's own::

            house_state:
              bedrooms: [bed1, bed2]
              beyond_partition: {bed1: bed2}
              sleep_window: ["22:30", "06:00"]
              apertures:
                front_door: {entity: gate.front_door_contact, room: living}
                bed2_window: sw_bed1.window_contact     # bare entity form
              known_phone_entities: [gate.known_phone]

        Raises:
            HouseStateConfigurationError: on an unknown key. A typo'd
                ``bedroom:`` that fell back to a default would give a house an
                arming policy nobody wrote.
        """
        section: Mapping[str, Any] = dict(config.get("house_state") or {})
        unknown = sorted(set(section) - _CONFIG_KEYS)
        if unknown:
            raise HouseStateConfigurationError(
                f"unknown house_state setting(s) {unknown}; known settings are "
                f"{sorted(_CONFIG_KEYS)}"
            )
        settings: Dict[str, Any] = {
            key: value for key, value in section.items() if key != "apertures"
        }
        settings["apertures"] = _apertures_from(section.get("apertures"))
        settings.update(kwargs)
        return cls(**settings)

    # ------------------------------------------------------- module protocol

    def start(self) -> None:
        """Resolve the occupancy source, learn the sleep window, arm the tick."""
        self._running = True
        self._ensure_occupancy()
        self._load_learned_sleep_window()
        if self.agent is None:
            return
        if self.tick_s > 0.0 and self._handle is None:
            self._handle = self.agent.every(self.tick_s, self.tick, name="house_state")
        # Prime from whatever the house is already publishing. A hub restarting
        # into an occupied house must not read its own first sample as an
        # arrival, so the first evaluation only records.
        self.tick()

    def stop(self) -> None:
        """Cancel the tick. Leaves the mode alone for inspection."""
        self._running = False
        clock = getattr(self.agent, "clock", None)
        if clock is not None and self._handle is not None:
            clock.cancel(self._handle)
        self._handle = None

    def on_state(self, key: str, value: Any) -> None:
        """A device pushed a state. Only apertures and known phones matter here.

        Room sensors reach this module through ``note_presence``, from the
        presence stack, which is the only thing entitled to say what a PIR and a
        radar together mean.
        """
        aperture = self._by_aperture.get(key)
        if aperture is not None:
            self._on_aperture(aperture, value)
            return
        if key in self.known_phone_entities:
            self._evaluate()

    def note_presence(self, room: str, state: RoomState) -> None:
        """The presence module changed a room. Re-read the house.

        Called for every transition, which is what makes the count increase
        visible at the instant it happens rather than up to ``tick_s`` later.
        """
        self._evaluate()

    def tick(self) -> None:
        """Periodic re-evaluation, for the mode timers."""
        self._evaluate()

    # ---------------------------------------------------------------- inputs

    def note_entry(
        self,
        room: Optional[str] = None,
        *,
        source: str = "contact",
        aperture: Optional[str] = None,
        at: Optional[datetime] = None,
    ) -> Optional[Dict[str, Any]]:
        """Record an entry through the envelope and re-evaluate.

        The path a fitted contact takes, and the one another module takes when
        it knows something this one cannot -- a gate barrier lifting, say.

        Note that an entry event on its own never alerts, in any mode except
        ``VACANT``, and never changes the mode. Somebody opening a door is not
        an authorisation: if it were, an intruder would disarm the house on the
        way in.

        Returns:
            The alert payload if this entry produced one, else ``None``.
        """
        now = at or self._now()
        entry = EntryEvent(at=now, room=room, source=source, aperture=aperture)
        self._pending_entries.append(entry)
        self._record(self._entries, entry)
        self._log_event(
            "house.entry",
            now,
            room=room or "",
            source=source,
            aperture=aperture or "",
        )
        return self._evaluate(now)

    def note_authorised(self, who: str = "", *, at: Optional[datetime] = None) -> None:
        """Somebody identified themselves -- a fob at the door, the app, a code.

        This is the one thing that takes an armed house back to ``HOME_AWAKE``,
        because it is the one signal that is an *act* rather than an
        observation. It also clears a latched intrusion: the owner has arrived
        and the house is theirs again.
        """
        now = at or self._now()
        self._authorised_at = now
        self._authorised_who = who
        self._log_event("house.authorised", now, who=who)
        if self._mode is not HouseMode.HOME_AWAKE:
            self._set_mode(
                HouseMode.HOME_AWAKE,
                f"{who or 'somebody'} the house recognises identified themselves",
                now,
            )
        self._intrusion = None
        self._evaluate(now)

    def expect_arrival(
        self,
        at: datetime,
        *,
        who: str = "",
        window_s: Optional[float] = None,
    ) -> ExpectedArrival:
        """Tell the house to expect somebody, so it does not alert on them."""
        arrival = ExpectedArrival(
            at=at,
            who=who,
            window_s=float(self.arrival_window_s if window_s is None else window_s),
        )
        self._arrivals.append(arrival)
        return arrival

    def set_mode(
        self,
        mode: Any,
        *,
        why: str = "set by the owner",
        at: Optional[datetime] = None,
    ) -> HouseMode:
        """Arm or disarm explicitly, from the app.

        The owner's word beats every timer in this file, in both directions.
        """
        now = at or self._now()
        self._set_mode(_as_mode(mode), why, now)
        return self._mode

    def disarm(self, *, why: str = "disarmed from the app") -> HouseMode:
        """Back to ``HOME_AWAKE``, and forget any latched intrusion."""
        self._intrusion = None
        return self.set_mode(HouseMode.HOME_AWAKE, why=why)

    def clear_intrusion(self) -> None:
        """Release the one-alert latch without changing the mode.

        The owner has looked at the notification and told the house to carry on
        watching. Until this or a disarm, a continuing intrusion stays one
        intrusion: a hub that re-raised per room would turn a serious message
        into a stream the owner silences, and the silencing outlives the
        burglary.
        """
        self._intrusion = None

    # ------------------------------------------------------------ evaluation

    def _ensure_occupancy(self) -> None:
        """Late-bind the occupancy source if it was registered after this module.

        Registration order is a property of whoever assembles the hub, and a
        house that believed in nobody forever because ``presence`` happened to
        register second would fail silently -- which is the only kind of failure
        that matters here.
        """
        if self._occupancy is not None and not isinstance(
            self._occupancy, _NullOccupancy
        ):
            return
        found = self._module_with("body_count") or self._module_with("room_state")
        self._occupancy = found or self._occupancy or _NullOccupancy()

    def _evaluate(self, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
        """Read the house, update the mode, and apply the intruder rule once."""
        now = now or self._now()
        self._ensure_occupancy()
        self._sample_sightings(now)
        rooms = self._read_rooms()
        bodies = self._read_bodies(rooms)
        newly_occupied = self._newly_occupied(rooms)
        self._room_states = rooms

        if bodies == 0:
            if self._zero_since is None:
                self._zero_since = now
        else:
            self._zero_since = None

        before = self._bodies
        self._update_mode(bodies, rooms, now)

        payload: Optional[Dict[str, Any]] = None
        if before is not None:
            payload = self._consider(before, bodies, newly_occupied, now)
        self._bodies = bodies
        self._expire_entries(now)
        return payload

    def _consider(
        self,
        bodies_before: int,
        bodies_after: int,
        newly_occupied: Sequence[str],
        now: datetime,
    ) -> Optional[Dict[str, Any]]:
        """The intruder rule, and the only place it is written down.

        Read it as a sequence of refusals, because that is what it is: every
        early return below is a night somebody is not woken.
        """
        if not self.armed:
            # The residents have not said they are away. A guest is a guest.
            return None

        increased = bodies_after > bodies_before
        entry = self._pending_contact_entry(now)
        if entry is None and increased:
            entry = self._inferred_entry(bodies_before, newly_occupied, now)
        if entry is None:
            # Movement alone. Whatever moved, nothing came through the envelope,
            # so nothing is raised -- this is the whole of night_wander.
            return None
        if not increased and not (
            self._mode is HouseMode.VACANT and entry.observed
        ):
            # An opening with no body behind it. In a vacant house a contact
            # that reads open is worth a word on its own; anywhere else it is a
            # window somebody left on the latch.
            return None

        reason = self._suppression(now)
        if reason is not None:
            suppression = Suppression(
                at=now,
                why=reason,
                entry=entry,
                bodies_before=bodies_before,
                bodies_after=bodies_after,
            )
            self._record(self._suppressions, suppression)
            self._pending_entries.clear()
            self._log_event(
                "house.arrival_recognised",
                now,
                why=reason,
                room=entry.room or "",
                source=entry.source,
            )
            _LOG.info("entry at %s recognised: %s", now, reason)
            return None

        if self._intrusion is not None:
            return None  # one intrusion is one alert

        intrusion = Intrusion(
            at=now,
            mode=self._mode,
            entry=entry,
            bodies_before=bodies_before,
            bodies_after=bodies_after,
        )
        self._intrusion = intrusion
        self._record(self._intrusions, intrusion)
        self._pending_entries.clear()
        return self._raise(intrusion)

    def _raise(self, intrusion: Intrusion) -> Optional[Dict[str, Any]]:
        """Hand the intrusion to the agent, which owns the notification policy."""
        self._log_event(
            "house.intruder",
            intrusion.at,
            room=intrusion.entry.room or "",
            source=intrusion.entry.source,
            bodies_before=intrusion.bodies_before,
            bodies_after=intrusion.bodies_after,
            mode=intrusion.mode.value,
        )
        _LOG.warning("intruder: %s", intrusion.message())
        agent = self.agent
        if agent is None:
            return None
        return agent.raise_alert(
            Alert(
                type=ALERT_TYPE,
                # Safety, and therefore uncapped: a house saying somebody may be
                # inside is exactly what the cap must never swallow.
                tier=AlertTier.SAFETY,
                message=intrusion.message(),
                at=intrusion.at,
                room=intrusion.entry.room,
                detail=intrusion.as_dict(),
            )
        )

    # ---------------------------------------------------------- entry sources

    def _pending_contact_entry(self, now: datetime) -> Optional[EntryEvent]:
        """The most recent observed opening still inside the entry window."""
        fresh = [
            entry
            for entry in self._pending_entries
            if (now - entry.at).total_seconds() <= self.entry_window_s
        ]
        return fresh[-1] if fresh else None

    def _inferred_entry(
        self, bodies_before: int, newly_occupied: Sequence[str], now: datetime
    ) -> Optional[EntryEvent]:
        """An entry deduced from arithmetic, where that deduction is sound.

        Two guards, and both are load-bearing:

        * the mode must be one the residents reached by saying nobody is home,
          because in an occupied house a room filling up is a resident crossing
          the hall -- and in ``HOME_ASLEEP`` the interior is not evidence at all;
        * the count must have been **zero**. Nought to one in a sealed house is
          an entry. Two to three, with no contact fitted, is a family spreading
          out, and Phase 1 cannot tell that from a visitor. Silence beats a
          wrong number.
        """
        if self._mode not in _INFERENCE_MODES:
            return None
        if bodies_before != 0:
            return None
        room = self._attribute(newly_occupied, now)
        return EntryEvent(at=now, room=room, source="presence")

    def _attribute(
        self, newly_occupied: Sequence[str], now: datetime
    ) -> Optional[str]:
        """Name the room the body appeared in, preferring the honest answer.

        A node whose radar reaches past a thin partition sees the room next door
        before its own PIR sees anybody. Where the site has described that
        geometry, a recent return placed behind the partition names *that* room
        -- which is how the alert can say ``bed2`` in a house whose only sensor
        there is the bed1 radar. Without the description, the answer is the room
        that actually went occupied, which is where the hub first had them.
        """
        for room in newly_occupied:
            beyond = self.beyond_partition.get(room)
            if beyond is None:
                continue
            seen = self._sightings.get(beyond)
            if seen is not None and (now - seen).total_seconds() <= self.entry_window_s:
                return beyond
        if newly_occupied:
            return newly_occupied[0]
        # Nothing went occupied but the count rose -- possible when the count
        # source is not room-based. The alert says nothing rather than guessing.
        return None

    def _on_aperture(self, aperture: Aperture, value: Any) -> None:
        """A contact changed. Only the opening edge is an entry."""
        opened = _truthy(value)
        was_open = self._aperture_state.get(aperture.entity, False)
        self._aperture_state[aperture.entity] = opened
        if opened and not was_open:
            self.note_entry(
                aperture.room, source="contact", aperture=aperture.name
            )

    def _expire_entries(self, now: datetime) -> None:
        self._pending_entries = [
            entry
            for entry in self._pending_entries
            if (now - entry.at).total_seconds() <= self.entry_window_s
        ]

    # ----------------------------------------------------------- suppression

    def _suppression(self, now: datetime) -> Optional[str]:
        """Why this entry is somebody the house was expecting, or ``None``."""
        if self._known_phone_present():
            return "a phone the house recognises is on the network"
        if self._authorised_at is not None and (
            (now - self._authorised_at).total_seconds() <= self.authorisation_s
        ):
            who = self._authorised_who or "somebody"
            return f"{who} identified themselves at the door"
        for arrival in self._arrivals:
            if arrival.covers(now):
                who = arrival.who or "somebody"
                return f"{who} was expected at {arrival.at:%H:%M}"
        return None

    def _known_phone_present(self) -> bool:
        agent = self.agent
        if agent is None:
            return False
        return any(
            _truthy(agent.state_of(key)) for key in self.known_phone_entities
        )

    # ------------------------------------------------------------------ mode

    def _update_mode(
        self, bodies: int, rooms: Mapping[str, RoomState], now: datetime
    ) -> None:
        """Advance the mode machine. Every edge is stated here and nowhere else."""
        if self._mode_since is None:
            self._mode_since = now

        if self._mode is HouseMode.HOME_AWAKE:
            if bodies == 0 and self._elapsed(self._zero_since, now) >= self.away_after_s:
                self._set_mode(
                    HouseMode.AWAY,
                    f"nobody anywhere for {self.away_after_s / 60:g} minutes",
                    now,
                )
            elif bodies > 0 and self._asleep(rooms, now):
                self._set_mode(
                    HouseMode.HOME_ASLEEP,
                    "everybody the house can account for is in a bedroom",
                    now,
                )
            return

        if self._mode is HouseMode.HOME_ASLEEP:
            # No edge to AWAY, deliberately. Sleeping people are exactly the
            # people a PIR-gated presence stack loses, and a house that re-armed
            # its interior at 3am would alert on the first person out of bed.
            if now >= _next_occurrence(self._mode_since, self.wake_at):
                self._set_mode(HouseMode.HOME_AWAKE, "the house's waking hour", now)
            return

        if self._mode is HouseMode.AWAY:
            # No edge back to HOME on a body appearing: an armed house that
            # disarmed itself for whoever walked in would be no house alarm at
            # all. Only an authorised return or the owner leaves this mode.
            if self._elapsed(self._mode_since, now) >= self.vacant_after_s:
                self._set_mode(
                    HouseMode.VACANT,
                    f"away for {self.vacant_after_s / 3600:g} hours",
                    now,
                )
            return

        # VACANT stays vacant until somebody comes home and says so.

    def _asleep(self, rooms: Mapping[str, RoomState], now: datetime) -> bool:
        """Is the house asleep? Bedroom dwell, or the learned window.

        Both routes are offered because neither is sufficient alone: a household
        with no learned history needs the dwell, and a household whose bedrooms
        have no sensors needs the window.
        """
        occupied = [
            room for room, state in rooms.items() if state is not RoomState.EMPTY
        ]
        if not occupied:
            self._bedrooms_only_since = None
            return False
        if self.sleep_window is not None and _within(now, self.sleep_window):
            return True
        if not self.bedrooms or any(room not in self.bedrooms for room in occupied):
            self._bedrooms_only_since = None
            return False
        if self._bedrooms_only_since is None:
            self._bedrooms_only_since = now
            return False
        return self._elapsed(self._bedrooms_only_since, now) >= self.sleep_after_s

    def _set_mode(self, mode: HouseMode, why: str, at: datetime) -> None:
        if mode is self._mode:
            return
        change = ModeChange(at=at, previous=self._mode, mode=mode, why=why)
        self._mode = mode
        self._mode_since = at
        self._bedrooms_only_since = None
        if not ARMING[mode]:
            # Disarming ends the intrusion: whatever the house was watching, the
            # residents have said it is theirs again.
            self._intrusion = None
        self._record(self._mode_changes, change)
        self._log_event(
            "house.mode",
            at,
            mode=mode.value,
            previous=change.previous.value,
            why=why,
        )
        _LOG.info("%s", change)
        for module in self._mode_listeners():
            # A downstream module raising must not take the house state down
            # with it: this runs inside a clock callback, and a dead scheduler
            # is a house that never changes its mind again.
            try:
                module.note_house_mode(mode)
            except Exception:  # pragma: no cover - defensive
                _LOG.exception("note_house_mode failed; house state continues")
        if self._on_mode_change is not None:
            self._on_mode_change(change)

    @staticmethod
    def _elapsed(since: Optional[datetime], now: datetime) -> float:
        if since is None:
            return 0.0
        return max(0.0, (now - since).total_seconds())

    # -------------------------------------------------------------- occupancy

    def _read_rooms(self) -> Dict[str, RoomState]:
        occupancy = self._occupancy or _NullOccupancy()
        rooms = self._rooms or tuple(getattr(occupancy, "rooms", ()) or ())
        reader = getattr(occupancy, "room_state", None)
        if reader is None:
            return {}
        return {room: reader(room) for room in rooms}

    def _read_bodies(self, rooms: Mapping[str, RoomState]) -> int:
        """How many people the house can account for.

        A lower bound and treated as one: two people in the same room count
        once, because a PIR and a single-target radar cannot tell them apart.
        Only *changes* in this number are ever used.
        """
        occupancy = self._occupancy
        counter = getattr(occupancy, "body_count", None)
        if callable(counter):
            return int(counter())
        return sum(1 for state in rooms.values() if state is not RoomState.EMPTY)

    def _newly_occupied(self, rooms: Mapping[str, RoomState]) -> Tuple[str, ...]:
        """Rooms that were empty at the last reading and are not now."""
        return tuple(
            room
            for room, state in rooms.items()
            if state is not RoomState.EMPTY
            and self._room_states.get(room, RoomState.EMPTY) is RoomState.EMPTY
        )

    def _sample_sightings(self, now: datetime) -> None:
        """Note radar returns the presence stack placed behind a partition.

        The presence module refuses such a return as evidence of occupancy in
        its own room, correctly, and counts it. That count going up means a body
        was measured beyond the wall -- which is evidence about the room on the
        other side, and the only evidence a three-node install has about a room
        with no node in it.
        """
        if not self.beyond_partition:
            return
        snapshot = getattr(self._occupancy, "snapshot", None)
        if not callable(snapshot):
            return
        try:
            zones = snapshot()
        except Exception:  # pragma: no cover - defensive
            return
        for room, beyond in self.beyond_partition.items():
            zone = zones.get(room) if isinstance(zones, Mapping) else None
            if not isinstance(zone, Mapping):
                continue
            count = int(zone.get("bleed_rejections", 0) or 0)
            previous = self._bleed_counts.get(room)
            self._bleed_counts[room] = count
            # The first sample only establishes a baseline. A hub that restarted
            # next to a node with a lifetime bleed count of four hundred has not
            # just watched somebody climb through a window.
            if previous is not None and count > previous:
                self._sightings[beyond] = now

    # ----------------------------------------------------------- read model

    @property
    def mode(self) -> HouseMode:
        """What the house currently believes is happening."""
        return self._mode

    @property
    def mode_since(self) -> Optional[datetime]:
        return self._mode_since

    @property
    def zones(self) -> Tuple[ArmZone, ...]:
        """What is armed right now."""
        return ARMING[self._mode]

    @property
    def armed(self) -> bool:
        """Is anything armed at all? The third term of the intruder rule."""
        return bool(self.zones)

    def armed_for(self, zone: ArmZone) -> bool:
        """Is this zone armed?"""
        return zone in self.zones

    @property
    def perimeter_armed(self) -> bool:
        return self.armed_for(ArmZone.PERIMETER)

    @property
    def interior_armed(self) -> bool:
        """False in ``HOME_ASLEEP``. That is the whole night-wander guarantee."""
        return self.armed_for(ArmZone.INTERIOR)

    def is_armed_for_room(self, room: str) -> bool:
        """May anything observed *inside* ``room`` contribute to an alert?"""
        return self.interior_armed

    @property
    def bodies(self) -> int:
        """The last body count read, or zero before the first reading."""
        return self._bodies or 0

    @property
    def vacant(self) -> bool:
        return self._mode is HouseMode.VACANT

    @property
    def occupied(self) -> bool:
        return self.bodies > 0

    @property
    def intrusion(self) -> Optional[Intrusion]:
        """The intrusion currently being held, if any."""
        return self._intrusion

    def intrusions(self) -> Tuple[Intrusion, ...]:
        return tuple(self._intrusions)

    def suppressions(self) -> Tuple[Suppression, ...]:
        return tuple(self._suppressions)

    def entries(self) -> Tuple[EntryEvent, ...]:
        return tuple(self._entries)

    def mode_changes(self) -> Tuple[ModeChange, ...]:
        return tuple(self._mode_changes)

    def expected_arrivals(self) -> Tuple[ExpectedArrival, ...]:
        return tuple(self._arrivals)

    def snapshot(self) -> Dict[str, Any]:
        """Everything the app or the support line wants about the house."""
        return {
            "mode": self._mode.value,
            "mode_since": self._mode_since,
            "armed": self.armed,
            "zones": [zone.value for zone in self.zones],
            "bodies": self.bodies,
            "bedrooms": list(self.bedrooms),
            "rooms": {room: state.value for room, state in self._room_states.items()},
            "intrusion": self._intrusion.as_dict() if self._intrusion else None,
            "entries": [entry.as_dict() for entry in self._entries[-10:]],
            "suppressions": [s.as_dict() for s in self._suppressions[-10:]],
            "mode_changes": [c.as_dict() for c in self._mode_changes[-10:]],
        }

    # ------------------------------------------------------------- plumbing

    def _now(self) -> datetime:
        return self.agent.clock.now

    def _module_with(self, attribute: str) -> Any:
        """Find a registered module offering a capability, without importing it."""
        modules = getattr(self.agent, "modules", None) or {}
        for module in modules.values():
            if module is self:
                continue
            if callable(getattr(module, attribute, None)):
                return module
        return None

    def _mode_listeners(self) -> List[Any]:
        modules = getattr(self.agent, "modules", None) or {}
        return [
            module
            for module in modules.values()
            if module is not self
            and callable(getattr(module, "note_house_mode", None))
        ]

    def _load_learned_sleep_window(self) -> None:
        """Take a learned bedtime from the store, if one has been learned.

        The store is the only place a learned pattern may come from, and an
        absent or malformed value leaves the configured behaviour alone rather
        than inventing a bedtime.
        """
        store = getattr(self.agent, "store", None)
        getter = getattr(store, "get_config", None)
        if not callable(getter):
            return
        try:
            learned = getter("house_state.sleep_window", None)
        except Exception:  # pragma: no cover - defensive
            return
        if not learned:
            return
        try:
            window = self._parse_window(list(learned))
        except (HouseStateConfigurationError, TypeError):
            _LOG.warning("ignoring malformed learned sleep window %r", learned)
            return
        if window is not None:
            self.sleep_window = window
            self.wake_at = window[1]

    def _log_event(self, kind: str, at: datetime, **fields: Any) -> None:
        store = getattr(self.agent, "store", None)
        logger = getattr(store, "log_event", None)
        if callable(logger):
            logger(kind, at, **fields)

    def _record(self, log: List[Any], item: Any) -> None:
        log.append(item)
        if len(log) > self._log_limit:
            del log[: len(log) - self._log_limit]

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<HouseStateModule {self._mode.value} armed={self.armed} "
            f"bodies={self.bodies}>"
        )


# ---------------------------------------------------------------- helpers


def _as_mode(value: Any) -> HouseMode:
    """Coerce a config string or enum to a :class:`HouseMode`."""
    if isinstance(value, HouseMode):
        return value
    try:
        return HouseMode(str(value))
    except ValueError:
        raise HouseStateConfigurationError(
            f"{value!r} is not a house mode; expected one of "
            f"{[m.value for m in HouseMode]}"
        ) from None


def _within(now: datetime, window: Tuple[dtime, dtime]) -> bool:
    """Is the local time inside a window that may cross midnight?"""
    start, end = window
    current = now.time()
    if start <= end:
        return start <= current < end
    return current >= start or current < end


def _apertures_from(spec: Any) -> Tuple[Aperture, ...]:
    """Build apertures from the config's mapping form.

    Accepts ``name: entity`` and ``name: {entity: ..., room: ...}``, because a
    site with one door should not have to write a mapping to say so.
    """
    if not spec:
        return ()
    if not isinstance(spec, Mapping):
        raise HouseStateConfigurationError(
            "apertures must be a mapping of name to entity or to "
            "{entity: ..., room: ...}"
        )
    apertures: List[Aperture] = []
    for name, value in spec.items():
        if isinstance(value, str):
            apertures.append(Aperture(name=str(name), entity=value))
            continue
        if isinstance(value, Mapping) and value.get("entity"):
            unknown = sorted(set(value) - {"entity", "room"})
            if unknown:
                raise HouseStateConfigurationError(
                    f"aperture {name!r}: unknown setting(s) {unknown}"
                )
            apertures.append(
                Aperture(
                    name=str(name),
                    entity=str(value["entity"]),
                    room=value.get("room"),
                )
            )
            continue
        raise HouseStateConfigurationError(
            f"aperture {name!r}: needs an entity to read; got {value!r}"
        )
    return tuple(apertures)
