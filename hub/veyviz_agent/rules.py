"""The deterministic rule engine -- the load-control policy, as data.

Every automation in Veyviz is a :class:`Rule`: a trigger, a set of conditions
and a set of actions, all of them inert typed objects. Nothing in this module
generates code, compiles a string, or evaluates an expression. That is not
squeamishness about ``eval``; it is the only way a rule can be *inspected*
before it runs. A generated automation can only be checked by executing it, and
"switch a 3 kW geyser to find out what this does" is not a test strategy.

WHAT THIS FILE IS
-----------------
The table below is the product. It is reproduced here because the code that
enforces it should sit next to the statement of it:

===========  ==============================================  =======================
Load         Turns on when                                   Never
===========  ==============================================  =======================
Lights       present AND lux below threshold                 in daylight
Corridor     presence, 20% dim, 5-minute timeout             full brightness at night
Outdoor      astronomical sunset -> sunrise from lat/lon     on a lux sensor
Fan          present AND temp > 27 C AND dwell > 3 min       for a walk-through
Sockets      never presence-driven                           automated at all
AC           predicted arrival                               reactive
Geyser       schedule + learned usage                        --
Pooja lamp   always on                                       automated, ever
Pump         tank level only                                 --
===========  ==============================================  =======================

:class:`LoadKind` has exactly nine members: the nine rows. A load kind that is
not in the table cannot be expressed, so it cannot be automated by accident.

THE TWO REFUSALS
----------------
A rule targeting a socket or a pooja lamp raises :class:`RuleConfigurationError`
at load time -- when the :class:`Rule` is constructed, before anything is
scheduled and long before anything is switched. It is deliberately *not* a rule
that quietly evaluates to false, because a silent no-op looks exactly like a
working install right up until the day it matters.

A socket can have an immersion rod, a nebuliser or a chest freezer in it, and
the hub has no way to know which. A shrine going dark because an automation
decided so is a smaller electrical event and a much larger one for the family
living there. Neither failure is recoverable by an apology, so neither is
allowed to be a runtime decision.

The refusal is enforced twice over: once on the kind the rule declares, and
once on the kind the *site configuration* says that channel actually drives --
because the dangerous version of this mistake is a rule labelled "light" that
points at ``sw_living.relay3``, which is a socket.

HOLDS
-----
Three flips of a wall switch publish ``hold<n>`` on that channel: the customer
has said leave this one alone. The engine checks the hold before every command,
in both directions -- a hold suppresses the turn-off as firmly as the turn-on,
because "stop touching this" is not a statement about polarity.

TIME
----
Everything comes from ``agent.clock``. There is no ``datetime.now()`` in this
file and there must not be one: a sunset rule that read wall time would pass in
June and fail in December, and a dwell timer that read wall time could not be
tested at all.
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone, tzinfo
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

from veyviz_agent.types import RoomState

_LOG = logging.getLogger("veyviz.rules")

__all__ = [
    # errors
    "RuleConfigurationError",
    # vocabulary
    "LoadKind",
    "NEVER_AUTOMATED",
    "TriggerKind",
    "Trigger",
    "Condition",
    "Action",
    "Rule",
    "LoadBinding",
    "Thresholds",
    "Firing",
    "Context",
    # conditions
    "Occupied",
    "Unoccupied",
    "DwellAtLeast",
    "LuxBelow",
    "LuxAbove",
    "TemperatureAbove",
    "TemperatureBelow",
    "TankLevelBelow",
    "TankLevelAbove",
    "SensorAbove",
    "SensorBelow",
    "EntityIs",
    "Between",
    "SolarNight",
    "ArrivalWithin",
    "LearnedUsage",
    "Not",
    "AnyOf",
    # actions
    "SetSwitch",
    "SetLight",
    # sun
    "SunTimes",
    "sun_times",
    "ZENITH_OFFICIAL",
    "ZENITH_CIVIL",
    "ZENITH_NAUTICAL",
    "ZENITH_ASTRONOMICAL",
    # engine
    "RuleEngine",
    "default_rules",
    "load_bindings",
    "unautomated",
    "validate_rule",
]


# --------------------------------------------------------------------- errors


class RuleConfigurationError(ValueError):
    """A rule that must never be loaded, rejected at load time.

    Raised while the :class:`Rule` is being constructed, so an install with a
    bad rule fails on start-up with a message naming the load -- rather than
    running for six months and then not doing the thing it was bought for.
    """


# ----------------------------------------------------------------- vocabulary


class LoadKind(str, Enum):
    """The nine rows of the policy table, and nothing else.

    A kind outside this set cannot be constructed, which means an installer
    cannot invent ``LoadKind.MISC`` and hang an automation off it. If a new kind
    of load needs automating, the table gets a new row and this enum gets a new
    member -- in the same commit, with the policy for it written down.
    """

    LIGHT = "light"
    #: Circulation space. Dim and time-limited: nobody stands in a corridor.
    CORRIDOR = "corridor"
    OUTDOOR = "outdoor"
    FAN = "fan"
    SOCKET = "socket"
    AC = "ac"
    GEYSER = "geyser"
    POOJA_LAMP = "pooja_lamp"
    PUMP = "pump"


#: The two loads the engine refuses to automate. See the module docstring.
NEVER_AUTOMATED = frozenset({LoadKind.SOCKET, LoadKind.POOJA_LAMP})


#: Occupancy ordering. GRACE sits below OCCUPIED so a rule that requires a
#: confirmed occupant will not *start* during the grace window, while a rule
#: that only asks for presence keeps holding through it -- which is exactly the
#: asymmetry that stops a light dropping on a radar that blinked.
_OCCUPANCY_RANK: Dict[RoomState, int] = {
    RoomState.EMPTY: 0,
    RoomState.TRANSIENT: 1,
    RoomState.GRACE: 2,
    RoomState.OCCUPIED: 3,
}


# ---------------------------------------------------------------- thresholds


@dataclass(frozen=True)
class Thresholds:
    """Shipped defaults for the policy table.

    Every number here is a customer-visible decision, so they live in one place
    and are overridable per site rather than being buried in the rule builders.
    """

    #: 300 lx. ``daylight_no_lights`` measures ~250 lx just after sunrise and
    #: ~1150 lx at midday through the same window, so the threshold separates
    #: two states of a room that a person would also describe differently.
    lux: float = 300.0
    #: Hold a light through a brief loss of the occupant before dropping it.
    light_grace_s: float = 60.0
    corridor_brightness: float = 0.2
    corridor_timeout_s: float = 300.0
    #: Ceiling applied to any corridor action at night, whatever the rule says.
    night_brightness: float = 0.2
    fan_temperature_c: float = 27.0
    #: Three minutes. A walk-through is four seconds; a person who has been in
    #: the room for three minutes is staying.
    fan_dwell_s: float = 180.0
    fan_off_after_s: float = 120.0
    #: The AC may only run ahead of a predicted arrival, never in reaction to a
    #: temperature it just measured.
    ac_arrival_minutes: float = 30.0
    geyser_start: dtime = dtime(5, 30)
    geyser_end: dtime = dtime(7, 0)
    pump_on_below_pct: float = 30.0
    pump_off_above_pct: float = 95.0
    #: Kochi. Overridden per site from the install survey.
    latitude: float = 9.9312
    longitude: float = 76.2673


DEFAULT_THRESHOLDS = Thresholds()


# ------------------------------------------------------------- sun arithmetic

#: Geometric centre of the sun at the horizon plus refraction -- the "sunset"
#: on a calendar. This is the one outdoor lights want: a lamp that waits for
#: astronomical twilight leaves the porch dark for well over an hour.
ZENITH_OFFICIAL = 90.833
ZENITH_CIVIL = 96.0
ZENITH_NAUTICAL = 102.0
ZENITH_ASTRONOMICAL = 108.0

_UTC = timezone.utc


@dataclass(frozen=True)
class SunTimes:
    """Sunrise and sunset for one calendar day at one place.

    ``sunrise``/``sunset`` are None in the polar cases, which is why they are
    optional rather than merely unlikely -- and why ``always_up`` exists instead
    of the caller having to guess what a missing sunrise meant.
    """

    day: date
    sunrise: Optional[datetime]
    sunset: Optional[datetime]
    always_up: bool = False
    always_down: bool = False


def _hour_angle_ut(
    day_of_year: int, lat: float, lon: float, zenith: float, rising: bool
) -> Optional[float]:
    """One half of the sunrise equation, in UT hours, or None if no event.

    Transcribed from the Almanac for Computers sunrise/sunset algorithm. Kept as
    plain trigonometry rather than pulled from a dependency because the hub
    ships to a device with no package manager on it.
    """
    lng_hour = lon / 15.0
    t = day_of_year + (((6.0 if rising else 18.0) - lng_hour) / 24.0)

    mean_anomaly = (0.9856 * t) - 3.289
    true_long = (
        mean_anomaly
        + (1.916 * math.sin(math.radians(mean_anomaly)))
        + (0.020 * math.sin(math.radians(2 * mean_anomaly)))
        + 282.634
    ) % 360.0

    right_asc = math.degrees(math.atan(0.91764 * math.tan(math.radians(true_long)))) % 360.0
    # atan collapses the circle to half of it; put the right ascension back in
    # the same quadrant as the longitude before converting it to hours.
    right_asc += (math.floor(true_long / 90.0) * 90.0) - (
        math.floor(right_asc / 90.0) * 90.0
    )
    right_asc /= 15.0

    sin_dec = 0.39782 * math.sin(math.radians(true_long))
    cos_dec = math.cos(math.asin(sin_dec))

    cos_h = (
        math.cos(math.radians(zenith)) - (sin_dec * math.sin(math.radians(lat)))
    ) / (cos_dec * math.cos(math.radians(lat)))
    if cos_h > 1.0 or cos_h < -1.0:
        return None

    if rising:
        hour_angle = 360.0 - math.degrees(math.acos(cos_h))
    else:
        hour_angle = math.degrees(math.acos(cos_h))
    hour_angle /= 15.0

    local_mean = hour_angle + right_asc - (0.06571 * t) - 6.622
    return (local_mean - lng_hour) % 24.0


def sun_times(
    day: date,
    latitude: float,
    longitude: float,
    tz: tzinfo,
    *,
    zenith: float = ZENITH_OFFICIAL,
) -> SunTimes:
    """Sunrise and sunset for ``day`` at ``latitude``/``longitude``.

    Args:
        day: calendar day, in ``tz``.
        latitude: degrees north, negative south.
        longitude: degrees east, negative west.
        tz: the site's timezone. India has no DST, so a fixed offset is exact.
        zenith: solar zenith counted as the event. Default is the official
            sunrise/sunset including refraction.

    Returns:
        A :class:`SunTimes` with timezone-aware datetimes in ``tz``.
    """
    day_of_year = day.toordinal() - date(day.year, 1, 1).toordinal() + 1
    midnight_utc = datetime(day.year, day.month, day.day, tzinfo=_UTC)

    rise_ut = _hour_angle_ut(day_of_year, latitude, longitude, zenith, True)
    set_ut = _hour_angle_ut(day_of_year, latitude, longitude, zenith, False)

    sunrise = (
        (midnight_utc + timedelta(hours=rise_ut)).astimezone(tz)
        if rise_ut is not None
        else None
    )
    sunset = (
        (midnight_utc + timedelta(hours=set_ut)).astimezone(tz)
        if set_ut is not None
        else None
    )

    # Which polar case it is depends on the hemisphere and the season; the sign
    # of the declination term decides, and cos_h > 1 means the sun stays down.
    always_up = False
    always_down = False
    if rise_ut is None or set_ut is None:
        always_up = _polar_sun_is_up(day_of_year, latitude, longitude, zenith)
        always_down = not always_up
    return SunTimes(
        day=day,
        sunrise=sunrise,
        sunset=sunset,
        always_up=always_up,
        always_down=always_down,
    )


def _polar_sun_is_up(day_of_year: int, lat: float, lon: float, zenith: float) -> bool:
    """True when the missing sunrise means midnight sun rather than polar night."""
    lng_hour = lon / 15.0
    t = day_of_year + ((12.0 - lng_hour) / 24.0)
    mean_anomaly = (0.9856 * t) - 3.289
    true_long = (
        mean_anomaly
        + (1.916 * math.sin(math.radians(mean_anomaly)))
        + (0.020 * math.sin(math.radians(2 * mean_anomaly)))
        + 282.634
    ) % 360.0
    sin_dec = 0.39782 * math.sin(math.radians(true_long))
    cos_dec = math.cos(math.asin(sin_dec))
    cos_h = (
        math.cos(math.radians(zenith)) - (sin_dec * math.sin(math.radians(lat)))
    ) / (cos_dec * math.cos(math.radians(lat)))
    return cos_h < -1.0


# -------------------------------------------------------------------- context


def _is_unknown(value: Any) -> bool:
    """True when a state carries no usable information.

    ``UNAVAILABLE`` from the device API is neither a number nor a string and
    raises on arithmetic, so it lands here rather than being silently coerced
    to zero. Deliberately duck-typed: the hub cannot import the simulator, and
    on real hardware the same idea arrives as a NaN with ``missing_state`` set.
    """
    if value is None:
        return True
    if isinstance(value, (bool, str)):
        return False
    if isinstance(value, (int, float)):
        return math.isnan(float(value))
    return True


def _truthy(value: Any) -> bool:
    """Interpret a binary entity state, without guessing at an unknown one."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"on", "true", "yes", "1"}
    if isinstance(value, (int, float)):
        return bool(value)
    return False


@dataclass(frozen=True)
class Context:
    """Everything a condition is allowed to look at.

    Conditions get this and nothing else -- no agent, no clients, no world. A
    condition that cannot reach the agent cannot switch anything, which makes
    "conditions are pure" a property of the types rather than a convention.
    """

    now: datetime
    #: Reads the API client cache via ``agent.state_of``.
    state_of: Callable[[str], Any]
    room_state: Callable[[str], RoomState]
    #: Seconds the room has been continuously non-empty.
    dwell: Callable[[str], float]
    #: Minutes until a predicted arrival in a room, or None if not predicted.
    arrival: Callable[[str], Optional[float]] = lambda room: None
    #: Probability this appliance is wanted now, from learned usage, or None.
    usage: Callable[[str], Optional[float]] = lambda appliance: None
    tz: tzinfo = _UTC

    def number(self, key: str) -> Optional[float]:
        """A numeric reading, or None when the device has nothing to say."""
        raw = self.state_of(key)
        if _is_unknown(raw) or isinstance(raw, (bool, str)):
            return None
        return float(raw)

    def local_time(self) -> dtime:
        return self.now.timetz().replace(tzinfo=None)


# ----------------------------------------------------------------- conditions


class Condition:
    """A pure predicate over a :class:`Context`. Data, never code.

    Subclasses are frozen dataclasses, so a rule can be compared, hashed,
    logged, serialised for the app and shown to a customer for approval before
    anybody agrees to it.
    """

    def holds(self, ctx: Context) -> bool:  # pragma: no cover - abstract
        raise NotImplementedError

    def keys(self) -> Tuple[str, ...]:
        """Entity keys this condition reads, for trigger matching."""
        key = getattr(self, "key", None)
        return (key,) if isinstance(key, str) else ()

    def rooms(self) -> Tuple[str, ...]:
        room = getattr(self, "room", None)
        return (room,) if isinstance(room, str) else ()

    def describe(self) -> str:
        return self.__class__.__name__


@dataclass(frozen=True)
class Occupied(Condition):
    """The room holds an occupant of at least ``min_state`` confidence."""

    room: str
    min_state: RoomState = RoomState.OCCUPIED

    def holds(self, ctx: Context) -> bool:
        return _OCCUPANCY_RANK[ctx.room_state(self.room)] >= _OCCUPANCY_RANK[
            self.min_state
        ]

    def describe(self) -> str:
        return f"{self.room} is at least {self.min_state.value}"


@dataclass(frozen=True)
class Unoccupied(Condition):
    room: str

    def holds(self, ctx: Context) -> bool:
        return ctx.room_state(self.room) is RoomState.EMPTY

    def describe(self) -> str:
        return f"{self.room} is empty"


@dataclass(frozen=True)
class DwellAtLeast(Condition):
    """The occupant has stayed put long enough to be worth acting on."""

    room: str
    seconds: float

    def holds(self, ctx: Context) -> bool:
        return ctx.dwell(self.room) >= self.seconds

    def describe(self) -> str:
        return f"somebody has been in {self.room} for {self.seconds:g}s"


@dataclass(frozen=True)
class _Compare(Condition):
    """Numeric comparison against one entity.

    An unknown reading fails the comparison rather than defaulting either way.
    That means a dead lux sensor leaves lights off instead of switching them on
    at noon: silence beats a wrong number, and the failure is the quiet one.
    """

    key: str
    value: float
    above: bool = False

    def holds(self, ctx: Context) -> bool:
        reading = ctx.number(self.key)
        if reading is None:
            return False
        return reading > self.value if self.above else reading < self.value

    def describe(self) -> str:
        return f"{self.key} {'>' if self.above else '<'} {self.value:g}"


@dataclass(frozen=True, init=False)
class SensorBelow(_Compare):
    def __init__(self, key: str, value: float) -> None:
        super().__init__(key=key, value=value, above=False)


@dataclass(frozen=True, init=False)
class SensorAbove(_Compare):
    def __init__(self, key: str, value: float) -> None:
        super().__init__(key=key, value=value, above=True)


@dataclass(frozen=True, init=False)
class LuxBelow(_Compare):
    """The room is dim enough that a lamp would make a difference.

    A distinct type rather than a ``SensorBelow`` on an illuminance entity,
    because :func:`validate_rule` has to be able to tell whether a light rule
    consults daylight at all -- and sniffing entity names for "illuminance"
    would be a policy check that a rename could silently defeat.
    """

    def __init__(self, key: str, lux: float) -> None:
        super().__init__(key=key, value=lux, above=False)


@dataclass(frozen=True, init=False)
class LuxAbove(_Compare):
    def __init__(self, key: str, lux: float) -> None:
        super().__init__(key=key, value=lux, above=True)


@dataclass(frozen=True, init=False)
class TemperatureAbove(_Compare):
    def __init__(self, key: str, celsius: float) -> None:
        super().__init__(key=key, value=celsius, above=True)


@dataclass(frozen=True, init=False)
class TemperatureBelow(_Compare):
    def __init__(self, key: str, celsius: float) -> None:
        super().__init__(key=key, value=celsius, above=False)


@dataclass(frozen=True, init=False)
class TankLevelBelow(_Compare):
    def __init__(self, key: str, percent: float) -> None:
        super().__init__(key=key, value=percent, above=False)


@dataclass(frozen=True, init=False)
class TankLevelAbove(_Compare):
    def __init__(self, key: str, percent: float) -> None:
        super().__init__(key=key, value=percent, above=True)


@dataclass(frozen=True)
class EntityIs(Condition):
    """A binary or text entity equals ``expected``. Unknown never matches."""

    key: str
    expected: Any = True

    def holds(self, ctx: Context) -> bool:
        raw = ctx.state_of(self.key)
        if _is_unknown(raw):
            return False
        if isinstance(self.expected, bool):
            return _truthy(raw) is self.expected
        return raw == self.expected

    def describe(self) -> str:
        return f"{self.key} is {self.expected!r}"


@dataclass(frozen=True)
class Between(Condition):
    """A local time-of-day window. Wraps midnight when ``start`` > ``end``."""

    start: dtime
    end: dtime

    def holds(self, ctx: Context) -> bool:
        now = ctx.local_time()
        if self.start <= self.end:
            return self.start <= now < self.end
        return now >= self.start or now < self.end

    def describe(self) -> str:
        return f"between {self.start:%H:%M} and {self.end:%H:%M}"


@dataclass(frozen=True)
class SolarNight(Condition):
    """Between sunset and sunrise, computed from latitude and longitude.

    Outdoor lighting is on this and never on a lux sensor. A photocell on a
    porch reads the lamp it is switching, hunts at dusk, and reads dark under a
    monsoon cloud at two in the afternoon. The sun's position is not a matter
    of opinion, and a hub that knows where the house is can simply calculate it.
    """

    latitude: float
    longitude: float
    zenith: float = ZENITH_OFFICIAL
    #: Switch on this many minutes before sunset / off after sunrise.
    margin_minutes: float = 0.0

    def holds(self, ctx: Context) -> bool:
        times = sun_times(
            ctx.now.date(),
            self.latitude,
            self.longitude,
            ctx.now.tzinfo or ctx.tz,
            zenith=self.zenith,
        )
        if times.always_up:
            return False
        if times.always_down or times.sunrise is None or times.sunset is None:
            return True
        margin = timedelta(minutes=self.margin_minutes)
        return ctx.now >= (times.sunset - margin) or ctx.now < (times.sunrise + margin)

    def describe(self) -> str:
        return "after sunset and before sunrise"


@dataclass(frozen=True)
class ArrivalWithin(Condition):
    """Somebody is predicted to arrive in this room within ``minutes``.

    The AC hangs off this and nothing else. A reactive AC starts when the room
    is already hot, which is the same as saying it starts too late; the whole
    value of knowing a household's pattern is being able to start early.
    """

    room: str
    minutes: float

    def holds(self, ctx: Context) -> bool:
        eta = ctx.arrival(self.room)
        return eta is not None and 0.0 <= eta <= self.minutes

    def describe(self) -> str:
        return f"somebody is expected in {self.room} within {self.minutes:g} min"


@dataclass(frozen=True)
class LearnedUsage(Condition):
    """The household's own history says this appliance is wanted about now."""

    appliance: str
    threshold: float = 0.5
    #: What to answer before there is any history. The geyser sets this true so
    #: a fresh install still heats water on the schedule the installer set,
    #: instead of doing nothing for a fortnight and being reported as broken.
    when_unknown: bool = False

    def holds(self, ctx: Context) -> bool:
        probability = ctx.usage(self.appliance)
        if probability is None:
            return self.when_unknown
        return probability >= self.threshold

    def describe(self) -> str:
        return f"{self.appliance} is usually wanted now"


@dataclass(frozen=True)
class Not(Condition):
    condition: Condition

    def holds(self, ctx: Context) -> bool:
        return not self.condition.holds(ctx)

    def keys(self) -> Tuple[str, ...]:
        return self.condition.keys()

    def rooms(self) -> Tuple[str, ...]:
        return self.condition.rooms()

    def describe(self) -> str:
        return f"not ({self.condition.describe()})"


@dataclass(frozen=True, init=False)
class AnyOf(Condition):
    conditions: Tuple[Condition, ...]

    def __init__(self, *conditions: Condition) -> None:
        object.__setattr__(self, "conditions", tuple(conditions))

    def holds(self, ctx: Context) -> bool:
        return any(c.holds(ctx) for c in self.conditions)

    def keys(self) -> Tuple[str, ...]:
        return tuple(k for c in self.conditions for k in c.keys())

    def rooms(self) -> Tuple[str, ...]:
        return tuple(r for c in self.conditions for r in c.rooms())

    def describe(self) -> str:
        return " or ".join(c.describe() for c in self.conditions)


def _flatten(conditions: Iterable[Condition]) -> Tuple[Condition, ...]:
    """Every condition in a tree, so validation cannot be dodged by nesting."""
    out: List[Condition] = []
    for condition in conditions:
        out.append(condition)
        if isinstance(condition, Not):
            out.extend(_flatten([condition.condition]))
        elif isinstance(condition, AnyOf):
            out.extend(_flatten(condition.conditions))
    return tuple(out)


# -------------------------------------------------------------------- actions


class Action:
    """Something the engine may ask the agent to do. Also data.

    An action carries a target and a payload; it does not hold the agent and
    cannot call it. The engine is the only thing that turns an action into an
    ``agent.command``, which is what keeps the hold check impossible to bypass.
    """

    target: str

    def command(self) -> Dict[str, Any]:  # pragma: no cover - abstract
        raise NotImplementedError

    def inverse(self) -> "Action":  # pragma: no cover - abstract
        raise NotImplementedError

    def describe(self) -> str:
        return f"{self.__class__.__name__} {self.target}"


@dataclass(frozen=True)
class SetSwitch(Action):
    """Drive a relay channel."""

    target: str
    state: bool = True

    def command(self) -> Dict[str, Any]:
        return {"state": bool(self.state)}

    def inverse(self) -> "SetSwitch":
        return SetSwitch(self.target, not self.state)

    def describe(self) -> str:
        return f"switch {self.target} {'on' if self.state else 'off'}"


@dataclass(frozen=True)
class SetLight(Action):
    """Drive a light, optionally at a stated brightness (0..1)."""

    target: str
    state: bool = True
    brightness: Optional[float] = None

    def __post_init__(self) -> None:
        if self.brightness is not None and not 0.0 < self.brightness <= 1.0:
            raise RuleConfigurationError(
                f"{self.target}: brightness must be in (0, 1], got {self.brightness!r}"
            )

    def command(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"state": bool(self.state)}
        if self.state and self.brightness is not None:
            payload["brightness"] = float(self.brightness)
        return payload

    def inverse(self) -> "SetLight":
        return SetLight(self.target, False)

    def describe(self) -> str:
        if not self.state:
            return f"switch {self.target} off"
        if self.brightness is None:
            return f"switch {self.target} on"
        return f"switch {self.target} on at {self.brightness:.0%}"


# ------------------------------------------------------------------- triggers


class TriggerKind(str, Enum):
    """What class of change wakes a rule up.

    The trigger is not decoration: it decides which rules are re-evaluated when
    a state update lands, so a house with a hundred rules does not walk all of
    them every time a power meter publishes.
    """

    PRESENCE = "presence"
    STATE = "state"
    SOLAR = "solar"
    SCHEDULE = "schedule"
    TANK = "tank"
    ARRIVAL = "arrival"


#: Triggers with no entity behind them; they can only be noticed by the tick.
_TIME_DRIVEN = frozenset({TriggerKind.SOLAR, TriggerKind.SCHEDULE, TriggerKind.ARRIVAL})


@dataclass(frozen=True)
class Trigger:
    """What the rule is watching."""

    kind: TriggerKind
    room: Optional[str] = None
    entity: Optional[str] = None

    def describe(self) -> str:
        if self.room:
            return f"{self.kind.value} in {self.room}"
        if self.entity:
            return f"{self.kind.value} on {self.entity}"
        return self.kind.value


# ---------------------------------------------------------------------- rules


@dataclass(frozen=True)
class Rule:
    """One automation, entirely as data.

    Args:
        name: unique within an engine; appears in the firing log and the app.
        load_kind: which row of the policy table this rule is claiming.
        target: ``device.entity`` the rule may switch. Nothing else may be.
        trigger: what wakes it.
        conditions: ALL must hold for the rule to act.
        actions: what to do when they do.
        off_conditions: ALL must hold to release. Empty means "release when the
            turn-on conditions stop holding", which is what most rules want;
            the pump wants hysteresis and states both edges.
        off_actions: derived as the inverse of ``actions`` unless given.
        off_after_s: seconds the release condition must persist. This is the
            corridor's five-minute timeout and the light's grace window.
        hold_entity: the ``hold<n>`` channel to consult. None derives it from
            the target; the empty string opts out for a channel that has none.

    Raises:
        RuleConfigurationError: if the rule violates the policy table. Raised
            here, at construction, which is load time.
    """

    name: str
    load_kind: LoadKind
    target: str
    trigger: Trigger
    conditions: Tuple[Condition, ...] = ()
    actions: Tuple[Action, ...] = ()
    off_conditions: Tuple[Condition, ...] = ()
    off_actions: Tuple[Action, ...] = ()
    off_after_s: float = 0.0
    hold_entity: Optional[str] = None
    room: Optional[str] = None
    load: Optional[str] = None
    auto_off: bool = True
    enabled: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "conditions", tuple(self.conditions))
        object.__setattr__(self, "actions", tuple(self.actions))
        object.__setattr__(self, "off_conditions", tuple(self.off_conditions))
        off_actions = tuple(self.off_actions)
        if not off_actions and self.auto_off:
            off_actions = tuple(action.inverse() for action in self.actions)
        object.__setattr__(self, "off_actions", off_actions)
        validate_rule(self)

    # ------------------------------------------------------------ inspection

    def entity_keys(self) -> Tuple[str, ...]:
        """Every entity this rule reads or writes."""
        keys: List[str] = [self.target]
        for condition in _flatten(self.conditions) + _flatten(self.off_conditions):
            keys.extend(condition.keys())
        for action in self.actions + self.off_actions:
            keys.append(action.target)
        return tuple(dict.fromkeys(keys))

    def watches(self, key: str, presence_sources: Mapping[str, str]) -> bool:
        """Should a state update on ``key`` re-evaluate this rule?

        Args:
            key: the ``device.entity`` that just changed.
            presence_sources: device name -> room, so a presence-triggered rule
                wakes on its own room's sensor node and not on every meter in
                the house.
        """
        if key in self.entity_keys():
            return True
        if self.trigger.entity == key:
            return True
        if self.trigger.kind is TriggerKind.PRESENCE:
            device = key.partition(".")[0]
            room = presence_sources.get(device)
            return room is not None and room == (self.trigger.room or self.room)
        return False

    def time_driven(self) -> bool:
        """True when only the periodic tick can notice this rule changing."""
        return self.trigger.kind in _TIME_DRIVEN

    def explain(self) -> str:
        """Plain-language rendering, for the approval screen and the log."""
        when = " and ".join(c.describe() for c in self.conditions) or "always"
        does = " and ".join(a.describe() for a in self.actions) or "nothing"
        return f"When {when}, {does}."


# ----------------------------------------------------------------- validation


#: Entity object_ids that carry ambient light. The firmware publishes
#: "Illuminance" from the BH1750; the alternatives are here so an outdoor rule
#: cannot reach a lux reading through a differently named node.
_LUX_ENTITY_NAMES = frozenset({"illuminance", "lux", "ambient_light", "light_level"})


def _count(rule: Rule, *types: type) -> int:
    return sum(1 for c in _flatten(rule.conditions) if isinstance(c, types))


def _require(rule: Rule, ok: bool, why: str) -> None:
    if not ok:
        raise RuleConfigurationError(f"rule {rule.name!r} ({rule.target}): {why}")


def validate_rule(rule: Rule) -> None:
    """Check one rule against the policy table. Raises, never warns.

    Every branch below is a row of the table turned into a load-time check. The
    point is that the table is enforced on rules a human wrote or an LLM
    proposed, not only on the ones :func:`default_rules` builds -- those are
    correct by construction and are not where the mistakes come from.
    """
    if rule.load_kind in NEVER_AUTOMATED:
        raise RuleConfigurationError(
            f"rule {rule.name!r} targets {rule.target} which is a "
            f"{rule.load_kind.value}: {_REFUSAL_REASON[rule.load_kind]} "
            "This is refused at load time rather than ignored at runtime, "
            "because an automation that silently does nothing looks exactly "
            "like one that works."
        )

    _require(rule, bool(rule.actions), "a rule with no actions does nothing")
    for action in rule.actions + rule.off_actions:
        _require(
            rule,
            action.target == rule.target,
            f"action targets {action.target} but the rule declares {rule.target}; "
            "a rule may only switch the load it names",
        )

    if rule.load_kind is LoadKind.LIGHT:
        _require(
            rule,
            _count(rule, Occupied) >= 1,
            "a light rule must require an occupant; lighting an empty room is "
            "the whole thing customers complain about",
        )
        _require(
            rule,
            _count(rule, LuxBelow) >= 1,
            "a light rule must consult a lux threshold, or it will switch a "
            "lamp on in full daylight",
        )
    elif rule.load_kind is LoadKind.CORRIDOR:
        _require(
            rule,
            _count(rule, Occupied) >= 1,
            "a corridor rule must require presence",
        )
        _require(
            rule,
            0.0 < rule.off_after_s <= DEFAULT_THRESHOLDS.corridor_timeout_s,
            "a corridor rule needs a timeout of at most "
            f"{DEFAULT_THRESHOLDS.corridor_timeout_s:g}s; nobody stands in a corridor",
        )
    elif rule.load_kind is LoadKind.OUTDOOR:
        _require(
            rule,
            _count(rule, SolarNight) >= 1,
            "an outdoor rule runs on sunset and sunrise computed from lat/lon",
        )
        _require(
            rule,
            _count(rule, LuxBelow, LuxAbove) == 0,
            "an outdoor light must not run on a lux sensor: the sensor reads "
            "the lamp it is switching, and hunts at dusk",
        )
        # Belt and braces: the typed lux conditions above are the honest way to
        # express it, but a generic SensorBelow pointed at an illuminance entity
        # is the same mistake wearing a different hat.
        _require(
            rule,
            not any(
                key.rsplit(".", 1)[-1] in _LUX_ENTITY_NAMES
                for condition in _flatten(rule.conditions)
                for key in condition.keys()
            ),
            "an outdoor light must not read an illuminance entity at all",
        )
    elif rule.load_kind is LoadKind.FAN:
        _require(rule, _count(rule, Occupied) >= 1, "a fan rule must require an occupant")
        _require(
            rule,
            _count(rule, TemperatureAbove) >= 1,
            "a fan rule must require a temperature above a threshold",
        )
        dwell = [c for c in _flatten(rule.conditions) if isinstance(c, DwellAtLeast)]
        _require(
            rule,
            bool(dwell),
            "a fan rule must require a dwell time, or it starts for a "
            "four-second walk-through",
        )
        _require(
            rule,
            all(c.seconds >= DEFAULT_THRESHOLDS.fan_dwell_s for c in dwell),
            "a fan dwell shorter than "
            f"{DEFAULT_THRESHOLDS.fan_dwell_s:g}s does not exclude a walk-through",
        )
    elif rule.load_kind is LoadKind.AC:
        _require(
            rule,
            _count(rule, ArrivalWithin) >= 1,
            "an AC rule must be driven by a predicted arrival; an AC that "
            "starts because the room is already hot has started too late",
        )
    elif rule.load_kind is LoadKind.GEYSER:
        _require(
            rule,
            _count(rule, Between) >= 1,
            "a geyser rule must carry a schedule; learned usage refines the "
            "window, it does not replace it",
        )
    elif rule.load_kind is LoadKind.PUMP:
        _require(
            rule,
            _count(rule, TankLevelBelow, TankLevelAbove) >= 1,
            "a pump rule must be driven by tank level",
        )
        _require(
            rule,
            _count(rule, Occupied, Unoccupied, DwellAtLeast, ArrivalWithin) == 0,
            "a pump runs on tank level only; presence has no bearing on whether "
            "the overhead tank needs filling",
        )
        _require(
            rule,
            _count(rule, LuxBelow, LuxAbove) == 0,
            "a pump runs on tank level only",
        )


_REFUSAL_REASON: Dict[LoadKind, str] = {
    LoadKind.SOCKET: (
        "a socket can have an immersion rod, a nebuliser or a chest freezer in "
        "it, and the hub cannot know which, so no automation may ever drive one."
    ),
    LoadKind.POOJA_LAMP: (
        "a pooja lamp is always on; a shrine going dark because an automation "
        "decided so is not a fault the customer will forgive."
    ),
}


# ------------------------------------------------------------------- bindings


@dataclass(frozen=True)
class LoadBinding:
    """What is wired to a channel, from the install survey.

    The hub needs this to enforce the refusals against reality rather than
    against a label: the dangerous mistake is a rule that says ``light`` and
    points at the channel the socket is on.
    """

    load: str
    kind: LoadKind
    target: str
    room: str
    #: Sensor entities for this load's room. Set from the presence node.
    lux_key: Optional[str] = None
    temperature_key: Optional[str] = None
    level_key: Optional[str] = None
    hold_entity: Optional[str] = None

    @property
    def automatable(self) -> bool:
        return self.kind not in NEVER_AUTOMATED


def load_bindings(config: Mapping[str, Any]) -> Tuple[LoadBinding, ...]:
    """Build bindings from a site config's ``loads`` section.

    The expected shape, which is the hub's own and not the simulator's::

        loads:
          light_living: {kind: light, target: sw_living.relay1, room: living}

    Sensor keys are filled in from ``sensors: {living: presence_living}`` when
    the load does not name its own.

    Raises:
        RuleConfigurationError: on an unknown load kind or a missing target,
            because a mistyped kind that defaulted to something would be a
            silent policy change.
    """
    sensors: Mapping[str, str] = config.get("sensors") or {}
    out: List[LoadBinding] = []
    for load, spec in (config.get("loads") or {}).items():
        spec = dict(spec or {})
        raw_kind = spec.get("kind")
        try:
            kind = LoadKind(str(raw_kind))
        except ValueError:
            raise RuleConfigurationError(
                f"load {load!r}: unknown kind {raw_kind!r}; the policy table has "
                f"{sorted(k.value for k in LoadKind)}"
            ) from None
        target = spec.get("target")
        if not target:
            raise RuleConfigurationError(f"load {load!r}: no target entity")
        room = str(spec.get("room") or "")
        node = sensors.get(room)
        out.append(
            LoadBinding(
                load=load,
                kind=kind,
                target=str(target),
                room=room,
                lux_key=spec.get("lux_key") or (f"{node}.illuminance" if node else None),
                temperature_key=spec.get("temperature_key")
                or (f"{node}.temperature" if node else None),
                level_key=spec.get("level_key"),
                hold_entity=spec.get("hold_entity"),
            )
        )
    return tuple(out)


def unautomated(bindings: Iterable[LoadBinding]) -> Tuple[LoadBinding, ...]:
    """Loads the engine will deliberately never touch.

    Exposed so the app can say "this socket is not automated, by design"
    instead of leaving the customer to notice the absence.
    """
    return tuple(b for b in bindings if not b.automatable)


# -------------------------------------------------------------- default rules


def default_rules(
    bindings: Iterable[LoadBinding],
    *,
    thresholds: Thresholds = DEFAULT_THRESHOLDS,
) -> Tuple[Rule, ...]:
    """The policy table, instantiated for one house.

    Sockets and pooja lamps get no rule at all -- not a disabled one, not one
    whose conditions never hold. :func:`unautomated` reports them so the absence
    is visible in the app rather than inferred from silence.

    A load whose room has no lux or temperature sensor gets no rule for the part
    of the policy that needs one, because the alternative is a light rule with
    no daylight check, which is the exact failure the table forbids.
    """
    rules: List[Rule] = []
    for binding in bindings:
        if not binding.automatable:
            _LOG.info(
                "%s is a %s: left unautomated by policy",
                binding.load,
                binding.kind.value,
            )
            continue
        rule = _default_rule(binding, thresholds)
        if rule is not None:
            rules.append(rule)
    return tuple(rules)


def _default_rule(binding: LoadBinding, th: Thresholds) -> Optional[Rule]:
    """One row of the table for one load, or None if the sensors are missing."""
    kind = binding.kind
    common: Dict[str, Any] = {
        "target": binding.target,
        "load_kind": kind,
        "room": binding.room,
        "load": binding.load,
        "hold_entity": binding.hold_entity,
    }

    if kind is LoadKind.LIGHT:
        if not binding.lux_key:
            _LOG.warning(
                "%s: no lux sensor for room %r, so no light rule -- a light rule "
                "without a daylight check is the one thing the policy forbids",
                binding.load,
                binding.room,
            )
            return None
        return Rule(
            name=f"{binding.load}.presence_light",
            trigger=Trigger(TriggerKind.PRESENCE, room=binding.room),
            conditions=(
                Occupied(binding.room),
                LuxBelow(binding.lux_key, th.lux),
            ),
            actions=(SetSwitch(binding.target, True),),
            # Released on the room emptying, NOT on "the turn-on conditions
            # stopped holding". The lamp contributes 320 lx of its own, so a
            # light that switched itself off as soon as the room read bright
            # would switch off the moment it succeeded, and then back on, for
            # as long as somebody stayed in the room.
            off_conditions=(Unoccupied(binding.room),),
            off_after_s=th.light_grace_s,
            **common,
        )

    if kind is LoadKind.CORRIDOR:
        return Rule(
            name=f"{binding.load}.corridor",
            trigger=Trigger(TriggerKind.PRESENCE, room=binding.room),
            # Any presence at all, including a transit: a corridor exists to be
            # walked through, which is why it is dim and on a short timer
            # instead of waiting for a dwell that will never happen.
            conditions=(Occupied(binding.room, min_state=RoomState.TRANSIENT),),
            actions=(
                SetLight(binding.target, True, brightness=th.corridor_brightness),
            ),
            off_conditions=(Unoccupied(binding.room),),
            off_after_s=th.corridor_timeout_s,
            **common,
        )

    if kind is LoadKind.OUTDOOR:
        return Rule(
            name=f"{binding.load}.dusk_to_dawn",
            trigger=Trigger(TriggerKind.SOLAR, room=binding.room),
            conditions=(SolarNight(th.latitude, th.longitude),),
            actions=(SetSwitch(binding.target, True),),
            **common,
        )

    if kind is LoadKind.FAN:
        if not binding.temperature_key:
            _LOG.warning(
                "%s: no temperature sensor for room %r, so no fan rule",
                binding.load,
                binding.room,
            )
            return None
        return Rule(
            name=f"{binding.load}.comfort_fan",
            trigger=Trigger(TriggerKind.PRESENCE, room=binding.room),
            conditions=(
                Occupied(binding.room),
                TemperatureAbove(binding.temperature_key, th.fan_temperature_c),
                DwellAtLeast(binding.room, th.fan_dwell_s),
            ),
            actions=(SetSwitch(binding.target, True),),
            off_conditions=(Unoccupied(binding.room),),
            off_after_s=th.fan_off_after_s,
            **common,
        )

    if kind is LoadKind.AC:
        return Rule(
            name=f"{binding.load}.precool_on_arrival",
            trigger=Trigger(TriggerKind.ARRIVAL, room=binding.room),
            conditions=(ArrivalWithin(binding.room, th.ac_arrival_minutes),),
            actions=(SetSwitch(binding.target, True),),
            **common,
        )

    if kind is LoadKind.GEYSER:
        return Rule(
            name=f"{binding.load}.morning_schedule",
            trigger=Trigger(TriggerKind.SCHEDULE, room=binding.room),
            conditions=(
                Between(th.geyser_start, th.geyser_end),
                LearnedUsage(binding.load, when_unknown=True),
            ),
            actions=(SetSwitch(binding.target, True),),
            **common,
        )

    if kind is LoadKind.PUMP:
        if not binding.level_key:
            _LOG.warning("%s: no tank level entity, so no pump rule", binding.load)
            return None
        return Rule(
            name=f"{binding.load}.tank_level",
            trigger=Trigger(TriggerKind.TANK, entity=binding.level_key),
            conditions=(TankLevelBelow(binding.level_key, th.pump_on_below_pct),),
            # Stated as its own edge rather than "not below 30": filling to 30%
            # and stopping would cycle the motor every few minutes, and a
            # borewell pump's enemy is starts, not running hours.
            off_conditions=(TankLevelAbove(binding.level_key, th.pump_off_above_pct),),
            actions=(SetSwitch(binding.target, True),),
            **common,
        )

    return None  # pragma: no cover - LoadKind is exhaustive above


# ------------------------------------------------------------------- firings


@dataclass(frozen=True)
class Firing:
    """One decision the engine made, kept for tests, the app and diagnostics."""

    rule: str
    target: str
    at: datetime
    command: Dict[str, Any]
    #: ``fired``, ``held`` (a manual hold blocked it) or ``clamped``.
    outcome: str = "fired"

    def as_dict(self) -> Dict[str, Any]:
        return {
            "rule": self.rule,
            "target": self.target,
            "at": self.at,
            "command": dict(self.command),
            "outcome": self.outcome,
        }


@dataclass
class _RuleState:
    """Mutable per-rule bookkeeping. Never part of the rule itself."""

    applied: bool = False
    since: Optional[datetime] = None
    release_pending_since: Optional[datetime] = None


_RELAY_RE = re.compile(r"^(?P<device>.+)\.relay(?P<channel>\d+)$")


class _NullOccupancy:
    """What the engine believes before a presence module is registered.

    Empty, always. A rule engine with no presence source switching lights on
    would be worse than one that does nothing.
    """

    def room_state(self, room: str) -> RoomState:
        return RoomState.EMPTY


# -------------------------------------------------------------------- engine


class RuleEngine:
    """Evaluates the rule set and is the only thing that acts on it.

    Registered as an agent module::

        agent.register("rules", RuleEngine(default_rules(bindings)))

    Args:
        rules: the initial rule set. Each is validated as it is added, so a bad
            one fails here rather than at 2am.
        bindings: what is wired where. Used to refuse a rule that targets a
            socket or a pooja lamp even when the rule claims otherwise.
        thresholds: shipped defaults, for the night-brightness clamp.
        occupancy: anything with ``room_state(room)`` and optionally
            ``occupied_since(room)``. Defaults to the agent's ``presence``
            module at :meth:`start`, and to "empty everywhere" if there is none.
        arrivals: anything with ``minutes_to_arrival(room)``.
        usage: anything with ``usage_probability(appliance, at)``.
        tick_s: how often time-driven rules are re-checked.
    """

    #: Injected by ``agent.register``.
    agent: Any = None

    def __init__(
        self,
        rules: Iterable[Rule] = (),
        *,
        bindings: Iterable[LoadBinding] = (),
        thresholds: Thresholds = DEFAULT_THRESHOLDS,
        occupancy: Any = None,
        arrivals: Any = None,
        usage: Any = None,
        tick_s: float = 5.0,
        log_limit: int = 500,
    ) -> None:
        self.thresholds = thresholds
        self.tick_s = tick_s
        self.bindings: Dict[str, LoadBinding] = {b.target: b for b in bindings}
        self._occupancy = occupancy
        self._arrivals = arrivals
        self._usage = usage
        self._rules: Dict[str, Rule] = {}
        self._state: Dict[str, _RuleState] = {}
        #: room -> when it stopped being empty. The engine keeps its own dwell
        #: so it works against a presence module that only exposes the state.
        self._non_empty_since: Dict[str, datetime] = {}
        self._log: List[Firing] = []
        self._log_limit = log_limit
        self._handle: Any = None
        for rule in rules:
            self.add(rule)

    # ------------------------------------------------------------- rule set

    def add(self, rule: Rule) -> Rule:
        """Load one rule, refusing it if the site says its target is off-limits.

        The :class:`Rule` constructor has already checked the kind the rule
        declares. This checks the kind the *house* says that channel drives,
        which is the check that catches a light rule pointed at a socket.
        """
        binding = self.bindings.get(rule.target)
        if binding is not None and not binding.automatable:
            raise RuleConfigurationError(
                f"rule {rule.name!r} targets {rule.target}, which this house "
                f"wires to {binding.load!r} -- a {binding.kind.value}. "
                f"{_REFUSAL_REASON[binding.kind]}"
            )
        if rule.name in self._rules:
            raise RuleConfigurationError(f"duplicate rule name {rule.name!r}")
        self._rules[rule.name] = rule
        self._state[rule.name] = _RuleState()
        return rule

    def extend(self, rules: Iterable[Rule]) -> None:
        for rule in rules:
            self.add(rule)

    def remove(self, name: str) -> None:
        self._rules.pop(name, None)
        self._state.pop(name, None)

    @property
    def rules(self) -> Tuple[Rule, ...]:
        return tuple(self._rules.values())

    def rule(self, name: str) -> Rule:
        return self._rules[name]

    # ------------------------------------------------------- module protocol

    def start(self) -> None:
        """Resolve providers and start the tick."""
        if self._occupancy is None:
            self._occupancy = self._module_with("room_state") or _NullOccupancy()
        if self._arrivals is None:
            self._arrivals = self._module_with("minutes_to_arrival")
        if self._usage is None:
            self._usage = self._module_with("usage_probability")
        if self.agent is not None and self._handle is None:
            self._handle = self.agent.every(self.tick_s, self.tick, name="rules")

    def stop(self) -> None:
        if self._handle is not None and self.agent is not None:
            self.agent.clock.cancel(self._handle)
        self._handle = None

    def on_state(self, key: str, value: Any) -> None:
        """A device pushed a new state. Re-evaluate whatever cares."""
        sources = self._presence_sources()
        interested = [r for r in self._rules.values() if r.watches(key, sources)]
        if interested:
            self.evaluate(interested)

    def note_presence(self, room: str, state: RoomState) -> None:
        """Optional fast path for a presence module that wants to push.

        Without this the engine notices a room going occupied on the next tick,
        which is up to ``tick_s`` of the customer standing in the dark.
        """
        self._track_dwell(room, state, self._now())
        interested = [
            r
            for r in self._rules.values()
            if room in self._rooms_of(r)
        ]
        if interested:
            self.evaluate(interested)

    def tick(self) -> None:
        self.evaluate()

    # ------------------------------------------------------------ evaluation

    def evaluate(self, rules: Optional[Sequence[Rule]] = None) -> List[Firing]:
        """Evaluate rules and act. Returns what it did, for tests and the app."""
        ctx = self.context()
        fired: List[Firing] = []
        for rule in rules if rules is not None else list(self._rules.values()):
            if not rule.enabled:
                continue
            fired.extend(self._evaluate_one(rule, ctx))
        return fired

    def _evaluate_one(self, rule: Rule, ctx: Context) -> List[Firing]:
        state = self._state.setdefault(rule.name, _RuleState())
        engage = bool(rule.conditions) and all(c.holds(ctx) for c in rule.conditions)

        if rule.off_conditions:
            release = all(c.holds(ctx) for c in rule.off_conditions)
        else:
            release = not engage

        if engage:
            # An engaged rule cancels any pending release: somebody came back.
            state.release_pending_since = None
            if state.applied:
                return []
            return self._run(rule, rule.actions, ctx, engaged=True)

        # Only a rule that engaged something may release it. The engine does not
        # switch off loads it did not switch on: a pump the customer started at
        # the wall is theirs, and the tank's overflow interlock lives on the
        # node anyway, where it works with the hub unplugged.
        if release and state.applied:
            if rule.off_after_s > 0.0:
                if state.release_pending_since is None:
                    state.release_pending_since = ctx.now
                    return []
                elapsed = (ctx.now - state.release_pending_since).total_seconds()
                if elapsed < rule.off_after_s:
                    return []
            # The pending timer is cleared inside _run, and only on success: a
            # release blocked by a hold must not silently restart its own
            # countdown, or clearing the hold would buy the load another grace
            # window it has already served.
            return self._run(rule, rule.off_actions, ctx, engaged=False)

        return []

    def _run(
        self, rule: Rule, actions: Sequence[Action], ctx: Context, *, engaged: bool
    ) -> List[Firing]:
        """Send the commands for one rule, unless the channel is held."""
        hold = self.hold_entity_for(rule)
        if hold and self.is_held(hold):
            # The customer said leave this alone. Recorded, not silent, and the
            # rule is left un-applied so it acts the moment the hold releases.
            firing = self._record(
                Firing(rule.name, rule.target, ctx.now, {"hold": hold}, "held")
            )
            _LOG.info("rule %s blocked by manual hold on %s", rule.name, hold)
            return [firing]

        fired: List[Firing] = []
        for action in actions:
            command, clamped = self._command_for(rule, action, ctx)
            self.agent.command(action.target, **command)
            fired.append(
                self._record(
                    Firing(
                        rule.name,
                        action.target,
                        ctx.now,
                        command,
                        "clamped" if clamped else "fired",
                    )
                )
            )
        state = self._state[rule.name]
        state.applied = engaged
        state.since = ctx.now
        state.release_pending_since = None
        return fired

    def _command_for(
        self, rule: Rule, action: Action, ctx: Context
    ) -> Tuple[Dict[str, Any], bool]:
        """The payload to send, after the night-brightness ceiling.

        The clamp is applied here, at the point of actuation, rather than being
        validated once at load time -- so a corridor rule written by hand, or
        proposed by the LLM and approved by a customer who did not think about
        3am, still cannot put a corridor at full brightness in the dark.
        """
        command = action.command()
        brightness = command.get("brightness")
        if (
            rule.load_kind is LoadKind.CORRIDOR
            and brightness is not None
            and brightness > self.thresholds.night_brightness
            and self._is_night(ctx)
        ):
            command["brightness"] = self.thresholds.night_brightness
            return command, True
        return command, False

    def _is_night(self, ctx: Context) -> bool:
        return SolarNight(self.thresholds.latitude, self.thresholds.longitude).holds(ctx)

    # ------------------------------------------------------------------ holds

    def hold_entity_for(self, rule: Rule) -> Optional[str]:
        """The ``hold<n>`` channel guarding this rule's target, if any.

        Derived from the target -- ``sw_living.relay2`` is guarded by
        ``sw_living.hold2`` -- and only when the device actually reported such
        an entity, so a DB-module contactor with no hold channel is not blocked
        by a phantom one.
        """
        if rule.hold_entity is not None:
            return rule.hold_entity or None
        match = _RELAY_RE.match(rule.target)
        if match is None:
            return None
        candidate = f"{match.group('device')}.hold{match.group('channel')}"
        entities = getattr(self.agent, "entities", None) or {}
        if entities and candidate not in entities:
            return None
        return candidate

    def is_held(self, key: str) -> bool:
        """Is this channel under a manual hold?

        An unknown hold state blocks, but only when the device told us the hold
        entity exists. A hold that reads UNAVAILABLE means the customer's "leave
        this alone" is out of sight, and acting anyway would be guessing about
        the one input that exists to stop us guessing.
        """
        raw = self.agent.state_of(key)
        if _is_unknown(raw):
            entities = getattr(self.agent, "entities", None) or {}
            return key in entities
        return _truthy(raw)

    # ---------------------------------------------------------------- context

    def context(self) -> Context:
        """Build the evaluation context and advance the dwell timers."""
        now = self._now()
        for room in self._rooms():
            self._track_dwell(room, self._room_state(room), now)
        return Context(
            now=now,
            state_of=self._state_of,
            room_state=self._room_state,
            dwell=self._dwell,
            arrival=self._arrival,
            usage=self._usage_of,
            tz=now.tzinfo or _UTC,
        )

    def _now(self) -> datetime:
        now = self.agent.clock.now
        if now.tzinfo is None:
            # A naive clock would make every sunset comparison ambiguous. Treat
            # it as site-local, which is what a naive scenario timestamp means.
            now = now.replace(tzinfo=_UTC)
        return now

    def _state_of(self, key: str) -> Any:
        return self.agent.state_of(key)

    def _room_state(self, room: str) -> RoomState:
        provider = self._occupancy
        if provider is None:
            return RoomState.EMPTY
        state = provider.room_state(room)
        return state if isinstance(state, RoomState) else RoomState(str(state))

    def _track_dwell(self, room: str, state: RoomState, now: datetime) -> None:
        if state is RoomState.EMPTY:
            self._non_empty_since.pop(room, None)
        else:
            self._non_empty_since.setdefault(room, now)

    def _dwell(self, room: str) -> float:
        """Seconds the room has been continuously non-empty.

        Prefers the presence module's own answer when it has one, because the
        module sees every transition and the engine only sees the ones its tick
        happens to land on.
        """
        provider = self._occupancy
        since = None
        getter = getattr(provider, "occupied_since", None)
        if callable(getter):
            since = getter(room)
        if since is None:
            since = self._non_empty_since.get(room)
        if since is None:
            return 0.0
        now = self._now()
        if since.tzinfo is None:
            since = since.replace(tzinfo=now.tzinfo or _UTC)
        return max(0.0, (now - since).total_seconds())

    def _arrival(self, room: str) -> Optional[float]:
        provider = self._arrivals
        if provider is None:
            return None
        return provider.minutes_to_arrival(room)

    def _usage_of(self, appliance: str) -> Optional[float]:
        provider = self._usage
        if provider is None:
            return None
        return provider.usage_probability(appliance, self._now())

    def _module_with(self, attribute: str) -> Any:
        """Find a registered module offering a capability, without importing it.

        Duck typing rather than an import, so ``rules.py`` does not depend on
        ``presence.py`` and either can be tested with the other absent.
        """
        modules = getattr(self.agent, "modules", None) or {}
        for module in modules.values():
            if module is self:
                continue
            if callable(getattr(module, attribute, None)):
                return module
        return None

    def _presence_sources(self) -> Mapping[str, str]:
        config = getattr(self.agent, "config", None) or {}
        return config.get("presence_sources") or {}

    def _rooms(self) -> Tuple[str, ...]:
        rooms: List[str] = []
        for rule in self._rules.values():
            rooms.extend(self._rooms_of(rule))
        return tuple(dict.fromkeys(rooms))

    @staticmethod
    def _rooms_of(rule: Rule) -> Tuple[str, ...]:
        rooms: List[str] = []
        if rule.room:
            rooms.append(rule.room)
        if rule.trigger.room:
            rooms.append(rule.trigger.room)
        for condition in _flatten(rule.conditions) + _flatten(rule.off_conditions):
            rooms.extend(condition.rooms())
        return tuple(dict.fromkeys(rooms))

    # -------------------------------------------------------------------- log

    def _record(self, firing: Firing) -> Firing:
        self._log.append(firing)
        if len(self._log) > self._log_limit:
            del self._log[: len(self._log) - self._log_limit]
        return firing

    def firings(self, *, outcome: Optional[str] = None) -> Tuple[Firing, ...]:
        """Everything the engine has done, oldest first."""
        if outcome is None:
            return tuple(self._log)
        return tuple(f for f in self._log if f.outcome == outcome)

    def commands_to(self, target: str) -> Tuple[Firing, ...]:
        return tuple(f for f in self._log if f.target == target and f.outcome != "held")

    def explain(self) -> List[str]:
        """The whole rule set in plain language, for the app."""
        return [f"{rule.name}: {rule.explain()}" for rule in self._rules.values()]

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<RuleEngine rules={len(self._rules)} fired={len(self._log)}>"
