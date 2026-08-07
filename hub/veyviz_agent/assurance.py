"""Assurance: watching one person's daily routine, and saying so when it breaks.

WHAT THIS MODULE PROMISES
-------------------------
An elderly parent lives alone in the house. Their family lives somewhere else,
often in another country, and they telephone to ask a question they cannot
really answer: *is everything alright?* This module answers it from the presence
sensors already fitted, with no camera, no wearable, and no button anybody has
to remember to press -- because the failure mode being guarded against is
precisely a person who cannot reach a button.

It learns the household's own rhythm rather than being told one. There is no
"expected wake time" in any configuration file here: a retired schoolteacher who
rises at 05:15 and a night-shift nurse who rises at 14:00 are both perfectly
well, and a product that shipped one number would alarm one of them every day
until they switched it off. What is anomalous is *this person* not doing *this
person's* usual thing, which is a statement that can only be made after watching
for a while -- so before :data:`DEFAULT_MIN_DAYS` days of history, this module
says nothing at all. Silence beats a wrong number, and a false alarm on day two
is how a family learns to ignore the alarm on day two hundred.

THE HEARTBEAT IS THE MOST IMPORTANT THING IN THIS FILE
------------------------------------------------------
Every other check here has a benign failure: it alerts when it should not, and
somebody makes a phone call and finds out everything is fine. The heartbeat
guards the failure with no symptom at all -- *monitoring stopped and nobody
noticed*. A hub that has crashed, a presence node that has dropped off the WiFi,
a router replaced by a well-meaning nephew: in every one of those cases this
module sees no motion, forever, and a naive implementation reports a perfectly
calm house. The family, who were told the house was being watched, believe it.

**A safety promise that fails silently is worse than never having made it**,
because it displaces the phone call that would otherwise have happened. So the
heartbeat is not optional and not a diagnostic. It is a SAFETY alert, uncapped,
and it fires on three distinct failures:

1. **The sensors have gone quiet in the way that means "offline", not "asleep".**
   The distinction is exactly the one :data:`sim.esphome_api.UNAVAILABLE`
   exists for. A person asleep produces no state changes; a node that has
   dropped produces no *readable state at all*, because the API client marks
   every cached value unavailable the moment the connection goes. So liveness
   is measured by asking whether the sensors can still be **read**, never by
   how recently somebody moved -- otherwise a quiet night would be reported as
   a failure and a dead node as a quiet night, which is the wrong way round on
   both counts.
2. **The hub itself stopped scheduling.** Each beat records the time; a beat
   that arrives far later than its period means the hub was hung, suspended or
   rebooting, and that gap is a window in which nothing was being watched. The
   last beat is persisted, so the gap is still visible across a restart.
3. **Nothing is beating at all.** A dead hub cannot alert -- no software on the
   dead machine can. That is why :meth:`AssuranceModule.beat` also publishes
   outward through the cloud module's queue: something outside the house has to
   notice the silence. This module cannot make the external watchdog exist, but
   it can make sure it has something to watch, and it refuses to claim
   monitoring is live when it cannot see the sensors.

WHAT IT LOOKS AT
----------------
Presence transitions, and nothing else. Room occupancy from ``presence.py``,
which is already the hybrid of PIR and radar and already knows the difference
between a person and a neighbour's radar bleed. Assurance adds the time axis:

* **rising** -- the first activity anywhere on a given day,
* **markers** -- the first activity in named rooms, so "the kitchen was not used
  this morning" is expressible; that is a different fact from "no movement at
  all", and for somebody who has fallen it is often the earlier one,
* **quiet** -- an unbroken stretch of no activity during the hours this person
  is normally up.

Each is compared against its own learned median, with a tolerance derived from
the household's own variability rather than a fixed slack, floored so that a
metronomic household does not get alarmed over twenty minutes.

TIME
----
Every instant comes from ``agent.clock``. Nothing here reads wall time; a module
about "by 08:30 on a normal Tuesday" that called ``datetime.now()`` could not be
tested at all, and this is the one module whose tests have to cover months.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from veyviz_agent.types import Alert, AlertTier, RoomState

_LOG = logging.getLogger("veyviz.assurance")

__all__ = [
    # errors
    "AssuranceConfigurationError",
    # constants
    "DEFAULT_HEARTBEAT_S",
    "DEFAULT_MISS_FACTOR",
    "DEFAULT_OFFLINE_AFTER_S",
    "DEFAULT_QUIET_MAX_S",
    "DEFAULT_ACTIVE_HOURS_S",
    "DEFAULT_LEARN_DAYS",
    "DEFAULT_MIN_DAYS",
    "DEFAULT_TOLERANCE_K",
    "DEFAULT_MIN_TOLERANCE_S",
    "DEFAULT_MAX_TOLERANCE_S",
    "MARKER_SERIES",
    "RISING",
    "QUIET",
    # alert types
    "MONITORING_ALERT",
    "GAP_ALERT",
    "ROUTINE_ALERT",
    "QUIET_ALERT",
    "RESUMED_ALERT",
    # vocabulary
    "Marker",
    "Routine",
    "AssuranceModule",
]


# ------------------------------------------------------------------ constants

#: Fifteen minutes between beats. Short enough that a family finds out about a
#: dead hub within the hour; long enough that it is a handful of rows a day.
DEFAULT_HEARTBEAT_S = 900.0

#: A beat that arrives more than this many periods late means the hub was not
#: running. Three, rather than two, so an ordinary scheduling hiccup on a busy
#: hub does not report itself as an outage.
DEFAULT_MISS_FACTOR = 3.0

#: How long every watched sensor may be unreadable before the family is told
#: monitoring has stopped. Thirty minutes covers a router reboot and a WiFi
#: reconnect with its backoff; it does not cover a node that has died.
DEFAULT_OFFLINE_AFTER_S = 1800.0

#: How long a person may be still, during the hours they are normally up,
#: before somebody is told. Four hours: long enough for an afternoon nap or a
#: long bath, short enough to matter after a fall.
DEFAULT_QUIET_MAX_S = 4 * 3600.0

#: How far back the routine is learned from.
DEFAULT_LEARN_DAYS = 21.0

#: Days of history a marker needs before it may ever raise an alert. A week,
#: which is also the shortest span that contains one of every weekday.
DEFAULT_MIN_DAYS = 7

#: Tolerance is ``k`` times the household's own median absolute deviation.
DEFAULT_TOLERANCE_K = 3.0

#: Floor on that tolerance. A household that has risen at 06:31 for three weeks
#: has an MAD near zero, and alerting them at 06:35 would be intolerable.
DEFAULT_MIN_TOLERANCE_S = 90 * 60.0

#: Ceiling on it. Beyond four hours the check has stopped being a check; a
#: household this irregular gets the quiet-stretch guard instead, and the app
#: says so rather than pretending the marker is being watched.
DEFAULT_MAX_TOLERANCE_S = 4 * 3600.0

#: How long after their usual rising time the household is assumed to still be
#: up. The quiet-stretch check runs only inside this window: past it, silence is
#: a person in bed, and a check that did not know that would ring every night.
DEFAULT_ACTIVE_HOURS_S = 15 * 3600.0

#: Slow check period. The heartbeat has its own, faster, timer.
DEFAULT_TICK_S = 300.0

#: The store series every marker is recorded into, tagged by marker name. One
#: series rather than one per marker, so a household with six markers is six
#: rows a day and the retention policy already covers it.
MARKER_SERIES = "assurance.marker"

#: The marker name for "first activity anywhere today".
RISING = "rising"

#: The pseudo-marker name used by the quiet-stretch alert, for de-duplication.
QUIET = "quiet"

#: Alert types. Fixed here so the app cannot drift away from them.
MONITORING_ALERT = "monitoring_stopped"
GAP_ALERT = "monitoring_gap"
ROUTINE_ALERT = "routine_break"
QUIET_ALERT = "no_activity"
RESUMED_ALERT = "monitoring_resumed"

#: Config key the last beat is persisted under, so a gap survives a reboot.
HEARTBEAT_KEY = "assurance.heartbeat"

DEFAULT_LOG_LIMIT = 500

_TRUE_WORDS = frozenset({"on", "true", "yes", "1", "detected"})


class AssuranceConfigurationError(ValueError):
    """A monitoring promise that cannot be kept as described.

    Raised at load time. A marker naming a room with no sensor in it would be a
    promise to watch something the hub cannot see, and the whole point of this
    module is that its promises are real.
    """


# -------------------------------------------------------------- state reading


def _truthy(value: Any) -> bool:
    """Read a binary entity without inventing an answer for an unknown one."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in _TRUE_WORDS
    if isinstance(value, (int, float)):
        number = float(value)
        return not math.isnan(number) and bool(number)
    return False


def _readable(value: Any) -> bool:
    """Can this entity be read at all right now?

    The heartbeat's whole basis. ``UNAVAILABLE`` -- and the NaN real firmware
    sends with ``missing_state`` -- mean the hub has no current knowledge of
    this sensor, which is a different thing from the sensor reporting nothing
    interesting. Duck-typed rather than imported, because the hub must not
    import the simulator.
    """
    if value is None:
        return False
    if isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return not math.isnan(float(value))
    if isinstance(value, str):
        return True
    # Anything else is a sentinel object: UNAVAILABLE is exactly this case, and
    # it is deliberately not compared or coerced -- doing arithmetic on it
    # raises, which is the behaviour that stops it being averaged into a total.
    return False


def _seconds_into_day(at: datetime) -> float:
    """Local seconds since midnight. The unit every marker is learned in."""
    return at.hour * 3600.0 + at.minute * 60.0 + at.second + at.microsecond / 1e6


def _median(values: Sequence[float]) -> float:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


# ------------------------------------------------------------------ vocabulary


@dataclass(frozen=True)
class Marker:
    """One thing that normally happens once a day, and where to see it.

    Args:
        name: what it is called in an alert -- ``rising``, ``kitchen``.
        rooms: the rooms whose activity counts as this marker happening. Empty
            means any room, which is what :data:`RISING` uses.
        description: plain language for the alert. A family reading "the
            kitchen has not been used" understands it; "marker kitchen_first
            exceeded its threshold" is a message written for the wrong reader.
        quiet_max_s: overrides the module's quiet stretch for this marker's
            rooms. Unused by default and present because a bathroom and a living
            room are not the same kind of silence.
    """

    name: str
    rooms: Tuple[str, ...] = ()
    description: str = ""
    quiet_max_s: Optional[float] = None

    def __post_init__(self) -> None:
        if not self.name:
            raise AssuranceConfigurationError("a marker must have a name")

    def matches(self, room: str) -> bool:
        """Does activity in this room count as this marker?"""
        return not self.rooms or room in self.rooms

    def title(self) -> str:
        if self.description:
            return self.description
        if self.name == RISING:
            return "the first movement of the day"
        return f"the first movement in the {self.name}"

    @classmethod
    def from_mapping(cls, name: str, spec: Any) -> "Marker":
        """Build from config. ``kitchen: [kitchen]`` and the long form both work."""
        if spec is None:
            return cls(name=str(name), rooms=(str(name),))
        if isinstance(spec, str):
            return cls(name=str(name), rooms=(spec,))
        if isinstance(spec, (list, tuple)):
            return cls(name=str(name), rooms=tuple(str(r) for r in spec))
        if isinstance(spec, Mapping):
            unknown = sorted(set(spec) - {"rooms", "description", "quiet_max_s"})
            if unknown:
                raise AssuranceConfigurationError(
                    f"marker {name!r}: unknown setting(s) {unknown}"
                )
            rooms = spec.get("rooms") or ()
            if isinstance(rooms, str):
                rooms = [rooms]
            quiet = spec.get("quiet_max_s")
            return cls(
                name=str(name),
                rooms=tuple(str(r) for r in rooms),
                description=str(spec.get("description") or ""),
                quiet_max_s=None if quiet is None else float(quiet),
            )
        raise AssuranceConfigurationError(
            f"marker {name!r}: expected a room, a list of rooms or a mapping; "
            f"got {spec!r}"
        )


@dataclass(frozen=True)
class Routine:
    """What this household normally does, and how reliably.

    Args:
        marker: which marker this describes.
        median_s: the usual time, as seconds since local midnight.
        spread_s: median absolute deviation of that time. The household's own
            irregularity, which is what the tolerance is built from -- a family
            that varies by two hours must not be judged against one that does
            not.
        days: how many distinct days the fit is drawn from.
    """

    marker: str
    median_s: float
    spread_s: float
    days: int

    def tolerance_s(
        self,
        *,
        k: float = DEFAULT_TOLERANCE_K,
        floor: float = DEFAULT_MIN_TOLERANCE_S,
        ceiling: float = DEFAULT_MAX_TOLERANCE_S,
    ) -> float:
        """How late is late, for this household."""
        return max(floor, min(ceiling, k * self.spread_s))

    def deadline(
        self,
        day_start: datetime,
        *,
        k: float = DEFAULT_TOLERANCE_K,
        floor: float = DEFAULT_MIN_TOLERANCE_S,
        ceiling: float = DEFAULT_MAX_TOLERANCE_S,
    ) -> datetime:
        """The instant after which this marker not having happened is news."""
        return day_start + timedelta(
            seconds=self.median_s + self.tolerance_s(k=k, floor=floor, ceiling=ceiling)
        )

    def usual(self, day_start: datetime) -> datetime:
        """When this normally happens, for the sentence the family reads."""
        return day_start + timedelta(seconds=self.median_s)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "marker": self.marker,
            "median_s": self.median_s,
            "spread_s": self.spread_s,
            "days": self.days,
        }

    @classmethod
    def fit(cls, marker: str, samples: Sequence[Tuple[date, float]]) -> Optional["Routine"]:
        """Fit from one sample per day, or return ``None`` if there is not enough.

        ``None`` is a real answer and the caller must treat it as one: an
        unlearned routine may never raise an alert. A model fitted from three
        days would encode last week's houseguest as this person's normal life.
        """
        by_day: Dict[date, float] = {}
        for day, value in samples:
            # First value of the day wins: a marker is the *first* activity, and
            # a rollup that returned an hourly mean must not be able to move it.
            by_day.setdefault(day, value)
        if not by_day:
            return None
        values = list(by_day.values())
        median = _median(values)
        spread = _median([abs(value - median) for value in values])
        return cls(marker=marker, median_s=median, spread_s=spread, days=len(by_day))


# --------------------------------------------------------------- config keys

_CONFIG_KEYS = frozenset(
    {
        "rooms",
        "markers",
        "watch_entities",
        "motion_entities",
        "contacts",
        "heartbeat_s",
        "miss_factor",
        "offline_after_s",
        "quiet_max_s",
        "active_hours_s",
        "learn_days",
        "min_days",
        "tolerance_k",
        "min_tolerance_s",
        "max_tolerance_s",
        "tick_s",
        "min_sensors",
    }
)


# --------------------------------------------------------------------- module


class AssuranceModule:
    """Routine monitoring with a mandatory heartbeat, as an agent module.

    Registered like any other::

        agent.register("assurance", AssuranceModule.from_config(config))

    Occupancy is found by duck typing -- any registered module with
    ``room_state`` -- and activity also arrives as ``note_presence`` pushes, so
    this module and ``presence`` do not import each other.

    Args:
        rooms: the rooms this person's day is measured across. Defaults to
            whatever the occupancy module reports.
        markers: the daily events to watch. A ``rising`` marker over every room
            is always present, because "they got up" is the one event every
            household has.
        watch_entities: the sensor entities whose *readability* is the liveness
            signal. Without these the module cannot tell "asleep" from
            "offline", so it says so at load time rather than quietly monitoring
            nothing.
        motion_entities: raw binary sensors that also count as activity, for a
            site with no presence module.
        contacts: who to tell. Carried on every alert so the notifier and the
            app both know, without this module knowing how to send anything.
        heartbeat_s: beat period.
        miss_factor: how many periods late a beat may be before the gap is
            reported.
        offline_after_s: how long every watched sensor may be unreadable before
            the family is told monitoring has stopped.
        quiet_max_s: longest silence tolerated during the person's active hours.
        active_hours_s: how long after the usual rising time the quiet check
            applies. Past it, silence is somebody asleep.
        learn_days / min_days: the learning window and the refusal threshold.
        tolerance_k / min_tolerance_s / max_tolerance_s: how the deadline is
            derived from the household's own variability.
        tick_s: routine-check period.
        min_sensors: how many watched entities must be readable for monitoring
            to count as live. One, by default: a house with three nodes and one
            surviving node is degraded, not blind.
    """

    #: Injected by ``agent.register``.
    agent: Any = None

    def __init__(
        self,
        *,
        rooms: Iterable[str] = (),
        markers: Iterable[Marker] = (),
        watch_entities: Iterable[str] = (),
        motion_entities: Iterable[str] = (),
        contacts: Iterable[str] = (),
        heartbeat_s: float = DEFAULT_HEARTBEAT_S,
        miss_factor: float = DEFAULT_MISS_FACTOR,
        offline_after_s: float = DEFAULT_OFFLINE_AFTER_S,
        quiet_max_s: float = DEFAULT_QUIET_MAX_S,
        active_hours_s: float = DEFAULT_ACTIVE_HOURS_S,
        learn_days: float = DEFAULT_LEARN_DAYS,
        min_days: int = DEFAULT_MIN_DAYS,
        tolerance_k: float = DEFAULT_TOLERANCE_K,
        min_tolerance_s: float = DEFAULT_MIN_TOLERANCE_S,
        max_tolerance_s: float = DEFAULT_MAX_TOLERANCE_S,
        tick_s: float = DEFAULT_TICK_S,
        min_sensors: int = 1,
        log_limit: int = DEFAULT_LOG_LIMIT,
    ) -> None:
        self._rooms: Tuple[str, ...] = tuple(dict.fromkeys(rooms))
        self.watch_entities: Tuple[str, ...] = tuple(dict.fromkeys(watch_entities))
        self.motion_entities: Tuple[str, ...] = tuple(dict.fromkeys(motion_entities))
        self.contacts: Tuple[str, ...] = tuple(contacts)
        self.heartbeat_s = float(heartbeat_s)
        self.miss_factor = float(miss_factor)
        self.offline_after_s = float(offline_after_s)
        self.quiet_max_s = float(quiet_max_s)
        self.active_hours_s = float(active_hours_s)
        self.learn_days = float(learn_days)
        self.min_days = int(min_days)
        self.tolerance_k = float(tolerance_k)
        self.min_tolerance_s = float(min_tolerance_s)
        self.max_tolerance_s = float(max_tolerance_s)
        self.tick_s = float(tick_s)
        self.min_sensors = int(min_sensors)

        if self.heartbeat_s <= 0.0:
            raise AssuranceConfigurationError(
                "heartbeat_s must be positive. A monitoring promise with no "
                "heartbeat is the failure this module exists to prevent."
            )
        if self.miss_factor < 1.0:
            raise AssuranceConfigurationError("miss_factor must be at least 1")
        if self.min_days < 1:
            raise AssuranceConfigurationError(
                "min_days must be at least 1; a routine fitted from no days is "
                "not a routine"
            )

        self.markers: Tuple[Marker, ...] = _with_rising(markers)

        #: ``marker -> the fitted routine``, or absent where it is not learned.
        self._routines: Dict[str, Routine] = {}
        #: ``marker -> when it happened today``.
        self._today: Dict[str, datetime] = {}
        self._day: Optional[date] = None
        self._last_activity: Optional[datetime] = None
        self._last_activity_room: str = ""
        self._occupied: Dict[str, bool] = {}

        self._last_beat: Optional[datetime] = None
        self._offline_since: Optional[datetime] = None
        self._monitoring_ok: bool = True
        #: ``(day, marker)`` pairs already raised, so a family gets one message
        #: about one morning rather than one every five minutes until noon.
        self._raised: set = set()
        self._log_limit = int(log_limit)
        #: Everything this module concluded, for the app and the support line.
        self.journal: List[Dict[str, Any]] = []

        self._tick_handle: Any = None
        self._beat_handle: Any = None
        self._running = False

    # --------------------------------------------------------------- assembly

    @classmethod
    def from_config(cls, config: Mapping[str, Any], **kwargs: Any) -> "AssuranceModule":
        """Build from a site config.

        The shape, which is the hub's own::

            assurance:
              rooms: [living, kitchen, bed1, bath1]
              markers:
                kitchen: [kitchen]
                bath1: {rooms: [bath1], description: "the bathroom being used"}
              watch_entities:
                - presence_living.pir
                - presence_bed1.pir
              contacts: ["daughter", "son"]

        Raises:
            AssuranceConfigurationError: on an unknown key. A mistyped
                ``quiet_max`` that fell back to a default would be a promise
                nobody wrote and nobody could find.
        """
        section: Mapping[str, Any] = dict(config.get("assurance") or {})
        unknown = sorted(set(section) - _CONFIG_KEYS)
        if unknown:
            raise AssuranceConfigurationError(
                f"unknown assurance setting(s) {unknown}; known settings are "
                f"{sorted(_CONFIG_KEYS)}"
            )
        settings: Dict[str, Any] = {
            key: value
            for key, value in section.items()
            if key not in {"markers", "min_days", "min_sensors"}
        }
        settings["markers"] = [
            Marker.from_mapping(name, spec)
            for name, spec in (section.get("markers") or {}).items()
        ]
        if section.get("min_days") is not None:
            settings["min_days"] = int(section["min_days"])
        if section.get("min_sensors") is not None:
            settings["min_sensors"] = int(section["min_sensors"])
        settings.update(kwargs)
        return cls(**settings)

    # -------------------------------------------------------- module protocol

    def start(self) -> None:
        """Learn what is known, check the gap since the last beat, arm the timers.

        The order matters. The persisted heartbeat is read *before* the first
        beat overwrites it, because the interesting number is how long the hub
        was not running -- which is exactly the number a restart destroys if it
        stamps the clock first.
        """
        self._running = True
        if self.agent is None:
            return
        self._last_beat = self._stored_beat()
        self.refit()
        if self.tick_s > 0.0 and self._tick_handle is None:
            self._tick_handle = self.agent.every(self.tick_s, self.tick, name="assurance")
        if self._beat_handle is None:
            self._beat_handle = self.agent.every(
                self.heartbeat_s, self.beat, name="assurance.heartbeat"
            )
        self.beat()
        self.tick()

    def stop(self) -> None:
        """Cancel the timers.

        Deliberately loud about it: a module whose whole promise is "you will be
        told if watching stops" logs its own shutdown, so the last line in the
        journal before a silence says what caused the silence.
        """
        self._running = False
        clock = getattr(self.agent, "clock", None)
        if clock is not None:
            if self._tick_handle is not None:
                clock.cancel(self._tick_handle)
            if self._beat_handle is not None:
                clock.cancel(self._beat_handle)
        self._tick_handle = None
        self._beat_handle = None
        self._log_event("assurance.stopped", self._now())

    def on_state(self, key: str, value: Any) -> None:
        """A device pushed a state. Only a raw motion sensor is activity here.

        Room occupancy arrives through :meth:`note_presence` instead, from the
        presence stack, which is the only thing entitled to say what a PIR and a
        radar together mean. ``motion_entities`` exists for a site with no
        presence module at all.
        """
        if key in self.motion_entities and _truthy(value):
            self.note_activity(self._room_of(key), self._now())

    def note_presence(self, room: str, state: Any) -> None:
        """The presence module changed a room.

        Any state above ``EMPTY`` is activity: this module is asking "did
        somebody move", not "is the room settled", and a walk-through that never
        reaches OCCUPIED is still a person walking.
        """
        occupied = state is not RoomState.EMPTY
        was = self._occupied.get(room, False)
        self._occupied[room] = occupied
        if occupied and not was:
            self.note_activity(room, self._now())

    def tick(self) -> None:
        """Run the routine checks."""
        if self.agent is None:
            return
        now = self._now()
        self._roll_day(now)
        self._check_markers(now)
        self._check_quiet(now)

    # ------------------------------------------------------------- heartbeat

    def beat(self) -> Dict[str, Any]:
        """One heartbeat: prove monitoring is alive, or say that it is not.

        Returns the beat's own record, so a test and a diagnostics page can both
        see what it concluded rather than inferring it from the alerts.
        """
        if self.agent is None:
            return {}
        now = self._now()
        previous = self._last_beat
        gap_s = None if previous is None else max(0.0, (now - previous).total_seconds())

        readable, watched = self.sensors_readable()
        live = watched == 0 or readable >= self.min_sensors
        if live:
            self._offline_since = None
        elif self._offline_since is None:
            self._offline_since = now

        record: Dict[str, Any] = {
            "at": now,
            "gap_s": gap_s,
            "sensors_readable": readable,
            "sensors_watched": watched,
            "live": live,
            "routines": len(self._routines),
        }
        self._last_beat = now
        self._put_config(HEARTBEAT_KEY, now)
        self._log_event(
            "assurance.heartbeat",
            now,
            gap_s=gap_s if gap_s is not None else -1.0,
            readable=readable,
            watched=watched,
            live=live,
        )
        # Outward, to whatever is outside the house. A hub that has died cannot
        # send this, which is precisely the point: the absence of these is the
        # only signal that can catch the failure no software on this machine
        # can report. Queued, never posted -- nothing here blocks or retries.
        self._publish(record)

        if gap_s is not None and gap_s > self.heartbeat_s * self.miss_factor:
            self._raise_gap(previous, now, gap_s)
        self._check_liveness(now, readable, watched)
        self._record(self.journal, {"kind": "heartbeat", **record})
        return record

    def sensors_readable(self) -> Tuple[int, int]:
        """``(readable, watched)`` right now.

        Readability, not recency. A person asleep changes nothing for eight
        hours and every sensor still reads; a node that dropped off the network
        reads ``UNAVAILABLE`` on every entity from the instant the connection
        went. Measuring the wrong one of those two turns a quiet night into an
        alarm and a dead node into a calm house.
        """
        if not self.watch_entities:
            return 0, 0
        readable = sum(
            1 for key in self.watch_entities if _readable(self.agent.state_of(key))
        )
        return readable, len(self.watch_entities)

    def _check_liveness(self, now: datetime, readable: int, watched: int) -> None:
        """Tell the family if monitoring has stopped, and if it comes back."""
        if watched == 0:
            return
        offline_for = (
            0.0
            if self._offline_since is None
            else (now - self._offline_since).total_seconds()
        )
        if self._offline_since is not None and offline_for >= self.offline_after_s:
            if self._monitoring_ok:
                self._monitoring_ok = False
                self._raise(
                    Alert(
                        type=MONITORING_ALERT,
                        # Uncapped, and the highest tier there is. This is not a
                        # diagnostic about a WiFi link: it is the house saying
                        # it can no longer keep the promise the family is
                        # relying on, and the only wrong response is silence.
                        tier=AlertTier.SAFETY,
                        message=(
                            "The sensors in the house have not been reachable for "
                            f"{offline_for / 60:.0f} minutes, so nobody is being "
                            "watched at the moment. This is a message about the "
                            "monitoring, not about anybody in the house -- but it "
                            "means we cannot tell you they are alright, and "
                            "somebody should telephone."
                        ),
                        at=now,
                        detail={
                            "since": self._offline_since,
                            "offline_s": offline_for,
                            "sensors_readable": readable,
                            "sensors_watched": watched,
                            "contacts": list(self.contacts),
                        },
                    )
                )
            return
        if self._offline_since is None and not self._monitoring_ok:
            self._monitoring_ok = True
            self._raise(
                Alert(
                    type=RESUMED_ALERT,
                    # The recovery is informational: the family already had the
                    # message that mattered, and a push saying "never mind" at
                    # 4am helps nobody.
                    tier=AlertTier.INFORMATIONAL,
                    message="The sensors are reporting again and monitoring has resumed.",
                    at=now,
                    detail={"sensors_readable": readable, "contacts": list(self.contacts)},
                )
            )

    def _raise_gap(self, previous: Optional[datetime], now: datetime, gap_s: float) -> None:
        """A beat arrived far too late: the hub itself was not running."""
        self._raise(
            Alert(
                type=GAP_ALERT,
                tier=AlertTier.SAFETY,
                message=(
                    "Monitoring stopped for "
                    f"{gap_s / 60:.0f} minutes and has just started again. Nothing "
                    "was being watched during that time, so we cannot tell you "
                    "what happened in it."
                ),
                at=now,
                detail={
                    "from": previous,
                    "to": now,
                    "gap_s": gap_s,
                    "expected_s": self.heartbeat_s,
                    "contacts": list(self.contacts),
                },
            )
        )

    def _publish(self, record: Mapping[str, Any]) -> None:
        """Hand the beat to the outbound queue, if there is one.

        Duck-typed onto the cloud module. If nothing is registered the beat is
        still logged locally -- but the module docstring is honest that a purely
        local heartbeat cannot catch a hub that has died, which is why this
        exists at all.
        """
        cloud = self._module_with("queue")
        if cloud is None:
            return
        try:
            cloud.queue("assurance.heartbeat", dict(record))
        except Exception:  # pragma: no cover - the queue must never break a beat
            _LOG.exception("could not queue the heartbeat")

    def _stored_beat(self) -> Optional[datetime]:
        value = self._get_config(HEARTBEAT_KEY)
        return value if isinstance(value, datetime) else None

    @property
    def monitoring_live(self) -> bool:
        """Is the module currently able to see anything at all?"""
        return self._monitoring_ok

    # ------------------------------------------------------------- activity

    def note_activity(self, room: str, at: Optional[datetime] = None) -> None:
        """Record that somebody moved. The only input the routine is built from.

        Args:
            room: where. May be empty for a site whose motion sensors are not
                mapped to rooms; the ``rising`` marker still works.
            at: when, defaulting to the injected clock.
        """
        now = at or self._now()
        self._roll_day(now)
        self._last_activity = now
        self._last_activity_room = room
        for marker in self.markers:
            if marker.name in self._today or not marker.matches(room):
                continue
            self._today[marker.name] = now
            self._record_marker(marker, now)

    def _record_marker(self, marker: Marker, at: datetime) -> None:
        """Persist one marker's time, so tomorrow's model includes today."""
        store = self._store()
        recorder = getattr(store, "record", None)
        if callable(recorder):
            try:
                recorder(MARKER_SERIES, _seconds_into_day(at), at, marker=marker.name)
            except Exception:  # pragma: no cover - defensive
                _LOG.exception("could not record marker %s", marker.name)
        self._log_event("assurance.marker", at, marker=marker.name, room=self._last_activity_room)

    def _roll_day(self, now: datetime) -> None:
        """Start a new day, refitting the model from everything up to yesterday."""
        today = now.date()
        if self._day == today:
            return
        previous = self._day
        self._day = today
        self._today = {}
        if previous is not None:
            self._log_event("assurance.day", now, previous=previous.isoformat())
        self.refit(now)

    # -------------------------------------------------------------- learning

    def refit(self, now: Optional[datetime] = None) -> Dict[str, Routine]:
        """Re-learn every marker from the store. Returns what is known.

        A marker absent from the result is a marker this module will not alert
        on, at all, until it has been watched for :attr:`min_days` days.
        """
        if self.agent is None:
            return {}
        now = now or self._now()
        store = self._store()
        reader = getattr(store, "series", None)
        if not callable(reader):
            return dict(self._routines)
        since = now - timedelta(days=self.learn_days)
        routines: Dict[str, Routine] = {}
        for marker in self.markers:
            try:
                points = reader(MARKER_SERIES, since, now, marker=marker.name)
            except Exception:  # pragma: no cover - defensive
                _LOG.exception("could not read history for %s", marker.name)
                continue
            samples = [(at.date(), float(value)) for at, value in points]
            routine = Routine.fit(marker.name, samples)
            if routine is not None and routine.days >= self.min_days:
                routines[marker.name] = routine
        self._routines = routines
        return dict(routines)

    def routine(self, marker: str) -> Optional[Routine]:
        """The learned routine for one marker, or ``None`` if it is not learned."""
        return self._routines.get(marker)

    def routines(self) -> Dict[str, Routine]:
        return dict(self._routines)

    # ---------------------------------------------------------------- checks

    def _check_markers(self, now: datetime) -> None:
        """Has something that normally happens by now not happened?"""
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        for marker in self.markers:
            if marker.name in self._today:
                continue
            routine = self._routines.get(marker.name)
            if routine is None:
                # Not learned. Nothing is claimed about a household this module
                # has not watched for long enough, and nothing is alerted.
                continue
            deadline = routine.deadline(
                day_start,
                k=self.tolerance_k,
                floor=self.min_tolerance_s,
                ceiling=self.max_tolerance_s,
            )
            if now < deadline:
                continue
            if not self._first_raise(marker.name):
                continue
            usual = routine.usual(day_start)
            late_min = (now - usual).total_seconds() / 60.0
            self._raise(
                Alert(
                    type=ROUTINE_ALERT,
                    tier=AlertTier.SAFETY,
                    message=(
                        f"{marker.title().capitalize()} has not happened today. Over the "
                        f"last {routine.days} days it has usually been by "
                        f"{usual:%H:%M}, and it is now {now:%H:%M} -- about "
                        f"{late_min:.0f} minutes late. It may be nothing, but it is "
                        "worth a telephone call."
                    ),
                    at=now,
                    detail={
                        "marker": marker.name,
                        "rooms": list(marker.rooms),
                        "usual_at": usual,
                        "deadline": deadline,
                        "late_s": (now - usual).total_seconds(),
                        "days_learned": routine.days,
                        "contacts": list(self.contacts),
                    },
                )
            )
            self._record(
                self.journal,
                {"kind": "routine_break", "marker": marker.name, "at": now},
            )

    def _check_quiet(self, now: datetime) -> None:
        """Has the house been silent for too long, during their waking hours?

        Only during waking hours, and only once the waking hours are known. A
        person asleep is silent for eight hours by definition, and a check that
        did not know that would ring every night at 3am -- after which it would
        be switched off, and the morning it mattered nobody would be listening.
        """
        rising = self._routines.get(RISING)
        if rising is None or self._last_activity is None:
            return
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        awake_from = rising.usual(day_start)
        awake_until = awake_from + timedelta(seconds=self.active_hours_s)
        if not awake_from <= now <= awake_until:
            return
        quiet_for = (now - self._last_activity).total_seconds()
        if quiet_for < self.quiet_max_s:
            return
        if not self._first_raise(QUIET):
            return
        self._raise(
            Alert(
                type=QUIET_ALERT,
                tier=AlertTier.SAFETY,
                message=(
                    f"Nothing has moved in the house for {quiet_for / 3600:.1f} hours, "
                    f"during the part of the day when there usually is movement. The "
                    f"last was in the {self._last_activity_room or 'house'} at "
                    f"{self._last_activity:%H:%M}. The sensors are working -- this is "
                    "not a fault -- so somebody should telephone."
                ),
                at=now,
                detail={
                    "quiet_s": quiet_for,
                    "since": self._last_activity,
                    "room": self._last_activity_room,
                    "contacts": list(self.contacts),
                },
            )
        )

    def _first_raise(self, marker: str) -> bool:
        """One alert per marker per day. Returns whether this one is the first.

        A family who has been told the kitchen was not used at 09:30 does not
        need telling again at 09:35. Repetition is how an alert becomes noise,
        and this module cannot afford for its alerts to become noise.
        """
        key = (self._day, marker)
        if key in self._raised:
            return False
        self._raised.add(key)
        return True

    def acknowledge(self, marker: str = "") -> None:
        """The family has looked. Clear the day's latch so it can alert again.

        Without an argument it clears every latch, which is what "we have spoken
        to them, carry on watching" means.
        """
        if not marker:
            self._raised = {key for key in self._raised if key[0] != self._day}
            return
        self._raised.discard((self._day, marker))

    # ------------------------------------------------------------ read model

    @property
    def rooms(self) -> Tuple[str, ...]:
        """The rooms watched, from config or from the occupancy module."""
        if self._rooms:
            return self._rooms
        occupancy = self._module_with("room_state")
        return tuple(getattr(occupancy, "rooms", ()) or ())

    @property
    def last_activity(self) -> Optional[datetime]:
        return self._last_activity

    @property
    def last_beat(self) -> Optional[datetime]:
        return self._last_beat

    def today(self) -> Dict[str, datetime]:
        """What has happened so far today, by marker."""
        return dict(self._today)

    def snapshot(self) -> Dict[str, Any]:
        """Everything the app or the support line wants about the promise."""
        readable, watched = (
            self.sensors_readable() if self.agent is not None else (0, 0)
        )
        return {
            "monitoring_live": self._monitoring_ok,
            "last_beat": self._last_beat,
            "sensors_readable": readable,
            "sensors_watched": watched,
            "last_activity": self._last_activity,
            "last_activity_room": self._last_activity_room,
            "today": {name: at for name, at in self._today.items()},
            "routines": {
                name: routine.as_dict() for name, routine in self._routines.items()
            },
            "unlearned": [
                marker.name
                for marker in self.markers
                if marker.name not in self._routines
            ],
            "contacts": list(self.contacts),
        }

    # --------------------------------------------------------------- plumbing

    def _room_of(self, key: str) -> str:
        """Guess a room from an entity key, for a site with raw motion sensors."""
        device = key.partition(".")[0]
        for room in self.rooms:
            if device.endswith(room):
                return room
        return ""

    def _module_with(self, capability: str) -> Any:
        modules = getattr(self.agent, "modules", None) or {}
        for module in modules.values():
            if module is self:
                continue
            if callable(getattr(module, capability, None)):
                return module
        return None

    def _raise(self, alert: Alert) -> Optional[Dict[str, Any]]:
        if self.agent is None:
            return None
        return self.agent.raise_alert(alert)

    def _store(self) -> Any:
        return getattr(self.agent, "store", None)

    def _get_config(self, key: str, default: Any = None) -> Any:
        store = self._store()
        getter = getattr(store, "get_config", None)
        if not callable(getter):
            return default
        try:
            return getter(key, default)
        except Exception:  # pragma: no cover - defensive
            return default

    def _put_config(self, key: str, value: Any) -> None:
        store = self._store()
        setter = getattr(store, "put_config", None)
        if callable(setter):
            try:
                setter(key, value)
            except Exception:  # pragma: no cover - defensive
                _LOG.exception("could not persist %s", key)

    def _log_event(self, kind: str, at: datetime, **fields: Any) -> None:
        store = self._store()
        logger = getattr(store, "log_event", None)
        if callable(logger):
            try:
                logger(kind, at, **fields)
            except Exception:  # pragma: no cover - defensive
                _LOG.exception("could not log %s", kind)

    def _record(self, log: List[Any], item: Any) -> None:
        log.append(item)
        if len(log) > self._log_limit:
            del log[: len(log) - self._log_limit]

    def _now(self) -> datetime:
        return self.agent.clock.now

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<AssuranceModule live={self._monitoring_ok} "
            f"routines={sorted(self._routines)} last_beat={self._last_beat}>"
        )


# ----------------------------------------------------------------- helpers


def _with_rising(markers: Iterable[Marker]) -> Tuple[Marker, ...]:
    """Guarantee the ``rising`` marker exists, whatever the site configured.

    "They got up" is the one event every household has, and it is the marker the
    quiet-stretch check derives the waking hours from. A site that forgot it
    would silently lose both.
    """
    out = list(markers)
    if any(marker.name == RISING for marker in out):
        return tuple(out)
    return (Marker(name=RISING, description="the first movement of the day"),) + tuple(out)
