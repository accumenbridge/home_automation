"""Guardian: what the house does for itself while nobody is in it.

WHAT THIS MODULE IS FOR
-----------------------
A locked-up Kerala house does not sit still. It grows mould, its pump seizes,
its toilet traps dry out and start passing sewer gas, and if a hose fails in
the utility room the water runs for three weeks. None of that is a security
problem and none of it is visible to anybody, which is exactly why it is worth
a product: the owner is four thousand kilometres away and the first they hear
of it is the smell when they open the door.

So Guardian is a set of duties, not a mode:

============================  ===============================================
Duty                          Why it exists
============================  ===============================================
Humidity dry cycles           ``vacant_house_humidity_spike`` proves a shut
                              house crosses 75 % RH before lunchtime on the
                              first day of the monsoon and never comes back
                              down. 75 % is roughly where timber and plaster
                              hold enough moisture for common indoor moulds to
                              germinate. This is the response to that.
Weekly pump exercise          A submersible left standing for a month can seize
                              on its own bearing. Thirty seconds a week keeps
                              it free -- and, more valuably, *finds out* that it
                              has stopped while somebody can still be sent.
Monthly toilet flush          A trap that dries out is an open pipe to the
                              sewer. A solenoid pulse refills it.
Leak sensors + main shutoff   The only duty here that is about minutes rather
                              than weeks. It runs in every mode, including a
                              house full of people.
Occupancy simulation          Replays the household's **own** historical
                              pattern. See below -- this is the interesting one.
NFC caretaker log             Who came, when, and for how long, corroborated by
                              a sensor that has never heard of NFC.
Inverter battery health       A flat battery during a KSEB cut means a dead
                              fridge nobody will open for a fortnight.
Monthly condition record      The thing the owner actually reads.
============================  ===============================================

WHY OCCUPANCY SIMULATION IS NOT A TIMER
---------------------------------------
The mechanical timer sold for this job in every hardware shop switches a lamp
at 19:00 and off at 22:00, to the second, every night including Sunday. That
does not say "somebody is home". It says "nobody is home and they bought a
timer", and it says it more clearly than a dark window does, because a dark
window is ambiguous and a metronome is not. Anybody watching a house for three
evenings can read it, and the people who watch houses for three evenings are
precisely the people the feature exists to deceive.

So Guardian replays the household's own history. While the family is living
there, :meth:`GuardianModule.tick` samples each simulated channel and records a
0/1 into the store; the store's hourly rollup turns that into "the fraction of
this hour that this light was on", per weekday, over the trailing four weeks.
When the house goes vacant the replay draws each hour from that learned
probability with a seeded RNG and jitters the switching instants by up to ten
minutes either way, so the lamp comes on at 19:04 on Tuesday and 18:57 on
Wednesday and not at all on the Thursday the family is always out. The result
is indistinguishable from the household because it *is* the household.

Two consequences are deliberate:

* **A channel with too little history is not simulated at all.** Inventing a
  pattern would produce exactly the metronome this exists to avoid, and a dark
  house is a better lie than an obviously mechanical one. Silence beats a wrong
  number here too.
* **The replay never learns from itself.** Samples are only recorded while the
  house is genuinely occupied. A pattern fed by its own output converges on
  whatever it did first, which after a fortnight is a timer again.

WHAT GUARDIAN REFUSES TO SWITCH
-------------------------------
Sockets and the pooja lamp, enforced against
:data:`~veyviz_agent.rules.NEVER_AUTOMATED` rather than restated here. A socket
can have an immersion rod in it and a shrine going dark is a different kind of
harm -- and "the house looked lived in" is a much weaker reason to switch
something than "the customer asked for it", so if the rule engine will not
automate a channel then Guardian certainly may not fake occupancy with it.

TIME, AND THE ABSENCE OF A NETWORK
----------------------------------
Every instant comes from ``agent.clock``. A weekly pump exercise and a monthly
flush that read wall time could not be tested at all, and their whole value is
that they still happen in week eleven.

Nothing here makes a network call, on any path. The caretaker photo is a
*reference* handed to the cloud module's queue; Guardian never fetches or posts
anything, and ``test_guardian_makes_no_network_call`` inspects the imports to
prove it.
"""

from __future__ import annotations

import logging
import math
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta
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

from veyviz_agent.climate import ACCommand
from veyviz_agent.rules import LoadBinding, LoadKind, NEVER_AUTOMATED, load_bindings
from veyviz_agent.types import Alert, AlertTier, Confidence, HouseMode, Reading

_LOG = logging.getLogger("veyviz.guardian")

__all__ = [
    # errors
    "GuardianConfigurationError",
    # thresholds
    "DRY_START_RH",
    "DRY_STOP_RH",
    "DRY_MAX_RUNTIME_S",
    "DRY_MIN_GAP_S",
    "DRY_MIN_DROP_RH",
    "PUMP_EXERCISE_EVERY_S",
    "PUMP_EXERCISE_S",
    "PUMP_VERIFY_S",
    "FLUSH_EVERY_S",
    "FLUSH_S",
    "RECORD_EVERY_S",
    "DEFAULT_TICK_S",
    "SLOT_S",
    "PATTERN_WINDOW_DAYS",
    "PATTERN_MIN_DAYS",
    "PATTERN_JITTER_S",
    "VISIT_MAX_S",
    "BATTERY_FLOOR",
    # alert types
    "LEAK_ALERT",
    "PUMP_ALERT",
    "DAMP_ALERT",
    "VISIT_ALERT",
    "BATTERY_ALERT",
    "RECORD_ALERT",
    # series and event names
    "OCCUPANCY_SERIES",
    "HUMIDITY_SERIES",
    "BATTERY_SERIES",
    # vocabulary
    "DryZone",
    "LeakSensor",
    "SimulatedChannel",
    "DryCycle",
    "Visit",
    "OccupancyPattern",
    "GuardianModule",
]


# ------------------------------------------------------------------ constants

#: Relative humidity at which a dry cycle starts. Not a comfort number: it is
#: roughly the equilibrium moisture content at which common indoor moulds
#: germinate on timber and plaster, which is why it is the same 75 % the Phase 1
#: scenario measures a shut house crossing on its own.
DRY_START_RH = 75.0

#: Where a cycle stops. Well below the start, because an AC that switched off at
#: 74.9 % would restart within the hour for the whole monsoon -- and a
#: compressor short-cycling unattended for three weeks is its own failure.
DRY_STOP_RH = 65.0

#: One hour. Long enough for a bedroom split to pull several points of RH out of
#: the air, short enough that a unit which is not responding has not run all day
#: on a house nobody is in.
DRY_MAX_RUNTIME_S = 3600.0

#: Six hours between cycles on one room. The air re-wets by infiltration over
#: hours, not minutes, so anything shorter is spending the customer's money to
#: chase a number rather than to protect their wardrobe.
DRY_MIN_GAP_S = 6 * 3600.0

#: How much RH a full-length cycle must remove before Guardian believes the AC
#: is actually dehumidifying. Below this, three times running, the promise is
#: not being kept and somebody is told.
DRY_MIN_DROP_RH = 1.5

#: Consecutive ineffective cycles before the customer hears about it.
DRY_MAX_INEFFECTIVE = 3

#: Weekly. A submersible that has stood for a month can seize on its bearing.
PUMP_EXERCISE_EVERY_S = 7 * 86400.0

#: Thirty seconds: long enough to break stiction and move water, short enough
#: that it cannot fill a tank nobody is drawing from.
PUMP_EXERCISE_S = 30.0

#: How long after the command the aux contact is read. The contactor closes in
#: well under a second; eight seconds is generous and still inside the run.
PUMP_VERIFY_S = 8.0

#: Monthly toilet flush, against a trap drying out into a sewer-gas path.
FLUSH_EVERY_S = 30 * 86400.0

#: Solenoid pulse length. A cistern valve needs a few seconds to refill a trap.
FLUSH_S = 15.0

#: Monthly condition record.
RECORD_EVERY_S = 30 * 86400.0

#: Five minutes. Everything urgent (a leak, a humidity crossing) arrives as a
#: state push and is handled the moment it lands; this tick exists to sample
#: slow things and to notice a duty that came due while the hub was busy.
DEFAULT_TICK_S = 300.0

#: The occupancy pattern's resolution. An hour is the unit a person would use to
#: describe their own evening, and it is the unit the store's rollup already
#: keeps for two years, so a four-week pattern costs no extra storage at all.
SLOT_S = 3600.0

#: How much history the pattern is drawn from.
PATTERN_WINDOW_DAYS = 28.0

#: Distinct days a (channel, weekday, hour) slot needs before it is believed.
#: Four weeks of history gives four samples per weekday slot; three of them
#: agreeing is a pattern, one is an evening.
PATTERN_MIN_DAYS = 3

#: Up to ten minutes either side of the hour. This is the difference between a
#: replay and a timer, and it is the whole point.
PATTERN_JITTER_S = 600.0

#: How far ahead the replay is planned and scheduled.
PLAN_HORIZON_S = 86400.0

#: A caretaker visit that never closed. Twelve hours after the tap in, the visit
#: is closed as unterminated rather than left open forever -- a fob tapped once
#: is a fact, and an open-ended visit record is not.
VISIT_MAX_S = 12 * 3600.0

#: Battery state of charge below which an unoccupied house is worth a word.
#: A fridge that stops in a locked house is a fortnight of spoiled food.
BATTERY_FLOOR = 0.25

#: Alert types. Fixed here so the app and the scenario runner cannot drift.
LEAK_ALERT = "water_leak"
PUMP_ALERT = "pump_did_not_start"
DAMP_ALERT = "damp_house"
VISIT_ALERT = "unconfirmed_visit"
BATTERY_ALERT = "inverter_battery_low"
RECORD_ALERT = "condition_record"

#: Series names written to the store.
OCCUPANCY_SERIES = "guardian.occupancy"
HUMIDITY_SERIES = "guardian.humidity"
BATTERY_SERIES = "guardian.battery"

#: Bounded logs -- a hub that runs for a year must not accumulate the SD card.
DEFAULT_LOG_LIMIT = 500

_TRUE_WORDS = frozenset({"on", "true", "yes", "1", "open", "wet", "detected"})

#: Mirrors ``rules._RELAY_RE``. Restated rather than imported because it is a
#: naming convention of the switch firmware, not a rule-engine internal, and
#: Guardian consults the same ``hold<n>`` channels for the same reason.
_RELAY_SUFFIX = "relay"


class GuardianConfigurationError(ValueError):
    """A Guardian duty that cannot be commissioned as described.

    Raised while the configuration is read, which is load time. A dry zone
    pointed at a unit that does not exist, or an occupancy simulation aimed at a
    socket, must fail where somebody is looking rather than three weeks into a
    holiday.
    """


# -------------------------------------------------------------- state reading


def _truthy(value: Any) -> bool:
    """Read a binary entity without inventing an answer for an unknown one.

    ``UNAVAILABLE`` from the device API is neither a bool nor a number and lands
    on the final ``False``: a leak sensor that is not reporting is not reporting
    a leak. Duck-typed rather than imported, because the hub must not import the
    simulator and the same idea arrives from real firmware as a NaN with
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


def _number(value: Any) -> Optional[float]:
    """A numeric reading, or ``None`` when the device has nothing to say.

    Never performs arithmetic before deciding: the API's ``UNAVAILABLE``
    sentinel raises on comparison precisely so a caller that averages it into a
    total gets an exception rather than a wrong number.
    """
    if value is None or isinstance(value, (bool, str)):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return None if math.isnan(number) or math.isinf(number) else number
    return None


def _is_unknown(value: Any) -> bool:
    """Is this reading *absent*, as opposed to false?

    The distinction decides whether a manual hold blocks. ``UNAVAILABLE`` is a
    sentinel object rather than a value -- comparing it raises, deliberately --
    so it lands on the final ``True`` here alongside ``None`` and NaN, and a
    hold the hub cannot currently read is treated as a hold rather than as
    permission.
    """
    if value is None:
        return True
    if isinstance(value, (bool, str)):
        return False
    if isinstance(value, (int, float)):
        return math.isnan(float(value))
    return True


def _text(value: Any) -> str:
    """A text-sensor reading, or the empty string for anything unreadable."""
    if isinstance(value, str):
        return value.strip()
    return ""


# ------------------------------------------------------------------ vocabulary


@dataclass(frozen=True)
class DryZone:
    """One room whose air Guardian will dry, and how it reaches it.

    Args:
        room: the room.
        humidity_entity: ``device.object_id`` of its RH sensor. Without one
            there is nothing to react to and the zone is refused.
        unit: the AC unit name, as the climate module knows it. Dry cycles go
            through that module so they are verified against circuit power like
            every other AC command -- infrared is one-way, and a dry cycle
            nobody checked is a dry cycle that may never have started.
        start_rh: RH at or above which a cycle begins.
        stop_rh: RH at or below which it ends early.
        max_runtime_s: hard stop, whatever the sensor says.
        min_gap_s: minimum time between the end of one cycle and the start of
            the next on this room.
        setpoint_c: the setpoint sent with the dry command. Every AC frame
            carries every field, so one has to be stated.
        fan: fan speed sent with it.
    """

    room: str
    humidity_entity: str
    unit: str
    start_rh: float = DRY_START_RH
    stop_rh: float = DRY_STOP_RH
    max_runtime_s: float = DRY_MAX_RUNTIME_S
    min_gap_s: float = DRY_MIN_GAP_S
    setpoint_c: float = 24.0
    fan: str = "auto"

    def __post_init__(self) -> None:
        if not self.room:
            raise GuardianConfigurationError("a dry zone must name its room")
        if not self.humidity_entity:
            raise GuardianConfigurationError(
                f"dry zone {self.room!r}: no humidity_entity. The hub only knows "
                "what arrives over the device API, so a zone with no sensor is a "
                "zone whose air nobody is measuring."
            )
        if not self.unit:
            raise GuardianConfigurationError(
                f"dry zone {self.room!r}: no AC unit to run a dry cycle on"
            )
        if self.stop_rh >= self.start_rh:
            raise GuardianConfigurationError(
                f"dry zone {self.room!r}: stop_rh ({self.stop_rh}) must be below "
                f"start_rh ({self.start_rh}), or every cycle re-triggers itself"
            )
        if self.max_runtime_s <= 0.0:
            raise GuardianConfigurationError(
                f"dry zone {self.room!r}: max_runtime_s must be positive -- an "
                "unbounded dry cycle on an empty house has no way to stop"
            )

    @classmethod
    def from_mapping(cls, room: str, spec: Mapping[str, Any]) -> "DryZone":
        data = dict(spec or {})
        known = set(cls.__dataclass_fields__) - {"room"}
        unknown = sorted(set(data) - known)
        if unknown:
            raise GuardianConfigurationError(
                f"dry zone {room!r}: unknown setting(s) {unknown}; known settings "
                f"are {sorted(known)}"
            )
        return cls(room=str(room), **data)


@dataclass(frozen=True)
class LeakSensor:
    """One water-leak detector.

    Args:
        name: what the customer calls it -- ``under_sink``, ``utility_floor``.
        entity: its binary sensor.
        room: where it is, for the alert.
    """

    name: str
    entity: str
    room: Optional[str] = None

    def __post_init__(self) -> None:
        if not self.entity:
            raise GuardianConfigurationError(
                f"leak sensor {self.name!r}: no entity to read"
            )


@dataclass(frozen=True)
class SimulatedChannel:
    """One load the occupancy replay is allowed to switch.

    Args:
        target: the relay entity, e.g. ``sw_living.relay1``.
        room: the room, for the log.
        kind: what is actually wired to it, from the install survey. Checked
            against :data:`~veyviz_agent.rules.NEVER_AUTOMATED`, so the refusal
            has one definition shared with the rule engine.
        hold_entity: the ``hold<n>`` channel guarding it. ``None`` derives it
            from the target.
    """

    target: str
    room: str = ""
    kind: LoadKind = LoadKind.LIGHT
    hold_entity: Optional[str] = None

    def __post_init__(self) -> None:
        if not self.target:
            raise GuardianConfigurationError("a simulated channel needs a target")
        if self.kind in NEVER_AUTOMATED:
            raise GuardianConfigurationError(
                f"{self.target} is a {self.kind.value} and may not be automated, "
                "so it certainly may not be switched to make an empty house look "
                "occupied. A socket can have an immersion rod in it; a shrine "
                "going dark is a different kind of harm. Simulate occupancy with "
                "a light."
            )

    @classmethod
    def from_binding(cls, binding: LoadBinding) -> "SimulatedChannel":
        """Build from the site's own load table, kind and all."""
        return cls(
            target=binding.target,
            room=binding.room,
            kind=binding.kind,
            hold_entity=binding.hold_entity,
        )


@dataclass
class DryCycle:
    """One dehumidification run, and everything known about it."""

    room: str
    unit: str
    started_at: datetime
    start_rh: float
    handle: Any = None
    ended_at: Optional[datetime] = None
    end_rh: Optional[float] = None
    why: str = ""

    @property
    def running(self) -> bool:
        return self.ended_at is None

    def duration_s(self, now: Optional[datetime] = None) -> float:
        end = self.ended_at or now
        if end is None:
            return 0.0
        return max(0.0, (end - self.started_at).total_seconds())

    @property
    def drop_rh(self) -> Optional[float]:
        """How much RH the cycle removed, or ``None`` if it cannot be known."""
        if self.end_rh is None:
            return None
        return self.start_rh - self.end_rh

    def as_dict(self) -> Dict[str, Any]:
        return {
            "room": self.room,
            "unit": self.unit,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "start_rh": self.start_rh,
            "end_rh": self.end_rh,
            "duration_s": self.duration_s(),
            "why": self.why,
        }


@dataclass
class Visit:
    """One caretaker visit, bracketed by two taps of the same fob.

    ``bodies_seen`` is the corroboration and it is kept separate from the taps
    on purpose. A tap says who; a presence node says that there is a who at all.
    Where they agree the owner gets a fact; where they disagree -- a tap and
    nobody in the house -- the disagreement is itself the interesting event, and
    the only way to have it is to record both signals rather than collapsing
    them into one "somebody was here" flag.
    """

    who: str
    started_at: datetime
    ended_at: Optional[datetime] = None
    bodies_seen: int = 0
    photos: List[str] = field(default_factory=list)
    closed_by: str = ""

    @property
    def open(self) -> bool:
        return self.ended_at is None

    @property
    def duration_s(self) -> Optional[float]:
        if self.ended_at is None:
            return None
        return max(0.0, (self.ended_at - self.started_at).total_seconds())

    @property
    def corroborated(self) -> bool:
        """Did a sensor that has never heard of NFC agree somebody was here?"""
        return self.bodies_seen > 0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "who": self.who,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_s": self.duration_s,
            "bodies_seen": self.bodies_seen,
            "corroborated": self.corroborated,
            "photos": list(self.photos),
            "closed_by": self.closed_by,
        }


# ------------------------------------------------------------------- pattern


class OccupancyPattern:
    """The household's own switching history, and a replay drawn from it.

    Learned from :data:`OCCUPANCY_SERIES` in the store, which
    :meth:`GuardianModule.tick` fills with a 0/1 per channel while the family is
    actually living in the house. The store's hourly rollup turns those samples
    into "the fraction of this hour that this channel was on", which is exactly
    the probability the replay wants -- so four weeks of pattern costs no
    storage beyond the retention the store already keeps.

    Args:
        window_days: how far back to look.
        min_days: distinct days a slot needs before it is believed at all.
        jitter_s: how far the replay may move a switching instant. Zero would
            reproduce the metronome this class exists to avoid.
        slot_s: pattern resolution. One hour, matching the store's rollup.
        seed: mixed into every draw so a site's replay is reproducible for
            support without being identical to the house next door.
    """

    def __init__(
        self,
        *,
        window_days: float = PATTERN_WINDOW_DAYS,
        min_days: int = PATTERN_MIN_DAYS,
        jitter_s: float = PATTERN_JITTER_S,
        slot_s: float = SLOT_S,
        seed: str = "veyviz",
    ) -> None:
        self.window_days = float(window_days)
        self.min_days = int(min_days)
        self.jitter_s = float(jitter_s)
        self.slot_s = float(slot_s)
        self.seed = str(seed)
        #: ``channel -> (weekday, hour) -> (probability, days_of_evidence)``
        self._slots: Dict[str, Dict[Tuple[int, int], Tuple[float, int]]] = {}

    # ------------------------------------------------------------- learning

    def learn(self, store: Any, channel: str, now: datetime) -> int:
        """Refit one channel from the store. Returns the number of slots known.

        Args:
            store: the hub's :class:`~veyviz_agent.store.Store`.
            channel: the relay entity the samples were tagged with.
            now: current time, from the injected clock.
        """
        reader = getattr(store, "hourly", None)
        if not callable(reader):
            return 0
        since = now - timedelta(days=self.window_days)
        try:
            buckets = reader(OCCUPANCY_SERIES, since, now, channel=channel)
        except Exception:  # pragma: no cover - a store fault must not stop duties
            _LOG.exception("could not read the occupancy pattern for %s", channel)
            return 0

        totals: Dict[Tuple[int, int], List[float]] = {}
        days: Dict[Tuple[int, int], set] = {}
        for bucket in buckets:
            at = bucket.get("at")
            count = int(bucket.get("count", 0) or 0)
            if not isinstance(at, datetime) or count <= 0:
                continue
            key = (at.weekday(), at.hour)
            totals.setdefault(key, []).append(float(bucket["sum"]) / count)
            days.setdefault(key, set()).add(at.date())

        slots: Dict[Tuple[int, int], Tuple[float, int]] = {}
        for key, means in totals.items():
            evidence = len(days[key])
            if evidence < self.min_days:
                # Not enough evenings to be a pattern. Left out entirely rather
                # than kept with a low weight: a slot the replay is unsure about
                # is a slot it must leave dark.
                continue
            slots[key] = (sum(means) / len(means), evidence)
        self._slots[channel] = slots
        return len(slots)

    def probability(self, channel: str, at: datetime) -> Optional[float]:
        """How often this channel was on in this weekday-hour, or ``None``.

        ``None`` means "no usable history", which the replay treats as "leave it
        alone" -- never as zero and never as a guess.
        """
        slot = self._slots.get(channel, {}).get((at.weekday(), at.hour))
        return None if slot is None else slot[0]

    def evidence(self, channel: str, at: datetime) -> int:
        """Distinct days behind this slot. Zero where there is no history."""
        slot = self._slots.get(channel, {}).get((at.weekday(), at.hour))
        return 0 if slot is None else slot[1]

    def known_slots(self, channel: str) -> int:
        return len(self._slots.get(channel, {}))

    # -------------------------------------------------------------- replay

    def plan(
        self, channel: str, start: datetime, end: datetime
    ) -> List[Tuple[datetime, datetime]]:
        """Intervals this channel should be on for, between ``start`` and ``end``.

        Each hour is drawn independently from its learned probability, adjacent
        hours are merged so an evening reads as one stretch rather than three,
        and every boundary is jittered. The RNG is seeded from the site, the
        channel and the date, so the plan is reproducible on a support call and
        different on the next street.
        """
        intervals: List[Tuple[datetime, datetime]] = []
        slot = timedelta(seconds=self.slot_s)
        cursor = start.replace(minute=0, second=0, microsecond=0)
        while cursor < end:
            probability = self.probability(channel, cursor)
            if probability is not None and probability > 0.0:
                rng = self._rng(channel, cursor)
                if rng.random() < probability:
                    opens = cursor + timedelta(
                        seconds=rng.uniform(-self.jitter_s, self.jitter_s)
                    )
                    closes = cursor + slot + timedelta(
                        seconds=rng.uniform(-self.jitter_s, self.jitter_s)
                    )
                    if closes > opens:
                        intervals.append((opens, closes))
            cursor += slot
        return self._clip(self._merge(intervals), start, end)

    def _rng(self, channel: str, slot_start: datetime) -> random.Random:
        """A deterministic RNG for one (site, channel, slot).

        Seeded from a string so the draw survives a reboot: a hub that restarts
        at 20:00 must not re-draw the evening and switch the lamp a second time.
        """
        return random.Random(
            f"{self.seed}|{channel}|{slot_start.date().isoformat()}|{slot_start.hour}"
        )

    @staticmethod
    def _merge(
        intervals: Sequence[Tuple[datetime, datetime]]
    ) -> List[Tuple[datetime, datetime]]:
        merged: List[Tuple[datetime, datetime]] = []
        for opens, closes in sorted(intervals):
            if merged and opens <= merged[-1][1]:
                previous_open, previous_close = merged[-1]
                merged[-1] = (previous_open, max(previous_close, closes))
            else:
                merged.append((opens, closes))
        return merged

    @staticmethod
    def _clip(
        intervals: Sequence[Tuple[datetime, datetime]], start: datetime, end: datetime
    ) -> List[Tuple[datetime, datetime]]:
        out: List[Tuple[datetime, datetime]] = []
        for opens, closes in intervals:
            opens = max(opens, start)
            closes = min(closes, end)
            if closes > opens:
                out.append((opens, closes))
        return out

    def as_dict(self, channel: str) -> Dict[str, Any]:
        """The learned pattern, for the app's "what will it do" screen."""
        return {
            f"{weekday}:{hour:02d}": {"p": round(p, 3), "days": days}
            for (weekday, hour), (p, days) in sorted(
                self._slots.get(channel, {}).items()
            )
        }


# --------------------------------------------------------------- config keys

_CONFIG_KEYS = frozenset(
    {
        "dry_zones",
        "leaks",
        "simulate",
        "main_valve_entity",
        "valve_open_state",
        "pump_entity",
        "pump_running_entity",
        "pump_lockout_entity",
        "tank_full_entity",
        "flush_entities",
        "tag_entity",
        "tag_count_entity",
        "vacant_modes",
        "initial_mode",
        "tick_s",
        "pump_exercise_every_s",
        "pump_exercise_s",
        "pump_verify_s",
        "flush_every_s",
        "flush_s",
        "record_every_s",
        "plan_horizon_s",
        "battery_floor",
        "pattern_window_days",
        "pattern_min_days",
        "pattern_jitter_s",
    }
)


# --------------------------------------------------------------------- module


class GuardianModule:
    """The vacant-house duties, as an agent module.

    Registered like any other::

        agent.register("guardian", GuardianModule.from_config(config))

    It finds the house mode, the occupancy count and the AC controller by duck
    typing, so it can be tested with any of them absent and none of them import
    it.

    Args:
        dry_zones: rooms whose humidity is watched.
        leak_sensors: water detectors. These are live in **every** mode.
        simulated: channels the occupancy replay may switch.
        main_valve_entity: the motorised main shutoff.
        valve_open_state: what ``state`` means "open" on that valve. Stated
            rather than assumed, because a normally-closed actuator wired the
            other way would otherwise open the main on a leak.
        pump_entity / pump_running_entity / pump_lockout_entity /
            tank_full_entity: the utility node's pump and its evidence.
        flush_entities: solenoids pulsed monthly against sewer-gas ingress.
        tag_entity: the gate node's ``last_tag`` text sensor, which says *who*.
        tag_count_entity: the gate node's ``tag_reads_today`` counter, which
            says *when*. Fitted, it is the tap signal, because a text sensor
            only publishes on change and the same fob tapped twice publishes
            once. Without it, only a change of UID can be seen as a tap.
        vacant_modes: the house modes in which the vacant duties run. Leak
            response ignores this entirely.
        initial_mode: what Guardian believes before a house-state module speaks.
        tick_s: slow sampling period.
        pattern: an :class:`OccupancyPattern`, for tests and for a site that
            wants a different window.
        site_seed: mixed into the replay's RNG.
    """

    #: Injected by ``agent.register``.
    agent: Any = None

    def __init__(
        self,
        *,
        dry_zones: Iterable[DryZone] = (),
        leak_sensors: Iterable[LeakSensor] = (),
        simulated: Iterable[SimulatedChannel] = (),
        main_valve_entity: Optional[str] = None,
        valve_open_state: bool = True,
        pump_entity: Optional[str] = None,
        pump_running_entity: Optional[str] = None,
        pump_lockout_entity: Optional[str] = None,
        tank_full_entity: Optional[str] = None,
        flush_entities: Iterable[str] = (),
        tag_entity: Optional[str] = None,
        tag_count_entity: Optional[str] = None,
        vacant_modes: Iterable[Any] = (HouseMode.VACANT,),
        initial_mode: Any = HouseMode.HOME_AWAKE,
        tick_s: float = DEFAULT_TICK_S,
        pump_exercise_every_s: float = PUMP_EXERCISE_EVERY_S,
        pump_exercise_s: float = PUMP_EXERCISE_S,
        pump_verify_s: float = PUMP_VERIFY_S,
        flush_every_s: float = FLUSH_EVERY_S,
        flush_s: float = FLUSH_S,
        record_every_s: float = RECORD_EVERY_S,
        plan_horizon_s: float = PLAN_HORIZON_S,
        battery_floor: float = BATTERY_FLOOR,
        pattern: Optional[OccupancyPattern] = None,
        site_seed: str = "veyviz",
        log_limit: int = DEFAULT_LOG_LIMIT,
    ) -> None:
        self.dry_zones: Dict[str, DryZone] = {}
        for zone in dry_zones:
            if zone.room in self.dry_zones:
                raise GuardianConfigurationError(
                    f"room {zone.room!r} already has a dry zone"
                )
            self.dry_zones[zone.room] = zone
        self.leak_sensors: Tuple[LeakSensor, ...] = tuple(leak_sensors)
        self.simulated: Tuple[SimulatedChannel, ...] = tuple(simulated)
        self.main_valve_entity = main_valve_entity
        self.valve_open_state = bool(valve_open_state)
        self.pump_entity = pump_entity
        self.pump_running_entity = pump_running_entity
        self.pump_lockout_entity = pump_lockout_entity
        self.tank_full_entity = tank_full_entity
        self.flush_entities: Tuple[str, ...] = tuple(flush_entities)
        self.tag_entity = tag_entity
        self.tag_count_entity = tag_count_entity
        self.vacant_modes: Tuple[HouseMode, ...] = tuple(
            _as_mode(mode) for mode in vacant_modes
        )
        self.tick_s = float(tick_s)
        self.pump_exercise_every_s = float(pump_exercise_every_s)
        self.pump_exercise_s = float(pump_exercise_s)
        self.pump_verify_s = float(pump_verify_s)
        self.flush_every_s = float(flush_every_s)
        self.flush_s = float(flush_s)
        self.record_every_s = float(record_every_s)
        self.plan_horizon_s = float(plan_horizon_s)
        self.battery_floor = float(battery_floor)
        self.pattern = pattern or OccupancyPattern(seed=site_seed)

        if self.pump_exercise_s >= self.pump_exercise_every_s:
            raise GuardianConfigurationError(
                "pump_exercise_s must be far shorter than pump_exercise_every_s"
            )
        if self.pump_verify_s >= self.pump_exercise_s:
            raise GuardianConfigurationError(
                "pump_verify_s must fall inside the exercise run, or the aux "
                "contact is read after the contactor has already dropped out"
            )

        self._mode: HouseMode = _as_mode(initial_mode)
        self._cycles: Dict[str, DryCycle] = {}
        self._last_cycle_end: Dict[str, datetime] = {}
        self._ineffective: Dict[str, int] = {}
        self._damp_alerted: Dict[str, bool] = {}
        self._leak_state: Dict[str, bool] = {}
        #: Latched. A leak sensor drying out does not mean the pipe was mended.
        self._main_shut: bool = False
        self._leaks: List[Dict[str, Any]] = []
        self._visits: List[Visit] = []
        self._open_visit: Optional[Visit] = None
        self._last_tag: str = ""
        #: The reader's counter as the hub last saw it. Primed at :meth:`start`
        #: from whatever the node is already publishing, so a hub that restarts
        #: next to a counter reading forty does not read it as forty taps.
        self._tag_reads: float = 0.0
        self._battery_alerted: bool = False

        self._sim_on: Dict[str, bool] = {}
        self._sim_handles: List[Any] = []
        self._plan: Dict[str, List[Tuple[datetime, datetime]]] = {}
        self._plan_handle: Any = None

        self._tick_handle: Any = None
        self._duty_handles: Dict[str, Any] = {}
        self._pump_handles: List[Any] = []
        self._flush_handles: List[Any] = []
        self._running = False
        self._log_limit = int(log_limit)
        #: Everything Guardian did, for the app and the support line.
        self.journal: List[Dict[str, Any]] = []

    # --------------------------------------------------------------- assembly

    @classmethod
    def from_config(cls, config: Mapping[str, Any], **kwargs: Any) -> "GuardianModule":
        """Build from a site config.

        The shape, which is the hub's own::

            guardian:
              dry_zones:
                bed1: {humidity_entity: presence_bed1.humidity, unit: ac_bed1}
              leaks:
                under_sink: {entity: sw_living.leak1, room: kitchen}
              main_valve_entity: db.main_valve
              pump_entity: utility.pump
              pump_running_entity: utility.pump_running
              pump_lockout_entity: utility.pump_lockout
              tank_full_entity: utility.tank_full
              flush_entities: [utility.flush_valve]
              tag_entity: gate.last_tag
              tag_count_entity: gate.tag_reads_today
              simulate: [light_living, light_bed1]

        ``simulate`` names loads from the site's own ``loads:`` table, so the
        kind Guardian checks against is the kind the install survey recorded --
        not a label repeated in a second place where it could disagree.

        Raises:
            GuardianConfigurationError: on an unknown key, an unknown load, or a
                load the policy refuses to automate.
        """
        section: Mapping[str, Any] = dict(config.get("guardian") or {})
        unknown = sorted(set(section) - _CONFIG_KEYS)
        if unknown:
            raise GuardianConfigurationError(
                f"unknown guardian setting(s) {unknown}; known settings are "
                f"{sorted(_CONFIG_KEYS)}"
            )

        settings: Dict[str, Any] = {}
        settings["dry_zones"] = [
            DryZone.from_mapping(room, spec)
            for room, spec in (section.get("dry_zones") or {}).items()
        ]
        settings["leak_sensors"] = _leaks_from(section.get("leaks"))
        settings["simulated"] = _simulated_from(section.get("simulate"), config)

        for key in (
            "main_valve_entity",
            "pump_entity",
            "pump_running_entity",
            "pump_lockout_entity",
            "tank_full_entity",
            "tag_entity",
            "tag_count_entity",
            "initial_mode",
        ):
            if section.get(key) is not None:
                settings[key] = section[key]
        if section.get("valve_open_state") is not None:
            settings["valve_open_state"] = bool(section["valve_open_state"])
        if section.get("flush_entities"):
            settings["flush_entities"] = [str(e) for e in section["flush_entities"]]
        if section.get("vacant_modes"):
            settings["vacant_modes"] = list(section["vacant_modes"])
        for key in (
            "tick_s",
            "pump_exercise_every_s",
            "pump_exercise_s",
            "pump_verify_s",
            "flush_every_s",
            "flush_s",
            "record_every_s",
            "plan_horizon_s",
            "battery_floor",
        ):
            if section.get(key) is not None:
                settings[key] = float(section[key])

        pattern_kwargs: Dict[str, Any] = {}
        if section.get("pattern_window_days") is not None:
            pattern_kwargs["window_days"] = float(section["pattern_window_days"])
        if section.get("pattern_min_days") is not None:
            pattern_kwargs["min_days"] = int(section["pattern_min_days"])
        if section.get("pattern_jitter_s") is not None:
            pattern_kwargs["jitter_s"] = float(section["pattern_jitter_s"])
        if pattern_kwargs and "pattern" not in kwargs:
            pattern_kwargs.setdefault("seed", str(config.get("site", "veyviz")))
            settings["pattern"] = OccupancyPattern(**pattern_kwargs)
        elif "pattern" not in kwargs:
            settings["site_seed"] = str(config.get("site", "veyviz"))

        settings.update(kwargs)
        return cls(**settings)

    # -------------------------------------------------------- module protocol

    def start(self) -> None:
        """Arm the tick and the long duties, resuming their calendars."""
        self._running = True
        if self.agent is None:
            return
        if self.tick_s > 0.0 and self._tick_handle is None:
            self._tick_handle = self.agent.every(self.tick_s, self.tick, name="guardian")
        self._main_shut = bool(self._get_config("guardian.main_shut", False))
        primed = _number(self._state_of(self.tag_count_entity))
        # An unreadable counter primes at zero rather than at nothing: the next
        # push is then a tap, which is what it is -- the API only calls a
        # listener when a value actually changed.
        self._tag_reads = primed if primed is not None else 0.0
        self._arm_duty("pump_exercise", self.pump_exercise_every_s, self.exercise_pump)
        self._arm_duty("flush", self.flush_every_s, self.flush)
        self._arm_duty("condition_record", self.record_every_s, self.condition_record)
        self.tick()
        if self.active:
            self.plan_occupancy()

    def stop(self) -> None:
        """Cancel every timer, and leave the house exactly as it is.

        Deliberately does not switch anything off. A hub restarting must not
        darken a house or stop an AC mid-cycle: the loads Guardian turned on are
        the ones a watcher is looking at, and snapping them all off at once is
        the most visible thing this module could possibly do.
        """
        self._running = False
        clock = getattr(self.agent, "clock", None)
        if clock is not None:
            for handle in list(self._sim_handles):
                clock.cancel(handle)
            for handle in list(self._duty_handles.values()):
                clock.cancel(handle)
            for handle in self._pump_handles + self._flush_handles:
                clock.cancel(handle)
            for cycle in self._cycles.values():
                if cycle.handle is not None:
                    clock.cancel(cycle.handle)
            if self._plan_handle is not None:
                clock.cancel(self._plan_handle)
            if self._tick_handle is not None:
                clock.cancel(self._tick_handle)
        self._sim_handles.clear()
        self._duty_handles.clear()
        self._pump_handles.clear()
        self._flush_handles.clear()
        self._plan_handle = None
        self._tick_handle = None

    def on_state(self, key: str, value: Any) -> None:
        """A device pushed a state. Four things matter here.

        A leak, which must be acted on in the same instant it arrives; a
        humidity reading, which is the dry-cycle trigger; a fob at the reader;
        and nothing else. Everything slower is sampled on the tick.
        """
        for sensor in self.leak_sensors:
            if key == sensor.entity:
                self._on_leak(sensor, value)
                return
        for zone in self.dry_zones.values():
            if key == zone.humidity_entity:
                self._on_humidity(zone, _number(value))
                return
        if self.tag_entity is not None and key == self.tag_entity:
            self._on_tag_identity(_text(value))
            return
        if self.tag_count_entity is not None and key == self.tag_count_entity:
            self._on_tag_count(_number(value))

    def note_house_mode(self, mode: Any) -> None:
        """The house changed its mind. Guardian's duties follow it.

        Called by ``house_state`` for every mode change, which is what lets a
        family who pressed "we are away" get the guardian duties in the same
        second rather than up to a tick later.
        """
        was_active = self.active
        self._mode = _as_mode(mode)
        if self.active and not was_active:
            self._log_event("guardian.armed", mode=self._mode.value)
            self.plan_occupancy()
        elif was_active and not self.active:
            # Cancel the future, leave the present alone. Somebody has just
            # walked in; a light going out as they cross the threshold is a
            # worse experience than a light they switch off themselves.
            self._cancel_plan()
            self._log_event("guardian.disarmed", mode=self._mode.value)

    def note_presence(self, room: str, state: Any) -> None:
        """A room changed. Only an open caretaker visit cares."""
        self._sample_visit()

    def tick(self) -> None:
        """Slow sampling: humidity, occupancy history, battery, open visits."""
        if self.agent is None:
            return
        now = self._now()
        self._sample_humidity(now)
        self._sample_occupancy(now)
        self._sample_battery(now)
        self._sample_visit(now)
        self._expire_visit(now)

    # ------------------------------------------------------------------ leaks

    def _on_leak(self, sensor: LeakSensor, value: Any) -> None:
        """A leak detector changed state. Only the wet edge does anything.

        This path ignores :attr:`active` completely. A hose failing behind a
        washing machine is a leak whether the family is in Dubai or in the next
        room, and a guard that only ran on an empty house would be a guard that
        was off every time somebody could have been hurt by the water.
        """
        wet = _truthy(value)
        was_wet = self._leak_state.get(sensor.entity, False)
        self._leak_state[sensor.entity] = wet
        if not wet or was_wet:
            return

        now = self._now()
        shut = self._shut_main()
        record = {
            "at": now,
            "sensor": sensor.name,
            "room": sensor.room,
            "main_shut": shut,
        }
        self._record(self._leaks, record)
        self._log_event(
            "guardian.leak",
            now,
            sensor=sensor.name,
            room=sensor.room or "",
            main_shut=shut,
        )
        where = f" in {sensor.room}" if sensor.room else ""
        if shut:
            message = (
                f"Water detected{where} ({sensor.name}). The mains valve has been "
                "closed. It will stay closed until somebody opens it from the app "
                "-- a sensor drying out is not a repaired pipe."
            )
        elif self.main_valve_entity is None:
            message = (
                f"Water detected{where} ({sensor.name}). There is no motorised "
                "valve fitted at this site, so nothing has been closed."
            )
        else:
            message = (
                f"Water detected{where} ({sensor.name}). The hub could not reach "
                "the mains valve to close it."
            )
        self._raise(
            Alert(
                type=LEAK_ALERT,
                # Safety, and therefore uncapped. Everything else in this file
                # can wait for the monthly report; water cannot.
                tier=AlertTier.SAFETY,
                message=message,
                at=now,
                room=sensor.room,
                detail={
                    "sensor": sensor.name,
                    "main_shut": shut,
                    "valve": self.main_valve_entity,
                },
            )
        )

    def _shut_main(self) -> bool:
        """Close the motorised main. Returns whether the command went out."""
        if self.main_valve_entity is None:
            return False
        self._command(self.main_valve_entity, state=not self.valve_open_state)
        self._main_shut = True
        self._put_config("guardian.main_shut", True)
        return True

    def reopen_main(self, *, who: str = "the owner") -> bool:
        """Re-open the main after a leak. A person's decision, never the hub's.

        There is deliberately no automatic path back. A leak detector goes dry
        within an hour of the water being switched off, which says nothing at
        all about whether the hose was replaced -- and a valve that reopened on
        its own would put the house back exactly where it was, unattended, with
        the customer believing the feature had protected them.
        """
        if self.main_valve_entity is None:
            return False
        self._command(self.main_valve_entity, state=self.valve_open_state)
        self._main_shut = False
        self._put_config("guardian.main_shut", False)
        self._log_event("guardian.main_reopened", self._now(), who=who)
        return True

    @property
    def main_shut(self) -> bool:
        """Is the mains valve latched closed after a leak?"""
        return self._main_shut

    def leaks(self) -> Tuple[Dict[str, Any], ...]:
        return tuple(self._leaks)

    # ------------------------------------------------------------- dry cycles

    def _on_humidity(self, zone: DryZone, rh: Optional[float]) -> None:
        """A humidity reading arrived. Start, stop or ignore."""
        if rh is None:
            return  # silence beats a wrong number
        now = self._now()
        cycle = self._cycles.get(zone.room)
        if cycle is not None and cycle.running:
            if rh <= zone.stop_rh:
                self._end_cycle(zone, cycle, now, rh, why="the air is dry again")
            return
        if not self.active:
            return
        if rh < zone.start_rh:
            return
        last = self._last_cycle_end.get(zone.room)
        if last is not None and (now - last).total_seconds() < zone.min_gap_s:
            return
        self._start_cycle(zone, now, rh)

    def _start_cycle(self, zone: DryZone, now: datetime, rh: float) -> None:
        """Put one unit into dry mode and arm its hard stop."""
        sent = self._ac_command(
            zone,
            ACCommand(
                power=True, mode="dry", setpoint_c=zone.setpoint_c, fan=zone.fan
            ),
            reason="guardian_dry",
        )
        if not sent:
            return
        cycle = DryCycle(room=zone.room, unit=zone.unit, started_at=now, start_rh=rh)
        self._cycles[zone.room] = cycle
        clock = self.agent.clock
        cycle.handle = clock.after(
            zone.max_runtime_s,
            lambda room=zone.room: self._on_cycle_deadline(room),
            name=f"guardian.dry.{zone.room}",
        )
        self._log_event(
            "guardian.dry_cycle_started", now, room=zone.room, unit=zone.unit, rh=rh
        )
        _LOG.info("guardian: drying %s, RH %.1f%%", zone.room, rh)

    def _on_cycle_deadline(self, room: str) -> None:
        zone = self.dry_zones.get(room)
        cycle = self._cycles.get(room)
        if zone is None or cycle is None or not cycle.running:
            return
        rh = _number(self._state_of(zone.humidity_entity))
        self._end_cycle(zone, cycle, self._now(), rh, why="the cycle ran its hour")

    def _end_cycle(
        self,
        zone: DryZone,
        cycle: DryCycle,
        now: datetime,
        rh: Optional[float],
        *,
        why: str,
    ) -> None:
        """Switch the unit off and judge whether the hour did anything."""
        clock = getattr(self.agent, "clock", None)
        if clock is not None and cycle.handle is not None:
            clock.cancel(cycle.handle)
        cycle.handle = None
        cycle.ended_at = now
        cycle.end_rh = rh
        cycle.why = why
        self._last_cycle_end[zone.room] = now
        self._ac_command(
            zone,
            ACCommand(
                power=False, mode="dry", setpoint_c=zone.setpoint_c, fan=zone.fan
            ),
            reason="guardian_dry_end",
        )
        self._record(self.journal, {"kind": "dry_cycle", **cycle.as_dict()})
        self._log_event(
            "guardian.dry_cycle",
            now,
            room=zone.room,
            unit=zone.unit,
            start_rh=cycle.start_rh,
            end_rh=rh if rh is not None else -1.0,
            duration_s=cycle.duration_s(now),
            why=why,
        )
        self._judge_cycle(zone, cycle, now)

    def _judge_cycle(self, zone: DryZone, cycle: DryCycle, now: datetime) -> None:
        """Did the dehumidification work? If not, the promise has stopped.

        An IR frame that never landed is climate's problem and climate alerts on
        it. This is the other failure: every command verified, the compressor
        drawing current, and the room still at 88 % because the unit is low on
        gas or the drain is blocked. Nothing else in the house would ever
        notice, and the customer finds out when they open a wardrobe in October.
        """
        drop = cycle.drop_rh
        if drop is None:
            return  # the sensor went quiet; that is not evidence of failure
        if drop >= DRY_MIN_DROP_RH:
            self._ineffective[zone.room] = 0
            self._damp_alerted[zone.room] = False
            return
        count = self._ineffective.get(zone.room, 0) + 1
        self._ineffective[zone.room] = count
        if count < DRY_MAX_INEFFECTIVE or self._damp_alerted.get(zone.room):
            return
        self._damp_alerted[zone.room] = True
        self._raise(
            Alert(
                type=DAMP_ALERT,
                # A safety promise that has stopped being kept. The house is
                # above the mould line and the only thing that could bring it
                # down is not bringing it down.
                tier=AlertTier.SAFETY,
                message=(
                    f"{zone.room} has been above {zone.start_rh:g}% humidity through "
                    f"{count} full dry cycles and the air conditioner is not drying "
                    "it. The room is at the level where mould grows. Somebody needs "
                    "to look at the unit."
                ),
                at=now,
                room=zone.room,
                detail={
                    "cycles": count,
                    "start_rh": cycle.start_rh,
                    "end_rh": cycle.end_rh,
                    "unit": zone.unit,
                },
            )
        )

    def _ac_command(self, zone: DryZone, command: ACCommand, *, reason: str) -> bool:
        """Send an AC command through the climate module, or say why not.

        Guardian does not speak infrared. The climate module owns the transport
        *and* the closed loop that verifies it against circuit power, and a dry
        cycle that bypassed that would be a command the hub could not honestly
        claim to have sent.
        """
        climate = self._climate()
        if climate is None:
            self._log_event(
                "guardian.dry_cycle_unavailable",
                self._now(),
                room=zone.room,
                unit=zone.unit,
                why="no climate module is registered",
            )
            return False
        if zone.unit not in getattr(climate, "units", {}):
            self._log_event(
                "guardian.dry_cycle_unavailable",
                self._now(),
                room=zone.room,
                unit=zone.unit,
                why="the climate module does not know this unit",
            )
            return False
        try:
            climate.command(zone.unit, command, reason=reason)
        except Exception:  # pragma: no cover - defensive; a duty must not die
            _LOG.exception("guardian: dry command failed for %s", zone.unit)
            return False
        return True

    def cycle(self, room: str) -> Optional[DryCycle]:
        """The dry cycle running or last run in this room."""
        return self._cycles.get(room)

    @property
    def drying(self) -> Tuple[str, ...]:
        return tuple(
            room for room, cycle in self._cycles.items() if cycle.running
        )

    # ------------------------------------------------------------------ pump

    def exercise_pump(self) -> bool:
        """Run the pump briefly, then stop it and check it actually ran.

        Returns whether the exercise was started. It is refused, and *recorded
        as refused*, when the house is not under guardianship, when a leak has
        latched the main shut -- pumping into a house whose water is off is
        pointless and pumping into one with a burst hose is worse -- or when the
        node's own interlock is holding the contactor open.
        """
        if self.pump_entity is None:
            return False
        now = self._now()
        why = self._pump_refusal()
        if why is not None:
            self._log_event("guardian.pump_exercise_skipped", now, why=why)
            return False

        self._command(self.pump_entity, state=True)
        self._log_event("guardian.pump_exercise_started", now)
        clock = self.agent.clock
        self._pump_handles = [
            clock.after(self.pump_verify_s, self._verify_pump, name="guardian.pump.check"),
            clock.after(self.pump_exercise_s, self._stop_pump, name="guardian.pump.stop"),
        ]
        return True

    def _pump_refusal(self) -> Optional[str]:
        if not self.active:
            return "the house is not under guardianship"
        if self._main_shut:
            return "the mains valve is closed after a leak"
        if self.tank_full_entity and _truthy(self._state_of(self.tank_full_entity)):
            return "the tank is full"
        if self.pump_lockout_entity:
            lockout = self._state_of(self.pump_lockout_entity)
            if _truthy(lockout):
                return "the node's interlock is holding the contactor open"
        return None

    def _verify_pump(self) -> None:
        """Read the aux contact. A pump that did not start is the whole point.

        The exercise exists to keep a bearing free; discovering that the bearing
        has already seized is worth more than the exercise, because it is the
        one fact nobody in the house is in a position to notice.
        """
        if self.pump_running_entity is None:
            return
        now = self._now()
        running = self._state_of(self.pump_running_entity)
        if _truthy(running):
            self._log_event("guardian.pump_exercise_confirmed", now)
            return
        lockout = (
            _truthy(self._state_of(self.pump_lockout_entity))
            if self.pump_lockout_entity
            else False
        )
        if lockout:
            # The node refused, on purpose, for a reason it published. That is
            # the interlock working, not the pump failing.
            self._log_event("guardian.pump_exercise_blocked", now)
            return
        self._log_event("guardian.pump_did_not_start", now)
        self._raise(
            Alert(
                type=PUMP_ALERT,
                tier=AlertTier.SAFETY,
                message=(
                    "The weekly pump exercise was commanded and the pump did not "
                    "start. Nothing is holding it off -- no dry-run or overflow "
                    "lockout -- so the pump, its contactor or its supply has "
                    "failed. There will be no water when the house is opened."
                ),
                at=now,
                detail={"entity": self.pump_entity, "running": False},
            )
        )

    def _stop_pump(self) -> None:
        """Always runs, whatever the verification said."""
        if self.pump_entity is None:
            return
        self._command(self.pump_entity, state=False)
        self._log_event("guardian.pump_exercise_finished", self._now())

    # ----------------------------------------------------------------- flush

    def flush(self) -> bool:
        """Pulse every flush solenoid, refilling traps against sewer gas.

        Returns whether anything was pulsed.
        """
        if not self.flush_entities:
            return False
        if not self.active:
            self._log_event(
                "guardian.flush_skipped",
                self._now(),
                why="the house is not under guardianship",
            )
            return False
        if self._main_shut:
            self._log_event(
                "guardian.flush_skipped",
                self._now(),
                why="the mains valve is closed after a leak",
            )
            return False
        now = self._now()
        clock = self.agent.clock
        self._flush_handles = []
        for entity in self.flush_entities:
            self._command(entity, state=True)
            self._flush_handles.append(
                clock.after(
                    self.flush_s,
                    lambda target=entity: self._close_flush(target),
                    name="guardian.flush",
                )
            )
        self._log_event("guardian.flush", now, valves=len(self.flush_entities))
        return True

    def _close_flush(self, entity: str) -> None:
        """Shut the solenoid. Scheduled at the same moment it was opened.

        The close is armed before anything is opened for a reason: a valve whose
        close depended on a later decision is a valve that stays open when that
        decision does not happen.
        """
        self._command(entity, state=False)
        self._log_event("guardian.flush_closed", self._now(), valve=entity)

    # ---------------------------------------------------- occupancy simulation

    def plan_occupancy(self) -> Dict[str, List[Tuple[datetime, datetime]]]:
        """Learn the pattern and schedule the next day of replay.

        Returns the plan, keyed by channel, so a test and the app can both ask
        what the house is about to pretend to do.
        """
        self._cancel_plan()
        if self.agent is None or not self.active or not self.simulated:
            return {}
        now = self._now()
        store = self._store()
        clock = self.agent.clock
        horizon = now + timedelta(seconds=self.plan_horizon_s)
        plan: Dict[str, List[Tuple[datetime, datetime]]] = {}

        for channel in self.simulated:
            if store is not None:
                self.pattern.learn(store, channel.target, now)
            intervals = self.pattern.plan(channel.target, now, horizon)
            if not intervals:
                self._log_event(
                    "guardian.simulation_dark",
                    now,
                    channel=channel.target,
                    slots=self.pattern.known_slots(channel.target),
                )
                continue
            plan[channel.target] = intervals
            for opens, closes in intervals:
                self._sim_handles.append(
                    clock.after(
                        max(0.0, (opens - now).total_seconds()),
                        lambda ch=channel: self._sim_set(ch, True),
                        name="guardian.sim.on",
                    )
                )
                self._sim_handles.append(
                    clock.after(
                        max(0.0, (closes - now).total_seconds()),
                        lambda ch=channel: self._sim_set(ch, False),
                        name="guardian.sim.off",
                    )
                )

        self._plan = plan
        self._plan_handle = clock.after(
            self.plan_horizon_s, self.plan_occupancy, name="guardian.sim.plan"
        )
        self._log_event(
            "guardian.simulation_planned",
            now,
            channels=len(plan),
            switches=sum(len(v) for v in plan.values()) * 2,
        )
        return plan

    def _sim_set(self, channel: SimulatedChannel, on: bool) -> None:
        """One scheduled switch of the replay, if it is still wanted."""
        if not self._running or not self.active:
            return
        hold = self._hold_entity_for(channel)
        if hold and self._held(hold):
            # The customer said leave this one alone. A hold outlives the
            # holiday, and a house that overrode it while nobody was there to
            # notice would be the worst possible place to override it.
            self._log_event(
                "guardian.simulation_held", self._now(), channel=channel.target
            )
            return
        self._command(channel.target, state=on)
        self._sim_on[channel.target] = on
        self._log_event(
            "guardian.simulation_switched",
            self._now(),
            channel=channel.target,
            state=on,
        )

    def _cancel_plan(self) -> None:
        clock = getattr(self.agent, "clock", None)
        if clock is not None:
            for handle in self._sim_handles:
                clock.cancel(handle)
            if self._plan_handle is not None:
                clock.cancel(self._plan_handle)
        self._sim_handles.clear()
        self._plan_handle = None
        self._plan = {}

    def _sample_occupancy(self, now: datetime) -> None:
        """Record what the family's own switching looks like.

        Only while they are in the house. A pattern that learned from the replay
        would converge on whatever the replay did first, which after a fortnight
        away is the metronome this module exists to avoid.
        """
        store = self._store()
        if store is None or self.active or not self.simulated:
            return
        recorder = getattr(store, "record", None)
        if not callable(recorder):
            return
        for channel in self.simulated:
            state = self._state_of(channel.target)
            if not isinstance(state, bool):
                number = _number(state)
                if number is None:
                    continue  # unreadable is not "off"
                on = bool(number)
            else:
                on = state
            recorder(
                OCCUPANCY_SERIES, 1.0 if on else 0.0, now, channel=channel.target
            )

    def plan_for(self, channel: str) -> Tuple[Tuple[datetime, datetime], ...]:
        """The replay currently scheduled for one channel."""
        return tuple(self._plan.get(channel, ()))

    def _hold_entity_for(self, channel: SimulatedChannel) -> Optional[str]:
        """The ``hold<n>`` channel guarding this target, if the device has one.

        Same derivation the rule engine uses -- ``sw_living.relay2`` is guarded
        by ``sw_living.hold2`` -- because it is the same firmware convention and
        the same customer instruction.
        """
        if channel.hold_entity is not None:
            return channel.hold_entity or None
        device, _, object_id = channel.target.partition(".")
        if not object_id.startswith(_RELAY_SUFFIX):
            return None
        suffix = object_id[len(_RELAY_SUFFIX) :]
        if not suffix.isdigit():
            return None
        candidate = f"{device}.hold{suffix}"
        entities = getattr(self.agent, "entities", None) or {}
        if entities and candidate not in entities:
            return None
        return candidate

    def _held(self, key: str) -> bool:
        """Is this channel under a manual hold?

        Delegated to the rule engine where one is registered, so the hold policy
        has exactly one implementation at runtime. The local fallback is the
        same rule: an unknown hold blocks when the device declared the entity,
        because a customer's "leave this alone" that the hub cannot currently
        read is not permission.
        """
        engine = self._module_with("is_held")
        if engine is not None:
            return bool(engine.is_held(key))
        raw = self._state_of(key)
        if not _is_unknown(raw):
            return _truthy(raw)
        entities = getattr(self.agent, "entities", None) or {}
        return key in entities

    # ---------------------------------------------------------- caretaker log

    def _on_tag_identity(self, uid: str) -> None:
        """The reader published a UID. This says *who*, not necessarily *when*.

        ESPHome only publishes a text sensor when it changes, so the same fob
        tapped twice produces one publication and two taps. That is why the read
        counter is the tap signal wherever one is fitted -- and why a site
        without one gets the weaker guarantee, stated rather than papered over.
        """
        if not uid:
            # The node cleared the entity (a reboot). Forget the credential
            # rather than letting a stale UID name the next visit.
            self._last_tag = ""
            return
        changed = uid != self._last_tag
        self._last_tag = uid
        if self.tag_count_entity is None and changed:
            self._tap(uid)

    def _on_tag_count(self, reads: Optional[float]) -> None:
        """The reader's daily counter moved. That, and only that, is a tap.

        The counter resets to zero at local midnight -- it is
        ``total_increasing`` -- so a fall is a new day, never a tap.
        """
        if reads is None:
            return
        previous = self._tag_reads
        self._tag_reads = reads
        if reads <= previous:
            # A fall is midnight resetting a ``total_increasing`` counter, and a
            # repeat is a republication. Neither is somebody at the door.
            return
        self._tap(self._last_tag or "unknown fob")

    def _tap(self, uid: str) -> None:
        """One presentation of one fob. The first opens a visit, the next closes it."""
        now = self._now()
        visit = self._open_visit
        if visit is not None and visit.who == uid:
            self._close_visit(visit, now, closed_by="tapped out")
            return
        if visit is not None:
            # A different fob while somebody is inside. Both facts are kept: the
            # first visit is closed as overlapping rather than silently extended.
            self._close_visit(visit, now, closed_by="a different fob was presented")
        opened = Visit(who=uid, started_at=now)
        self._open_visit = opened
        self._record(self._visits, opened)
        self._log_event("guardian.visit_started", now, who=uid)

    def _close_visit(self, visit: Visit, now: datetime, *, closed_by: str) -> None:
        visit.ended_at = now
        visit.closed_by = closed_by
        self._open_visit = None
        self._log_event(
            "guardian.visit",
            now,
            who=visit.who,
            duration_s=visit.duration_s or 0.0,
            bodies_seen=visit.bodies_seen,
            corroborated=visit.corroborated,
            photos=len(visit.photos),
            closed_by=closed_by,
        )
        self._record(self.journal, {"kind": "visit", **visit.as_dict()})
        if visit.corroborated:
            return
        # A credential was presented and no sensor in the house ever saw a body.
        # Informational, not safety: the likeliest explanation is a caretaker
        # who tapped, thought better of it and drove away, and waking somebody
        # for that is how an alerting system stops being read.
        self._raise(
            Alert(
                type=VISIT_ALERT,
                tier=AlertTier.INFORMATIONAL,
                message=(
                    f"{visit.who} tapped in and out and no sensor in the house ever "
                    "saw anybody. Either nobody came in, or they stayed where "
                    "there is no sensor."
                ),
                at=now,
                detail=visit.as_dict(),
            )
        )

    def _sample_visit(self, now: Optional[datetime] = None) -> None:
        """Corroborate an open visit against the occupancy count."""
        visit = self._open_visit
        if visit is None:
            return
        bodies = self._body_count()
        if bodies > visit.bodies_seen:
            visit.bodies_seen = bodies

    def _expire_visit(self, now: datetime) -> None:
        """Close a visit nobody tapped out of, rather than leaving it open."""
        visit = self._open_visit
        if visit is None:
            return
        if (now - visit.started_at).total_seconds() >= VISIT_MAX_S:
            self._close_visit(visit, now, closed_by="no second tap")

    def attach_photo(self, reference: str, *, who: str = "") -> bool:
        """Attach a photo reference to the current or most recent visit.

        The hub stores a *reference*, never an image, and never uploads
        anything: handing the reference to the cloud module's outbound queue is
        the whole of its involvement. Control never traverses the cloud, and
        neither does anything else on a path that could block -- a guardian duty
        waiting on an upload over a Kerala 4G link in the monsoon is a guardian
        duty that does not happen.
        """
        visit = self._open_visit or (self._visits[-1] if self._visits else None)
        if visit is None:
            return False
        visit.photos.append(reference)
        now = self._now()
        self._log_event(
            "guardian.visit_photo", now, who=who or visit.who, reference=reference
        )
        cloud = self._module_with("queue")
        if cloud is not None:
            try:
                cloud.queue(
                    "guardian.visit_photo",
                    {"who": who or visit.who, "reference": reference, "at": now},
                )
            except Exception:  # pragma: no cover - the queue must not break a duty
                _LOG.exception("could not queue the visit photo")
        return True

    def visits(self) -> Tuple[Visit, ...]:
        return tuple(self._visits)

    @property
    def open_visit(self) -> Optional[Visit]:
        return self._open_visit

    # --------------------------------------------------------------- battery

    def _sample_battery(self, now: datetime) -> None:
        """Watch the inverter's state of charge on an unattended house.

        Duck-typed onto whatever module can answer ``battery_fraction``. A house
        nobody is in still has a fridge in it, and a battery that goes flat
        during a long KSEB cut takes the fridge with it -- silently, for as long
        as the family is away.
        """
        energy = self._module_with("battery_fraction")
        if energy is None:
            return
        try:
            reading = energy.battery_fraction()
        except Exception:  # pragma: no cover - defensive
            return
        fraction = getattr(reading, "value", None)
        if fraction is None or not getattr(reading, "known", True):
            return
        store = self._store()
        recorder = getattr(store, "record", None)
        if callable(recorder):
            recorder(BATTERY_SERIES, float(fraction), now)
        if not self.active:
            return
        if fraction > self.battery_floor:
            self._battery_alerted = False
            return
        if self._battery_alerted:
            return
        self._battery_alerted = True
        runtime = self._battery_runtime(energy)
        self._raise(
            Alert(
                type=BATTERY_ALERT,
                tier=AlertTier.SAFETY,
                message=(
                    f"The inverter battery is at {fraction * 100:.0f}% with nobody in "
                    "the house"
                    + (
                        f" and about {runtime / 60:.0f} minutes of run time left"
                        if runtime is not None
                        else ""
                    )
                    + ". When it stops, so does the fridge."
                ),
                at=now,
                detail={"fraction": fraction, "runtime_s": runtime},
            )
        )

    @staticmethod
    def _battery_runtime(energy: Any) -> Optional[float]:
        getter = getattr(energy, "battery_runtime", None)
        if not callable(getter):
            return None
        try:
            reading = getter()
        except Exception:  # pragma: no cover - defensive
            return None
        value = getattr(reading, "value", None)
        return None if value is None else float(value)

    def _sample_humidity(self, now: datetime) -> None:
        """Record every dry zone's RH, so the condition record has a series."""
        store = self._store()
        recorder = getattr(store, "record", None)
        for zone in self.dry_zones.values():
            rh = _number(self._state_of(zone.humidity_entity))
            if rh is None:
                continue
            if callable(recorder):
                recorder(HUMIDITY_SERIES, rh, now, room=zone.room)
            # The tick is also the fallback trigger: a node that publishes RH
            # only on a large change could otherwise sit above the threshold
            # without ever pushing an update that crossed it.
            self._on_humidity(zone, rh)

    # ------------------------------------------------------- condition record

    def condition_record(self, *, at: Optional[datetime] = None) -> Dict[str, Any]:
        """The monthly report on a house nobody has seen.

        Built entirely from what was recorded rather than from live readings, so
        it says what the month was like rather than what this minute is like.
        Humidity is reported as a :class:`~veyviz_agent.types.Reading` carrying
        its own confidence, and a room whose sensor was silent all month reports
        ``UNKNOWN`` rather than a comfortable-looking zero.
        """
        now = at or self._now()
        since = now - timedelta(seconds=self.record_every_s)
        store = self._store()
        record: Dict[str, Any] = {
            "site": getattr(self.agent, "site", ""),
            "from": since,
            "to": now,
            "mode": self._mode.value,
            "main_shut": self._main_shut,
        }

        humidity: Dict[str, Reading] = {}
        for room in self.dry_zones:
            humidity[room] = self._humidity_reading(store, room, since, now)
        record["humidity_max"] = {
            room: reading.value for room, reading in humidity.items()
        }
        record["humidity_confidence"] = {
            room: reading.confidence.value for room, reading in humidity.items()
        }

        record["dry_cycles"] = len(self._events(store, "guardian.dry_cycle", since))
        record["pump_exercises"] = len(
            self._events(store, "guardian.pump_exercise_started", since)
        )
        record["pump_failures"] = len(
            self._events(store, "guardian.pump_did_not_start", since)
        )
        record["flushes"] = len(self._events(store, "guardian.flush", since))
        record["leaks"] = len(self._events(store, "guardian.leak", since))
        visit_events = self._events(store, "guardian.visit", since)
        record["visits"] = len(visit_events)
        record["visit_minutes"] = round(
            sum(float(e.get("duration_s", 0.0) or 0.0) for e in visit_events) / 60.0, 1
        )
        record["battery_min"] = self._battery_min(store, since, now)

        self._log_event(
            "guardian.condition_record",
            now,
            dry_cycles=record["dry_cycles"],
            pump_exercises=record["pump_exercises"],
            flushes=record["flushes"],
            leaks=record["leaks"],
            visits=record["visits"],
        )
        self._record(self.journal, {"kind": "condition_record", **record})
        self._raise(
            Alert(
                type=RECORD_ALERT,
                # Never pushed. This is a report the owner opens, not an
                # interruption -- the month it needs to interrupt somebody, one
                # of the SAFETY alerts above will already have done so.
                tier=AlertTier.INFORMATIONAL,
                message=self._record_prose(record, humidity),
                at=now,
                detail={
                    key: value
                    for key, value in record.items()
                    if key not in {"from", "to"}
                },
            )
        )
        return record

    def _humidity_reading(
        self, store: Any, room: str, since: datetime, until: datetime
    ) -> Reading:
        reader = getattr(store, "hourly", None)
        if not callable(reader):
            return Reading.unknown(at=until)
        try:
            buckets = reader(HUMIDITY_SERIES, since, until, room=room)
        except Exception:  # pragma: no cover - defensive
            return Reading.unknown(at=until)
        if not buckets:
            return Reading.unknown(at=until)
        return Reading(
            value=max(float(b["max"]) for b in buckets),
            confidence=Confidence.MEASURED,
            at=until,
            unit="%",
        )

    def _battery_min(
        self, store: Any, since: datetime, until: datetime
    ) -> Optional[float]:
        reader = getattr(store, "hourly", None)
        if not callable(reader):
            return None
        try:
            buckets = reader(BATTERY_SERIES, since, until)
        except Exception:  # pragma: no cover - defensive
            return None
        if not buckets:
            return None
        return min(float(b["min"]) for b in buckets)

    @staticmethod
    def _events(store: Any, kind: str, since: datetime) -> List[Dict[str, Any]]:
        reader = getattr(store, "events", None)
        if not callable(reader):
            return []
        try:
            return list(reader(kind, since))
        except Exception:  # pragma: no cover - defensive
            return []

    @staticmethod
    def _record_prose(record: Mapping[str, Any], humidity: Mapping[str, Reading]) -> str:
        """Plain language, because this is the thing the owner actually reads."""
        parts: List[str] = []
        damp = [
            f"{room} peaked at {reading.value:.0f}%"
            for room, reading in sorted(humidity.items())
            if reading.known and reading.value is not None
        ]
        unknown = sorted(room for room, r in humidity.items() if not r.known)
        if damp:
            parts.append("Humidity: " + ", ".join(damp) + ".")
        if unknown:
            parts.append(
                "No humidity readings at all from " + ", ".join(unknown) + "."
            )
        parts.append(
            f"{record['dry_cycles']} dry cycle(s), {record['pump_exercises']} pump "
            f"exercise(s), {record['flushes']} flush(es)."
        )
        if record.get("pump_failures"):
            parts.append(
                f"The pump failed to start {record['pump_failures']} time(s)."
            )
        if record.get("leaks"):
            parts.append(f"{record['leaks']} leak alarm(s).")
        if record.get("main_shut"):
            parts.append("The mains valve is closed and waiting for somebody to open it.")
        parts.append(
            f"{record['visits']} caretaker visit(s), {record['visit_minutes']:g} minutes "
            "in total."
        )
        return " ".join(parts)

    # ------------------------------------------------------------- read model

    @property
    def mode(self) -> HouseMode:
        """What Guardian believes the house is doing."""
        return self._mode

    @property
    def active(self) -> bool:
        """Are the vacant-house duties running?

        The leak response is deliberately not gated on this.
        """
        mode = self._house_mode()
        return mode in self.vacant_modes

    def snapshot(self) -> Dict[str, Any]:
        """Everything the app or the support line wants about Guardian."""
        return {
            "mode": self._mode.value,
            "active": self.active,
            "main_shut": self._main_shut,
            "drying": list(self.drying),
            "leaks": [dict(leak) for leak in self._leaks[-10:]],
            "visits": [visit.as_dict() for visit in self._visits[-10:]],
            "open_visit": self._open_visit.as_dict() if self._open_visit else None,
            "simulated": {
                channel.target: {
                    "on": self._sim_on.get(channel.target),
                    "slots": self.pattern.known_slots(channel.target),
                    "plan": [
                        (opens, closes)
                        for opens, closes in self._plan.get(channel.target, [])
                    ],
                }
                for channel in self.simulated
            },
        }

    # --------------------------------------------------------------- plumbing

    def _arm_duty(self, name: str, every_s: float, run: Callable[[], None]) -> None:
        """Schedule a long-period duty, resuming its calendar across a reboot.

        The last run is persisted, so a hub that restarts on Thursday does not
        push the weekly pump exercise to next Thursday -- and does not run it
        immediately either, which after three reboots would be three exercises
        in an afternoon.

        The stamp records the *attempt*, not the run. A duty refused because the
        family came home keeps the same weekly cadence rather than firing the
        moment they leave again, which is what a customer would experience as
        the hub having waited for them to go.
        """
        if every_s <= 0.0:
            return
        now = self._now()
        last = self._get_config(f"guardian.{name}.last")
        if isinstance(last, datetime):
            due = last + timedelta(seconds=every_s)
        else:
            # Never run here. The first one falls a full period out: a pump that
            # ran yesterday does not need exercising the moment a hub is fitted.
            due = now + timedelta(seconds=every_s)
        delay = max(0.0, (due - now).total_seconds())

        def _fire() -> None:
            self._duty_handles.pop(name, None)
            try:
                run()
            finally:
                self._put_config(f"guardian.{name}.last", self._now())
                if self._running:
                    self._arm_duty(name, every_s, run)

        self._duty_handles[name] = self.agent.clock.after(
            delay, _fire, name=f"guardian.{name}"
        )

    def _house_mode(self) -> HouseMode:
        """The house's own mode where a house-state module says so.

        Read rather than cached so a Guardian registered before ``house_state``
        is still correct: registration order belongs to whoever assembles the
        hub, and a duty that ran on a stale mode would fail silently.
        """
        house = self._module_with("mode", attribute=True)
        mode = getattr(house, "mode", None) if house is not None else None
        if isinstance(mode, HouseMode):
            self._mode = mode
        return self._mode

    def _module_with(self, capability: str, *, attribute: bool = False) -> Any:
        """Find a registered module offering a capability, without importing it."""
        modules = getattr(self.agent, "modules", None) or {}
        for module in modules.values():
            if module is self:
                continue
            if attribute:
                if getattr(module, capability, None) is not None:
                    return module
            elif callable(getattr(module, capability, None)):
                return module
        return None

    def _climate(self) -> Any:
        """The AC controller, found by duck typing rather than by import."""
        modules = getattr(self.agent, "modules", None) or {}
        for module in modules.values():
            if module is self:
                continue
            if callable(getattr(module, "command", None)) and isinstance(
                getattr(module, "units", None), dict
            ):
                return module
        return None

    def _body_count(self) -> int:
        occupancy = self._module_with("body_count")
        if occupancy is None:
            return 0
        try:
            return int(occupancy.body_count())
        except Exception:  # pragma: no cover - defensive
            return 0

    def _state_of(self, key: Optional[str]) -> Any:
        if not key or self.agent is None:
            return None
        return self.agent.state_of(key)

    def _command(self, key: str, **command: Any) -> None:
        if self.agent is None:
            return
        self.agent.command(key, **command)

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

    def _log_event(self, kind: str, at: Optional[datetime] = None, **fields: Any) -> None:
        store = self._store()
        logger = getattr(store, "log_event", None)
        if callable(logger):
            try:
                logger(kind, at or self._now(), **fields)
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
            f"<GuardianModule {self._mode.value} active={self.active} "
            f"drying={list(self.drying)} main_shut={self._main_shut}>"
        )


# ----------------------------------------------------------------- helpers


def _as_mode(value: Any) -> HouseMode:
    """Coerce a config string or enum to a :class:`HouseMode`."""
    if isinstance(value, HouseMode):
        return value
    try:
        return HouseMode(str(value))
    except ValueError:
        raise GuardianConfigurationError(
            f"{value!r} is not a house mode; expected one of "
            f"{[m.value for m in HouseMode]}"
        ) from None


def _leaks_from(spec: Any) -> Tuple[LeakSensor, ...]:
    """Build leak sensors from the config's mapping form.

    Accepts ``name: entity`` and ``name: {entity: ..., room: ...}``, because a
    site with one detector should not have to write a mapping to say so.
    """
    if not spec:
        return ()
    if not isinstance(spec, Mapping):
        raise GuardianConfigurationError(
            "leaks must be a mapping of name to entity or to {entity: ..., room: ...}"
        )
    sensors: List[LeakSensor] = []
    for name, value in spec.items():
        if isinstance(value, str):
            sensors.append(LeakSensor(name=str(name), entity=value))
            continue
        if isinstance(value, Mapping) and value.get("entity"):
            unknown = sorted(set(value) - {"entity", "room"})
            if unknown:
                raise GuardianConfigurationError(
                    f"leak sensor {name!r}: unknown setting(s) {unknown}"
                )
            sensors.append(
                LeakSensor(
                    name=str(name),
                    entity=str(value["entity"]),
                    room=value.get("room"),
                )
            )
            continue
        raise GuardianConfigurationError(
            f"leak sensor {name!r}: needs an entity to read; got {value!r}"
        )
    return tuple(sensors)


def _simulated_from(
    spec: Any, config: Mapping[str, Any]
) -> Tuple[SimulatedChannel, ...]:
    """Resolve simulated channels against the site's own load table.

    Named loads rather than raw entities, so the kind checked against
    :data:`~veyviz_agent.rules.NEVER_AUTOMATED` is the kind the install survey
    recorded for that channel -- the dangerous mistake being a channel labelled
    ``light`` in one place that is a socket in the other.
    """
    if not spec:
        return ()
    bindings = {binding.load: binding for binding in load_bindings(config)}
    channels: List[SimulatedChannel] = []
    for name in spec:
        binding = bindings.get(str(name))
        if binding is None:
            raise GuardianConfigurationError(
                f"guardian.simulate names {name!r}, which is not in the site's "
                f"loads table; known loads are {sorted(bindings)}"
            )
        channels.append(SimulatedChannel.from_binding(binding))
    return tuple(channels)
