"""Thermal modelling and closed-loop air-conditioner control.

WHAT THIS MODULE IS FOR
-----------------------
Two jobs that look unrelated and are not:

1. **Know the room.** A per-room first-order thermal model, fitted by linear
   regression on what the sensors actually reported -- degrees cooled per
   compressor-minute, and a warm-up rate against outdoor temperature. That is
   what lets the hub answer the only question a customer ever asks about
   pre-cooling: *"to reach 25 C by 22:00, start at 21:34."* A number that came
   from a datasheet would be wrong for the room, the unit, the insulation and
   the afternoon; a number fitted from this house's own data is right for all
   four and gets righter every week.

2. **Know whether the AC heard.** IR is one-way. There is no acknowledgement in
   any consumer AC protocol -- Coolix, Daikin, Panasonic, none of them -- so the
   blaster transmits thirty milliseconds of modulated 38 kHz and learns nothing.
   ``sim/scenarios/ac_ir_command_lost.yaml`` is the failure written down: a
   wardrobe door in the line of sight, a valid "power off" that vanishes, an AC
   left cooling an empty room all afternoon, and *not one entity anywhere in the
   house reporting a problem*. The blaster's own transmit succeeded. The unit
   was never addressed.

THE CLOSED LOOP
---------------
    **Command out by infrared. Truth in by power measurement.**

A current transformer around the AC circuit does not care about line of sight.
An AC that is off draws nothing; an AC that is on draws at least its standby,
and its compressor draws over a kilowatt. So the loop is:

* send the frame,
* wait :data:`DEFAULT_VERIFY_DELAY_S` (15 s) -- long enough for a compressor's
  start delay and short enough that nobody has walked away,
* read the AC circuit power,
* if it does not agree with what was commanded, send it again,
* after :data:`DEFAULT_MAX_ATTEMPTS` (3) failures, tell somebody.

Verification is against an absolute threshold rather than a *change* from the
reading at send time, and the difference matters twice. Commanding "off" a unit
that is already off must succeed immediately rather than retry three times and
alert; and a compressor that happens to cycle on its own thermostat during the
fifteen seconds must not be read as the frame having landed.

An unreadable meter is not a failure and is not a success. It is silence, and
silence beats a wrong number: the check is rescheduled a bounded number of
times and then abandoned with an informational alert saying the hub cannot see
the circuit. Retrying an IR frame forever against a meter that is offline would
be a loop with no exit condition.

WHAT IS DELIBERATELY NOT HERE
-----------------------------
**No body-temperature sensing.** Comfort is computed from air temperature and
humidity as a heat index, plus what the household's own manual overrides say
they like. Inferring skin temperature from a room sensor is a claim the hardware
cannot support, and a comfort system that quietly makes up a number about a
person's body is worse than one that admits it only knows about the air.

**No wall-clock time.** Every instant comes from ``agent.clock``; the fifteen
second verification window is a ``clock.after``. A retry loop that slept would
be untestable and a thermal fit that read ``datetime.now()`` would be a
different fit in June and December.

**No simulator import.** The Coolix packing below is transcribed against the
node's API action, not imported from it -- the hub ships to real hardware.
``tests/test_climate.py`` closes that loop by round-tripping this module's
encoder through the simulator's decoder.
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import (
    Any,
    Deque,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from veyviz_agent.types import Alert, AlertTier, Confidence, Reading

_LOG = logging.getLogger("veyviz.climate")

__all__ = [
    # errors
    "ClimateConfigurationError",
    "TransportUnavailable",
    # constants
    "DEFAULT_VERIFY_DELAY_S",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_TICK_S",
    "DEFAULT_REFIT_EVERY_S",
    "MIN_FIT_SAMPLES",
    "AC_COMMAND_FAILED",
    "AC_FEEDBACK_UNAVAILABLE",
    "COOLIX_WORD_MASK",
    "COOLIX_PREFIX",
    # vocabulary
    "IRProtocol",
    "BRAND_PROTOCOLS",
    "COOLIX_BRANDS",
    "protocol_for_brand",
    "ACCommand",
    "ACConfig",
    # transports
    "Transport",
    "CoolixTransport",
    "LearnedTransport",
    "NativeTransport",
    "transport_for",
    "coolix_words",
    # model
    "ThermalSample",
    "ThermalModel",
    "fit_thermal_model",
    "heat_index_c",
    # loop
    "PendingCommand",
    "ClimateModule",
]


# --------------------------------------------------------------------- errors


class ClimateConfigurationError(ValueError):
    """A climate configuration that cannot work, refused at load time.

    Raised while the :class:`ACConfig` or the module is being built, so an
    install whose AC protocol has no encoder fails on the installer's laptop
    rather than on the first hot night.
    """


class TransportUnavailable(RuntimeError):
    """The path to the AC is not usable right now -- offline node, no client.

    Distinct from "the frame was sent and ignored", which is unobservable and is
    what the power-feedback loop exists to catch. This one the hub *can* see, so
    it does not consume a retry attempt against a link that was never up.
    """


# ------------------------------------------------------------------ constants

#: Seconds between sending a frame and believing the meter about it. A domestic
#: split unit's compressor has a start delay of a few seconds and its inrush
#: settles inside another few; fifteen clears both without leaving a customer
#: watching a remote in their hand wondering whether it worked.
DEFAULT_VERIFY_DELAY_S = 15.0

#: Sends before the hub stops trying and says so. Three is the whole budget:
#: the failure mode is a physical obstruction, and an obstruction that survived
#: three frames forty-five seconds apart is not going to yield to a fourth.
DEFAULT_MAX_ATTEMPTS = 3

#: How many times a verification may come back "meter unreadable" before the
#: hub gives up on knowing. Bounded so an offline meter cannot hold a pending
#: command open forever.
DEFAULT_MAX_UNKNOWN_CHECKS = 3

#: Sampling and housekeeping period. One sample a minute is ample for a first
#: order thermal model whose time constants are tens of minutes.
DEFAULT_TICK_S = 60.0

#: How often the regression is re-run. Refitting every minute would burn CPU to
#: move a coefficient in the fourth decimal place.
DEFAULT_REFIT_EVERY_S = 1800.0

#: Usable intervals required before a fit is offered at all. Below this the
#: coefficients are noise wearing a model's clothes, and :meth:`ClimateModule.model`
#: returns None so callers get silence instead of a confident wrong answer.
MIN_FIT_SAMPLES = 12

#: Longest history the regression looks at. A month-old sample describes a
#: month-old house: different furniture, different curtains, a serviced filter.
DEFAULT_FIT_WINDOW_S = 14.0 * 86400.0

#: Samples held in memory per room. Two days at one a minute.
DEFAULT_MAX_SAMPLES = 2880

#: The hub could not make the AC do what it was told.
AC_COMMAND_FAILED = "ac_command_failed"
#: The hub cannot see the AC circuit, so it cannot know whether it worked.
AC_FEEDBACK_UNAVAILABLE = "ac_feedback_unavailable"

#: Weight on a new manual override when folding it into the learned preference.
#: Deliberately large: a customer reaching for the remote is a strong statement
#: about right now, and a preference that took twenty presses to move would feel
#: like the system arguing with them.
PREFERENCE_ALPHA = 0.3


# ------------------------------------------------------------------ protocols


class IRProtocol(str, Enum):
    """AC infrared protocols the hub knows how to name.

    Naming one is not the same as being able to encode it. Coolix is encodable
    here because ``firmware/packages/presence.yaml`` exposes ``send_ir_coolix``
    and the packing is known; the rest are named so an install survey can record
    what the customer owns, and are served by :class:`LearnedTransport` -- the
    installer points the customer's own handset at the node's receiver and the
    hub replays the timings. That is a better answer than a half-written Daikin
    encoder, because a learned frame is the customer's actual remote and cannot
    be subtly wrong about a bit nobody tested.
    """

    COOLIX = "coolix"
    DAIKIN = "daikin"
    LG = "lg"
    SAMSUNG = "samsung"
    PANASONIC = "panasonic"
    O_GENERAL = "o_general"
    WHIRLPOOL = "whirlpool"
    GREE = "gree"
    #: Raw timings captured from the customer's own remote.
    LEARNED = "learned"
    #: The unit has a WiFi module and a real API; no IR at all.
    NATIVE = "native"


#: Brands whose remotes speak Coolix. This is most of the Indian split-AC market
#: by unit count, which is why Coolix is the one protocol with a shipped encoder.
COOLIX_BRANDS = frozenset(
    {"voltas", "blue star", "bluestar", "carrier", "lloyd", "midea"}
)

#: Brand -> protocol, from the install survey. Anything not here is not a
#: failure: it means :class:`LearnedTransport` and ten seconds with the handset.
BRAND_PROTOCOLS: Dict[str, IRProtocol] = {brand: IRProtocol.COOLIX for brand in COOLIX_BRANDS}
BRAND_PROTOCOLS.update(
    {
        "daikin": IRProtocol.DAIKIN,
        "lg": IRProtocol.LG,
        "samsung": IRProtocol.SAMSUNG,
        "panasonic": IRProtocol.PANASONIC,
        "o general": IRProtocol.O_GENERAL,
        "o_general": IRProtocol.O_GENERAL,
        "ogeneral": IRProtocol.O_GENERAL,
        "whirlpool": IRProtocol.WHIRLPOOL,
        "gree": IRProtocol.GREE,
    }
)


def protocol_for_brand(brand: Optional[str]) -> Optional[IRProtocol]:
    """The IR protocol a brand's remotes use, or None if it is not known.

    Args:
        brand: what the install survey recorded, in any case and spacing.

    Returns:
        The protocol, or ``None``. ``None`` is a real answer and not an error:
        an unknown brand is served by learning its remote.
    """
    if not brand:
        return None
    return BRAND_PROTOCOLS.get(str(brand).strip().lower())


# ------------------------------------------------------------- coolix packing

#: Coolix carries two 24-bit words; an ordinary frame repeats the same word.
COOLIX_WORD_MASK = 0xFFFFFF
#: High byte every Coolix frame carries.
COOLIX_PREFIX = 0xB2

#: Mode field, in the order the receiver's decoder indexes them.
COOLIX_MODES: Tuple[str, ...] = ("cool", "dry", "fan", "heat", "auto")
#: Fan field. Zero means "not stated", so the indices start at one.
COOLIX_FANS: Tuple[str, ...] = ("low", "medium", "high", "auto")

_MODE_INDEX = {mode: index for index, mode in enumerate(COOLIX_MODES)}
_FAN_INDEX = {fan: index + 1 for index, fan in enumerate(COOLIX_FANS)}


def coolix_words(command: "ACCommand") -> Tuple[int, int]:
    """Pack an AC command into the two 24-bit words the API action carries.

    ``firmware/packages/presence.yaml`` exposes exactly one IR action --
    ``send_ir_coolix(code_first: int, code_second: int)`` -- because an ESPHome
    action takes only scalars and the node parses nothing. It does not know what
    "24 degrees" means and must not learn: a node that understood the payload
    would be a second place the protocol is encoded, and it would drift from
    this one the first time either shipped alone.

    So the encoding lives here, in the hub, and it is transcribed rather than
    imported -- ``hub/`` may not import ``sim``. ``test_climate.py`` round-trips
    this function through the simulator's decoder so the transcription cannot
    rot silently.

    Args:
        command: what to tell the unit.

    Returns:
        ``(code_first, code_second)``, the second repeating the first, which is
        what an ordinary Coolix frame does.
    """
    word = COOLIX_PREFIX << 16
    word |= max(0, min(255, int(round(command.setpoint_c))))
    if command.mode in _MODE_INDEX:
        word |= (_MODE_INDEX[command.mode] + 1) << 8
    # Bit 12 says "this frame states the power bit at all"; bit 11 is its value.
    # A frame that omitted the distinction could not express "change the
    # setpoint, leave the power alone" -- which is a thing remotes do.
    word |= 1 << 12
    if command.power:
        word |= 1 << 11
    if command.fan in _FAN_INDEX:
        word |= _FAN_INDEX[command.fan] << 13
    word &= COOLIX_WORD_MASK
    return word, word


# ------------------------------------------------------------------- commands


@dataclass(frozen=True)
class ACCommand:
    """One complete instruction to an air conditioner.

    Every field is always sent, because that is what an AC frame is: power, mode
    and setpoint travel together in one burst and a unit applies all of them or
    none of them. It also makes every command verifiable -- the power bit is
    always present, so the meter can always be asked a yes/no question about
    what should have happened. A "setpoint only" command would be unverifiable
    through a current transformer, and an unverifiable command in a one-way
    protocol is a command the hub cannot honestly claim to have sent.

    Args:
        power: on or off.
        mode: ``cool``, ``dry``, ``fan``, ``heat`` or ``auto``.
        setpoint_c: target temperature in Celsius.
        fan: ``low``, ``medium``, ``high`` or ``auto``.
    """

    power: bool
    mode: str = "cool"
    setpoint_c: float = 24.0
    fan: str = "auto"

    def __post_init__(self) -> None:
        if self.mode not in _MODE_INDEX:
            raise ClimateConfigurationError(
                f"unknown AC mode {self.mode!r}; expected one of {list(COOLIX_MODES)}"
            )
        if self.fan not in _FAN_INDEX:
            raise ClimateConfigurationError(
                f"unknown fan speed {self.fan!r}; expected one of {list(COOLIX_FANS)}"
            )

    def key(self) -> str:
        """Stable lookup key for a table of learned raw timings."""
        if not self.power:
            return "off"
        return f"{self.mode}:{int(round(self.setpoint_c))}:{self.fan}"

    def as_dict(self) -> Dict[str, Any]:
        return {
            "power": self.power,
            "mode": self.mode,
            "setpoint_c": self.setpoint_c,
            "fan": self.fan,
        }

    def describe(self) -> str:
        if not self.power:
            return "off"
        return f"{self.mode} {self.setpoint_c:g} C, fan {self.fan}"


# ----------------------------------------------------------------- transports


class Transport:
    """How a command reaches one air conditioner.

    Three tiers exist and they are ordered by how much the hub knows: a known IR
    protocol, raw timings learned from the customer's own remote, and a native
    WiFi API where the unit has one. Every one of them is still verified against
    the circuit power, including the native one -- a unit that reports itself on
    while drawing nothing is telling the truth about its own intention and
    nothing about its compressor.
    """

    #: Human-readable tier name, for logs and the app.
    name: str = "transport"
    #: True when nothing comes back. Informational: the loop runs regardless.
    one_way: bool = True

    def send(self, agent: Any, command: ACCommand) -> Dict[str, Any]:
        """Transmit ``command``. Returns a description of what went out.

        Raises:
            TransportUnavailable: the link itself is down. Never raised because
                the AC ignored the frame -- that is unobservable, which is the
                entire reason this module exists.
        """
        raise NotImplementedError  # pragma: no cover - abstract

    def describe(self) -> str:
        return self.name


def _client(agent: Any, device: str) -> Any:
    """The API client for one device, or a refusal if it is not usable."""
    clients = getattr(agent, "clients", None) or {}
    client = clients.get(device)
    if client is None:
        raise TransportUnavailable(f"no API client for {device!r}")
    if not getattr(client, "connected", False):
        raise TransportUnavailable(f"{device} is not connected")
    return client


@dataclass(frozen=True)
class CoolixTransport(Transport):
    """Tier one: a known IR protocol, encoded here and blasted by the node.

    Reaches the node through the native API's *action* surface rather than
    through ``agent.command``. That is not a way around the single actuation
    path: ``agent.command`` sends an entity command, and an IR blast is not an
    entity. It has no state to read back -- which is precisely why the firmware
    exposes it as ``api: actions:`` and why this module has a verification loop
    at all. Everything that switches a *load* still goes through
    ``agent.command``; nothing here can switch a relay.
    """

    device: str
    service: str = "send_ir_coolix"
    protocol: IRProtocol = IRProtocol.COOLIX

    name = "coolix"
    one_way = True

    def send(self, agent: Any, command: ACCommand) -> Dict[str, Any]:
        first, second = coolix_words(command)
        _client(agent, self.device).execute_service(
            self.service, code_first=first, code_second=second
        )
        return {
            "transport": self.name,
            "protocol": self.protocol.value,
            "device": self.device,
            "code": f"coolix:0x{first:06X},0x{second:06X}",
        }

    def describe(self) -> str:
        return f"{self.protocol.value} IR via {self.device}"


@dataclass(frozen=True)
class LearnedTransport(Transport):
    """Tier two: raw timings captured from the customer's own remote.

    The universal fallback, and the reason a brand the hub has never heard of is
    not a lost sale. An installer points the handset at the node's receiver,
    presses the four buttons that matter, and the captured timings are replayed
    verbatim. There is no decode step and therefore nothing to get subtly wrong
    about a bit nobody tested.

    ``codes`` is keyed by :meth:`ACCommand.key`. A command with no learned code
    is refused rather than approximated -- replaying the nearest frame would set
    a temperature the customer did not ask for.
    """

    device: str
    codes: Mapping[str, Tuple[int, ...]]
    service: str = "send_ir_raw"

    name = "learned"
    one_way = True

    def send(self, agent: Any, command: ACCommand) -> Dict[str, Any]:
        key = command.key()
        timings = self.codes.get(key)
        if not timings:
            raise TransportUnavailable(
                f"no learned code for {key!r} on {self.device}; the remote was "
                "never taught this command and guessing at one would set a "
                "temperature nobody asked for"
            )
        _client(agent, self.device).execute_service(
            self.service, timings=list(timings)
        )
        return {
            "transport": self.name,
            "device": self.device,
            "code": key,
            "edges": len(timings),
        }

    def describe(self) -> str:
        return f"learned remote via {self.device}"


@dataclass(frozen=True)
class NativeTransport(Transport):
    """Tier three: the unit has its own API, so command its climate entity.

    Goes through ``agent.command`` because here there really is an entity. The
    power-feedback check still runs: a native unit reports what it believes,
    and what it believes is not evidence that its compressor started.
    """

    entity: str

    name = "native"
    one_way = False

    def send(self, agent: Any, command: ACCommand) -> Dict[str, Any]:
        device = self.entity.partition(".")[0]
        _client(agent, device)  # refuse early rather than let the agent drop it
        agent.command(
            self.entity,
            mode=command.mode if command.power else "off",
            target_temperature=float(command.setpoint_c),
            fan_mode=command.fan,
        )
        return {"transport": self.name, "entity": self.entity}

    def describe(self) -> str:
        return f"native API on {self.entity}"


# --------------------------------------------------------------- thermal data


@dataclass(frozen=True)
class ThermalSample:
    """One observation of a room and the machine trying to change it.

    Args:
        at: when it was taken, from the injected clock.
        indoor_c: room air temperature.
        outdoor_c: outdoor air temperature, or None if the site has no outdoor
            sensor. None is carried rather than defaulted, because a guessed
            ambient would be regressed against as though it were measured.
        compressor: 1.0 when the AC circuit is drawing running power, 0.0 when
            it is not. Read off the meter, never off a commanded state -- the
            whole premise of this module is that the commanded state may be a
            fiction.
    """

    at: datetime
    indoor_c: float
    outdoor_c: Optional[float]
    compressor: float


@dataclass(frozen=True)
class ThermalModel:
    """A room's first-order thermal behaviour, fitted from its own history.

    The model is::

        dT/dt = k_gain * (T_outdoor - T_indoor) - cool_rate * duty

    with ``dT/dt`` in degrees per minute. ``cool_rate`` is the headline figure --
    degrees cooled per compressor-minute -- and ``k_gain`` is how fast the room
    leaks back towards outside, which is what makes the answer depend on the
    afternoon rather than on a constant.

    ``k_gain`` is None on a site with no outdoor sensor. Then the fit is
    cooling-only with an intercept absorbing the ambient drift, and
    :meth:`cool_minutes` falls back to the linear answer. That is a weaker model
    and it says so through :attr:`confidence`; it is not a silently different
    model wearing the same name.

    Args:
        room: the room this describes.
        cool_rate: degrees per compressor-minute, positive.
        k_gain: warm-up coefficient per minute per degree of indoor/outdoor
            difference, or None.
        samples: intervals the fit was computed from.
        r_squared: fraction of variance explained. Low means the room is being
            driven by something not in the model -- a window, a kitchen, people.
        fitted_at: when the regression last ran.
    """

    room: str
    cool_rate: float
    k_gain: Optional[float] = None
    samples: int = 0
    r_squared: float = 0.0
    fitted_at: Optional[datetime] = None

    @property
    def confidence(self) -> Confidence:
        """How much a figure derived from this model can be trusted.

        Never :attr:`Confidence.MEASURED`. Everything here is inferred from a
        regression over a fortnight of a house that has people in it, and any
        pre-cool time it produces is displayed as an estimate.
        """
        if self.samples < MIN_FIT_SAMPLES or self.cool_rate <= 0.0:
            return Confidence.UNKNOWN
        return Confidence.ESTIMATED

    def floor_c(self, outdoor_c: Optional[float]) -> Optional[float]:
        """Coldest the room settles at with the compressor running flat out.

        The asymptote of the model, ``T_outdoor - cool_rate / k_gain``. A target
        below it is not merely slow to reach, it is unreachable, and
        :meth:`cool_minutes` returns None rather than a very large number that
        looks like an answer.
        """
        if self.k_gain is None or self.k_gain <= 0.0 or outdoor_c is None:
            return None
        return outdoor_c - (self.cool_rate / self.k_gain)

    def cool_minutes(
        self, from_c: float, to_c: float, outdoor_c: Optional[float] = None
    ) -> Optional[float]:
        """Compressor-minutes to bring the room from ``from_c`` down to ``to_c``.

        Args:
            from_c: temperature now.
            to_c: temperature wanted.
            outdoor_c: outdoor air temperature. Required to use the exponential
                form; without it the answer is the linear approximation, which
                understates the time on a hot day.

        Returns:
            Minutes, 0.0 if the room is already there, or None when the model
            cannot answer -- too few samples, or a target the unit cannot reach
            against this afternoon's heat.
        """
        if self.confidence is Confidence.UNKNOWN:
            return None
        if from_c <= to_c:
            return 0.0
        floor = self.floor_c(outdoor_c)
        if floor is None:
            # No usable warm-up term: the room is treated as a straight line,
            # which is exact when indoor and outdoor are close and optimistic
            # when they are not. Flagged by the model's confidence.
            return (from_c - to_c) / self.cool_rate
        if to_c <= floor:
            return None
        assert self.k_gain is not None and self.k_gain > 0.0
        return math.log((from_c - floor) / (to_c - floor)) / self.k_gain

    def warm_minutes(
        self, from_c: float, to_c: float, outdoor_c: float
    ) -> Optional[float]:
        """Minutes for an unpowered room to drift from ``from_c`` up to ``to_c``.

        The other half of the same equation, and what tells the hub how early is
        too early: a room pre-cooled ninety minutes ahead of an arrival is a room
        that will have warmed back up by the time anybody walks in.
        """
        if self.confidence is Confidence.UNKNOWN or self.k_gain is None:
            return None
        if self.k_gain <= 0.0 or from_c >= to_c:
            return None if from_c > to_c else 0.0
        if to_c >= outdoor_c:
            return None  # it never gets that warm on its own
        return math.log((outdoor_c - from_c) / (outdoor_c - to_c)) / self.k_gain

    def temperature_after(
        self,
        minutes: float,
        start_c: float,
        outdoor_c: Optional[float],
        *,
        cooling: bool,
    ) -> Optional[float]:
        """Where the room ends up after ``minutes``. The model, run forwards."""
        if self.confidence is Confidence.UNKNOWN or minutes < 0.0:
            return None
        if not cooling:
            if self.k_gain is None or outdoor_c is None:
                return None
            decay = math.exp(-self.k_gain * minutes)
            return outdoor_c + (start_c - outdoor_c) * decay
        floor = self.floor_c(outdoor_c)
        if floor is None:
            return start_c - self.cool_rate * minutes
        assert self.k_gain is not None
        decay = math.exp(-self.k_gain * minutes)
        return floor + (start_c - floor) * decay

    def as_dict(self) -> Dict[str, Any]:
        return {
            "room": self.room,
            "cool_rate": self.cool_rate,
            "k_gain": self.k_gain,
            "samples": self.samples,
            "r_squared": self.r_squared,
            "fitted_at": self.fitted_at,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ThermalModel":
        """Rebuild a model the store handed back."""
        fitted = payload.get("fitted_at")
        return cls(
            room=str(payload["room"]),
            cool_rate=float(payload["cool_rate"]),
            k_gain=None if payload.get("k_gain") is None else float(payload["k_gain"]),
            samples=int(payload.get("samples", 0)),
            r_squared=float(payload.get("r_squared", 0.0)),
            fitted_at=fitted if isinstance(fitted, datetime) else None,
        )

    def describe(self) -> str:
        warm = "no outdoor sensor" if self.k_gain is None else f"k={self.k_gain:.4f}/min"
        return (
            f"{self.room}: {self.cool_rate:.3f} C per compressor-minute, {warm}, "
            f"R2={self.r_squared:.2f} over {self.samples} intervals"
        )


# ------------------------------------------------------------------ the fit


def _solve2(
    a11: float, a12: float, a22: float, b1: float, b2: float
) -> Optional[Tuple[float, float]]:
    """Solve a symmetric 2x2 system, or None when it is degenerate.

    Degenerate means the two effects are not separable from this data -- for
    instance every sample was taken with the compressor running, so nothing
    distinguishes "the AC cools well" from "the room does not warm". Returning
    None is the honest answer; inverting a near-singular matrix would return
    enormous coefficients that fit the noise perfectly.
    """
    determinant = a11 * a22 - a12 * a12
    scale = max(abs(a11 * a22), abs(a12 * a12), 1e-12)
    if abs(determinant) <= 1e-9 * scale:
        return None
    return (
        (b1 * a22 - b2 * a12) / determinant,
        (a11 * b2 - a12 * b1) / determinant,
    )


def fit_thermal_model(
    room: str,
    samples: Sequence[ThermalSample],
    *,
    min_samples: int = MIN_FIT_SAMPLES,
    max_gap_s: float = 4.0 * DEFAULT_TICK_S,
    fitted_at: Optional[datetime] = None,
) -> Optional[ThermalModel]:
    """Least-squares fit of the first-order model to observed data.

    Consecutive samples give an observed rate of change; that rate is regressed
    on the two things that could have caused it -- the indoor/outdoor difference
    and whether the compressor was running. Intervals with a gap far from the
    sampling period are dropped: a two-hour hole between samples is a hub that
    was rebooting, not a two-hour observation.

    Args:
        room: room the samples came from.
        samples: chronological observations.
        min_samples: usable intervals required before a fit is offered.
        max_gap_s: longest interval still treated as continuous observation.
        fitted_at: timestamp to stamp the model with, from the injected clock.

    Returns:
        A :class:`ThermalModel`, or None when the data cannot support one --
        too few intervals, no compressor-off data to contrast against, a
        singular system, or a fit that came out claiming the AC warms the room.
    """
    rows: List[Tuple[Optional[float], float, float]] = []
    for previous, current in zip(samples, samples[1:]):
        dt_min = (current.at - previous.at).total_seconds() / 60.0
        if dt_min <= 0.0 or dt_min * 60.0 > max_gap_s:
            continue
        rate = (current.indoor_c - previous.indoor_c) / dt_min
        # Duty over the interval, from its endpoints. The compressor flag is
        # read off the meter each sample, so the mean is what the circuit did.
        duty = 0.5 * (previous.compressor + current.compressor)
        if previous.outdoor_c is None or current.outdoor_c is None:
            difference: Optional[float] = None
        else:
            difference = 0.5 * (
                (previous.outdoor_c - previous.indoor_c)
                + (current.outdoor_c - current.indoor_c)
            )
        rows.append((difference, duty, rate))

    if len(rows) < min_samples:
        return None
    if not any(duty > 0.0 for _d, duty, _r in rows):
        return None  # nothing to attribute cooling to
    if not any(duty < 1.0 for _d, duty, _r in rows):
        return None  # nothing to attribute warming to

    with_outdoor = all(difference is not None for difference, _u, _r in rows)
    if with_outdoor:
        # y = k*d - c*u, no intercept: at d = 0 with the compressor off the room
        # is by definition not changing, and an intercept would let the fit
        # invent a drift that the physics has no term for.
        s_dd = sum(d * d for d, _u, _r in rows)  # type: ignore[misc]
        s_du = sum(d * u for d, u, _r in rows)  # type: ignore[operator]
        s_uu = sum(u * u for _d, u, _r in rows)
        s_dy = sum(d * r for d, _u, r in rows)  # type: ignore[operator]
        s_uy = sum(u * r for _d, u, r in rows)
        solved = _solve2(s_dd, s_du, s_uu, s_dy, s_uy)
        if solved is None:
            return None
        k_gain, cool_coefficient = solved
        cool_rate = -cool_coefficient
        if k_gain <= 0.0 or cool_rate <= 0.0:
            # A negative warm-up coefficient means the fit decided the room
            # cools itself towards a hotter outside. That is not a thermal
            # model, it is noise, and shipping it would produce pre-cool times
            # that get worse as it gets hotter.
            return None

        def predict(row: Tuple[Optional[float], float, float]) -> float:
            difference, duty, _rate = row
            return k_gain * float(difference or 0.0) - cool_rate * duty

    else:
        # No outdoor sensor. Cooling only, with an intercept standing in for
        # whatever the ambient was doing. Honest but weaker, and the model
        # carries k_gain = None so callers can see which one they have.
        n = float(len(rows))
        s_u = sum(u for _d, u, _r in rows)
        s_uu = sum(u * u for _d, u, _r in rows)
        s_y = sum(r for _d, _u, r in rows)
        s_uy = sum(u * r for _d, u, r in rows)
        solved = _solve2(n, s_u, s_uu, s_y, s_uy)
        if solved is None:
            return None
        intercept, cool_coefficient = solved
        k_gain = None  # type: ignore[assignment]
        cool_rate = -cool_coefficient
        if cool_rate <= 0.0:
            return None

        def predict(row: Tuple[Optional[float], float, float]) -> float:
            _difference, duty, _rate = row
            return intercept + cool_coefficient * duty

    mean_rate = sum(r for _d, _u, r in rows) / len(rows)
    ss_total = sum((r - mean_rate) ** 2 for _d, _u, r in rows)
    ss_residual = sum((row[2] - predict(row)) ** 2 for row in rows)
    r_squared = 1.0 - (ss_residual / ss_total) if ss_total > 0.0 else 0.0

    return ThermalModel(
        room=room,
        cool_rate=cool_rate,
        k_gain=k_gain,
        samples=len(rows),
        r_squared=r_squared,
        fitted_at=fitted_at,
    )


# ------------------------------------------------------------------- comfort


def heat_index_c(temp_c: float, humidity_pct: float) -> float:
    """Apparent temperature from air temperature and relative humidity.

    The NWS Rothfusz regression, in Celsius in and Celsius out. Kerala's
    humidity runs 60-92%, and at 32 C the difference between 60% and 90% RH is
    about six apparent degrees -- so a comfort system that looked only at the
    dry-bulb temperature would be wrong about the thing the customer is actually
    feeling for most of the year.

    This is a property of the air, not of a person. There is no body-temperature
    term here and there is not going to be one.
    """
    t_f = temp_c * 9.0 / 5.0 + 32.0
    rh = max(0.0, min(100.0, humidity_pct))

    # Steadman's simple form. Below ~80 F the full regression is not valid, and
    # the NWS uses this average as the answer instead.
    simple = 0.5 * (t_f + 61.0 + ((t_f - 68.0) * 1.2) + (rh * 0.094))
    if (simple + t_f) / 2.0 < 80.0:
        return (simple - 32.0) * 5.0 / 9.0

    hi = (
        -42.379
        + 2.04901523 * t_f
        + 10.14333127 * rh
        - 0.22475541 * t_f * rh
        - 0.00683783 * t_f * t_f
        - 0.05481717 * rh * rh
        + 0.00122874 * t_f * t_f * rh
        + 0.00085282 * t_f * rh * rh
        - 0.00000199 * t_f * t_f * rh * rh
    )
    if rh < 13.0 and 80.0 <= t_f <= 112.0:
        hi -= ((13.0 - rh) / 4.0) * math.sqrt((17.0 - abs(t_f - 95.0)) / 17.0)
    elif rh > 85.0 and 80.0 <= t_f <= 87.0:
        hi += ((rh - 85.0) / 10.0) * ((87.0 - t_f) / 5.0)
    return (hi - 32.0) * 5.0 / 9.0


@dataclass
class _Preference:
    """What the household's own remote presses say they like.

    Learned from manual overrides only. A setpoint the hub chose is not evidence
    about anything except the hub, so folding its own commands back in would be
    a system slowly agreeing with itself.
    """

    setpoint_c: Optional[float] = None
    heat_index_c: Optional[float] = None
    samples: int = 0

    def observe(self, setpoint_c: float, heat_index: Optional[float]) -> None:
        if self.setpoint_c is None:
            self.setpoint_c = setpoint_c
        else:
            self.setpoint_c += PREFERENCE_ALPHA * (setpoint_c - self.setpoint_c)
        if heat_index is not None:
            if self.heat_index_c is None:
                self.heat_index_c = heat_index
            else:
                self.heat_index_c += PREFERENCE_ALPHA * (heat_index - self.heat_index_c)
        self.samples += 1

    def as_dict(self) -> Dict[str, Any]:
        return {
            "setpoint_c": self.setpoint_c,
            "heat_index_c": self.heat_index_c,
            "samples": self.samples,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "_Preference":
        return cls(
            setpoint_c=(
                None if payload.get("setpoint_c") is None else float(payload["setpoint_c"])
            ),
            heat_index_c=(
                None
                if payload.get("heat_index_c") is None
                else float(payload["heat_index_c"])
            ),
            samples=int(payload.get("samples", 0)),
        )


# ------------------------------------------------------------------- config


@dataclass(frozen=True)
class ACConfig:
    """One air conditioner, and how the hub can see and reach it.

    Args:
        name: unit id, e.g. ``ac_bed1``.
        room: the room it serves.
        power_entity: ``device.entity`` of the meter watching the AC circuit.
            **Required**, because without it there is no truth channel and the
            hub would be blasting IR into the dark and calling it control.
        blaster_device: the presence node carrying the IR LED.
        protocol: which IR protocol the unit speaks.
        brand: what the install survey recorded. Sets ``protocol`` when the
            protocol was not stated.
        native_entity: a climate entity, for a unit with its own WiFi API.
        learned_codes: raw timings captured from the customer's remote, keyed by
            :meth:`ACCommand.key`.
        indoor_temperature_entity / indoor_humidity_entity: the room's sensors.
        remote_entity: the node's ``ir_last_received`` text sensor. Populated
            only by frames the *receiver* heard, which means the customer's own
            handset -- the node never echoes its own transmissions. That makes
            it a clean manual-override channel and the only place learned
            preference comes from.
        off_max_w: at or below this the circuit is off. Anti-creep filters in
            the metering firmware already force sub-watt noise to exactly zero,
            so this is generous by an order of magnitude and still unambiguous.
        running_w: above this the compressor is running, as opposed to the unit
            idling at standby. Used for the thermal model's duty, not for
            command verification.
        min_setpoint_c / max_setpoint_c: what the hub is allowed to ask for.
        verify_delay_s / max_attempts: the closed loop's timing and budget.
    """

    name: str
    room: str
    power_entity: str
    blaster_device: str = ""
    protocol: IRProtocol = IRProtocol.COOLIX
    brand: Optional[str] = None
    native_entity: Optional[str] = None
    learned_codes: Mapping[str, Tuple[int, ...]] = field(default_factory=dict)
    indoor_temperature_entity: Optional[str] = None
    indoor_humidity_entity: Optional[str] = None
    remote_entity: Optional[str] = None
    off_max_w: float = 20.0
    running_w: float = 400.0
    min_setpoint_c: float = 18.0
    max_setpoint_c: float = 30.0
    default_setpoint_c: float = 24.0
    default_mode: str = "cool"
    default_fan: str = "auto"
    verify_delay_s: float = DEFAULT_VERIFY_DELAY_S
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    max_unknown_checks: int = DEFAULT_MAX_UNKNOWN_CHECKS

    def __post_init__(self) -> None:
        if not self.power_entity:
            raise ClimateConfigurationError(
                f"{self.name}: no power_entity. IR is one-way, so the circuit "
                "meter is the only evidence the hub will ever get that a command "
                "landed. An AC configured without one cannot be controlled, only "
                "shouted at."
            )
        if self.off_max_w >= self.running_w:
            raise ClimateConfigurationError(
                f"{self.name}: off_max_w ({self.off_max_w}) must be below "
                f"running_w ({self.running_w})"
            )
        if self.min_setpoint_c >= self.max_setpoint_c:
            raise ClimateConfigurationError(
                f"{self.name}: min_setpoint_c must be below max_setpoint_c"
            )
        if self.max_attempts < 1:
            raise ClimateConfigurationError(f"{self.name}: max_attempts must be >= 1")

    def clamp(self, setpoint_c: float) -> float:
        return max(self.min_setpoint_c, min(self.max_setpoint_c, setpoint_c))

    @classmethod
    def from_mapping(cls, name: str, spec: Mapping[str, Any]) -> "ACConfig":
        """Build one unit from a site config's ``climate.units`` entry."""
        data = dict(spec or {})
        brand = data.pop("brand", None)
        raw_protocol = data.pop("protocol", None)
        if raw_protocol is not None:
            try:
                protocol = IRProtocol(str(raw_protocol).strip().lower())
            except ValueError:
                raise ClimateConfigurationError(
                    f"{name}: unknown protocol {raw_protocol!r}; known protocols are "
                    f"{sorted(p.value for p in IRProtocol)}"
                ) from None
        else:
            protocol = protocol_for_brand(brand) or IRProtocol.COOLIX
        codes = data.pop("learned_codes", None) or {}
        learned = {str(k): tuple(int(v) for v in vs) for k, vs in codes.items()}
        if learned:
            protocol = IRProtocol.LEARNED
        if data.get("native_entity"):
            protocol = IRProtocol.NATIVE
        known = set(cls.__dataclass_fields__) - {"name", "brand", "protocol", "learned_codes"}
        unknown = set(data) - known
        if unknown:
            raise ClimateConfigurationError(
                f"{name}: unknown climate settings {sorted(unknown)}. The unit's "
                f"key in the config is its name, so it may not be restated here."
            )
        return cls(
            name=name,
            brand=None if brand is None else str(brand),
            protocol=protocol,
            learned_codes=learned,
            **data,
        )


def transport_for(config: ACConfig) -> Transport:
    """Pick the tier this unit is served by, refusing what cannot work.

    Order is deliberate: a native API beats infrared because it is not one-way;
    a learned remote beats a decoded protocol because it is the customer's own
    frames rather than the hub's understanding of them.

    Raises:
        ClimateConfigurationError: the unit speaks a protocol with no shipped
            encoder and no learned codes. Refused at load time with an
            instruction the installer can act on, rather than discovered on the
            first hot night as a unit that never responds.
    """
    if config.native_entity:
        return NativeTransport(entity=config.native_entity)
    if config.learned_codes:
        if not config.blaster_device:
            raise ClimateConfigurationError(
                f"{config.name}: learned codes but no blaster_device to send them from"
            )
        return LearnedTransport(
            device=config.blaster_device, codes=dict(config.learned_codes)
        )
    if not config.blaster_device:
        raise ClimateConfigurationError(
            f"{config.name}: no blaster_device, no native_entity and no learned "
            "codes -- there is no way to reach this unit"
        )
    if config.protocol is IRProtocol.COOLIX:
        return CoolixTransport(device=config.blaster_device)
    raise ClimateConfigurationError(
        f"{config.name}: no encoder ships for {config.protocol.value}. Learn the "
        "customer's own remote at the node's IR receiver and configure "
        "learned_codes -- a replayed frame is the handset itself and cannot be "
        "subtly wrong about a bit nobody tested."
    )


# ------------------------------------------------------------ pending command


@dataclass
class PendingCommand:
    """One command in flight, and the evidence gathered about it.

    Kept until the meter agrees, the attempt budget runs out, or the module
    stops. Its whole purpose is to make "did that work?" a question with an
    answer, in a protocol that was built without one.
    """

    unit: str
    command: ACCommand
    sent_at: datetime
    #: Circuit power at the moment the first frame went out, for the alert text.
    baseline_w: Optional[float] = None
    attempts: int = 0
    unknown_checks: int = 0
    resolved: bool = False
    verified: bool = False
    handle: Any = None
    frames: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def expects_power(self) -> bool:
        """True when a landed frame should leave the circuit drawing current."""
        return self.command.power

    def as_dict(self) -> Dict[str, Any]:
        return {
            "unit": self.unit,
            "command": self.command.as_dict(),
            "sent_at": self.sent_at,
            "baseline_w": self.baseline_w,
            "attempts": self.attempts,
            "resolved": self.resolved,
            "verified": self.verified,
        }


# ---------------------------------------------------------------- the module


def _finite(value: Any) -> Optional[float]:
    """A real number from a device state, or None.

    ``UNAVAILABLE`` raises on ``__float__`` by design, so the ``TypeError``
    branch is the sentinel arriving rather than an unexpected condition. Booleans
    are refused too: ``True`` is not 1 W.
    """
    if value is None or isinstance(value, (bool, str)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


class ClimateModule:
    """Thermal modelling and closed-loop AC control, as an agent module.

    Registered like any other::

        agent.register("climate", ClimateModule.from_config(config))

    Args:
        units: the air conditioners at this site.
        outdoor_temperature_entity: ``device.entity`` of an outdoor air sensor.
            Optional, and its absence is visible in every model it would have
            informed rather than papered over with an assumed ambient.
        tick_s: sampling and housekeeping period.
        refit_every_s: how often the regression re-runs.
        fit_window_s: how much history a fit considers.
        max_samples: samples held in memory per room.
    """

    #: Injected by ``agent.register``.
    agent: Any = None

    def __init__(
        self,
        units: Iterable[ACConfig],
        *,
        outdoor_temperature_entity: Optional[str] = None,
        tick_s: float = DEFAULT_TICK_S,
        refit_every_s: float = DEFAULT_REFIT_EVERY_S,
        fit_window_s: float = DEFAULT_FIT_WINDOW_S,
        max_samples: int = DEFAULT_MAX_SAMPLES,
        min_fit_samples: int = MIN_FIT_SAMPLES,
    ) -> None:
        self.units: Dict[str, ACConfig] = {}
        self.transports: Dict[str, Transport] = {}
        for config in units:
            if config.name in self.units:
                raise ClimateConfigurationError(f"duplicate AC unit {config.name!r}")
            self.units[config.name] = config
            self.transports[config.name] = transport_for(config)

        self.outdoor_temperature_entity = outdoor_temperature_entity
        self.tick_s = float(tick_s)
        self.refit_every_s = float(refit_every_s)
        self.fit_window_s = float(fit_window_s)
        self.max_samples = int(max_samples)
        self.min_fit_samples = int(min_fit_samples)

        self._samples: Dict[str, Deque[ThermalSample]] = {
            config.room: deque(maxlen=self.max_samples) for config in self.units.values()
        }
        self._models: Dict[str, ThermalModel] = {}
        self._preferences: Dict[str, _Preference] = {}
        self._pending: Dict[str, PendingCommand] = {}
        self._precool: Dict[str, Any] = {}
        self._last_remote: Dict[str, str] = {}
        self._tick_handle: Any = None
        self._last_fit: Dict[str, datetime] = {}
        #: Every completed command, for the app and for diagnostics.
        self.history: List[Dict[str, Any]] = []

    # -------------------------------------------------------------- assembly

    @classmethod
    def from_config(cls, config: Mapping[str, Any], **kwargs: Any) -> "ClimateModule":
        """Build from a site config.

        The expected shape, which is the hub's own::

            climate:
              outdoor_temperature_entity: presence_outdoor.temperature
              tick_s: 60
              units:
                ac_bed1:
                  room: bed1
                  power_entity: sw_bed1.meter_power
                  blaster_device: presence_bed1
                  brand: voltas
                  indoor_temperature_entity: presence_bed1.temperature
                  indoor_humidity_entity: presence_bed1.humidity
                  remote_entity: presence_bed1.ir_last_received
        """
        section: Mapping[str, Any] = dict(config.get("climate") or {})
        units = [
            ACConfig.from_mapping(name, spec)
            for name, spec in (section.get("units") or {}).items()
        ]
        if section.get("outdoor_temperature_entity"):
            kwargs.setdefault(
                "outdoor_temperature_entity",
                str(section["outdoor_temperature_entity"]),
            )
        for key in ("tick_s", "refit_every_s", "fit_window_s"):
            if section.get(key) is not None:
                kwargs.setdefault(key, float(section[key]))
        if section.get("max_samples") is not None:
            kwargs.setdefault("max_samples", int(section["max_samples"]))
        return cls(units, **kwargs)

    # ------------------------------------------------------- module protocol

    def start(self) -> None:
        """Load what was learned before the reboot and arm the sampler."""
        if self.agent is None:
            return
        self._restore()
        if self.tick_s > 0.0 and self._tick_handle is None:
            self._tick_handle = self.agent.every(self.tick_s, self.tick, name="climate")
        self.tick()

    def stop(self) -> None:
        """Cancel every timer. Leaves the AC exactly as it is.

        A hub shutting down must not switch an air conditioner: the customer
        did not ask it to, and an AC that turns itself off when the hub restarts
        is a hub the customer will unplug.
        """
        clock = getattr(self.agent, "clock", None)
        if clock is not None:
            if self._tick_handle is not None:
                clock.cancel(self._tick_handle)
            for pending in self._pending.values():
                if pending.handle is not None:
                    clock.cancel(pending.handle)
            for handle in self._precool.values():
                clock.cancel(handle)
        self._tick_handle = None
        self._precool.clear()

    def on_state(self, key: str, value: Any) -> None:
        """A device pushed a new state.

        Three things are interesting here and nothing else is: the AC circuit
        power (which may resolve a command in flight early), the room sensors,
        and a frame the node's *receiver* heard -- which is the customer using
        their own remote, and the only manual override signal the hub gets.
        """
        for config in self.units.values():
            if key == config.power_entity:
                self._on_power(config, _finite(value))
            elif config.remote_entity and key == config.remote_entity:
                self._on_manual_override(config, value)

    def tick(self) -> None:
        """Sample every room, and refit when enough new data has arrived."""
        if self.agent is None:
            return
        now = self._now()
        outdoor = self._number(self.outdoor_temperature_entity)
        for config in self.units.values():
            self._sample(config, now, outdoor)
        for room in list(self._samples):
            last = self._last_fit.get(room)
            due = last is None or (now - last).total_seconds() >= self.refit_every_s
            if due:
                self.refit(room, now=now)

    # ---------------------------------------------------------------- control

    def command(
        self, unit: str, command: ACCommand, *, reason: str = "hub"
    ) -> PendingCommand:
        """Send a command and open the verification loop on it.

        This is the only way anything in this module talks to an air
        conditioner. A command already in flight for the same unit is abandoned
        first: the newest instruction is the one the customer meant, and two
        retry loops arguing about one compressor is how a unit ends up cycling.

        Args:
            unit: the AC's name.
            command: what to tell it.
            reason: recorded in the event log -- ``precool``, ``manual``,
                ``comfort`` -- so a customer asking "why did it come on" gets an
                answer rather than a shrug.

        Returns:
            The :class:`PendingCommand` now being verified.
        """
        config = self._unit(unit)
        previous = self._pending.pop(unit, None)
        if previous is not None and not previous.resolved:
            self._cancel(previous)
            self._close(previous, verified=False, outcome="superseded")

        pending = PendingCommand(
            unit=unit,
            command=command,
            sent_at=self._now(),
            baseline_w=self._power(config),
        )
        self._pending[unit] = pending
        self._transmit(config, pending)
        return pending

    def set_power(self, unit: str, on: bool, *, reason: str = "hub") -> PendingCommand:
        """Turn a unit on at its comfort setpoint, or off.

        The setpoint has to be stated even to turn the unit off, because an AC
        frame carries every field at once -- see :class:`ACCommand`.
        """
        config = self._unit(unit)
        return self.command(
            unit,
            ACCommand(
                power=on,
                mode=config.default_mode,
                setpoint_c=self.comfort_setpoint(unit),
                fan=config.default_fan,
            ),
            reason=reason,
        )

    def pending(self, unit: str) -> Optional[PendingCommand]:
        """The command in flight for this unit, if there is one."""
        pending = self._pending.get(unit)
        return None if pending is None or pending.resolved else pending

    # ------------------------------------------------------------- the loop

    def _transmit(self, config: ACConfig, pending: PendingCommand) -> None:
        """Send one frame and schedule the verification that follows it."""
        transport = self.transports[config.name]
        try:
            frame = transport.send(self.agent, pending.command)
        except TransportUnavailable as exc:
            # The link is down, which is something the hub *can* see. Do not
            # spend a retry on it: retries exist for frames that were genuinely
            # transmitted and genuinely ignored.
            _LOG.warning("%s: cannot reach the unit: %s", config.name, exc)
            self._log_event(
                "climate.transport_unavailable", unit=config.name, detail=str(exc)
            )
            self._close(pending, verified=False, outcome="unreachable")
            self._notify_failure(config, pending, reason=str(exc))
            return

        pending.attempts += 1
        pending.frames.append(frame)
        _LOG.info(
            "%s: sent %s (attempt %d/%d) via %s",
            config.name,
            pending.command.describe(),
            pending.attempts,
            config.max_attempts,
            transport.describe(),
        )
        self._log_event(
            "climate.ir_sent",
            unit=config.name,
            attempt=pending.attempts,
            command=pending.command.as_dict(),
            frame=frame,
        )
        pending.handle = self.agent.clock.after(
            config.verify_delay_s,
            lambda: self._verify(config.name),
            name=f"climate-verify-{config.name}",
        )

    def _verify(self, unit: str) -> None:
        """Fifteen seconds later: does the circuit agree with what we said?"""
        config = self.units.get(unit)
        pending = self._pending.get(unit)
        if config is None or pending is None or pending.resolved:
            return
        pending.handle = None

        power = self._power(config)
        if power is None:
            # The meter is not answering. That is not evidence either way, and
            # inventing a verdict from it would be the exact failure this module
            # is built to avoid. Look again, a bounded number of times.
            pending.unknown_checks += 1
            if pending.unknown_checks <= config.max_unknown_checks:
                pending.handle = self.agent.clock.after(
                    config.verify_delay_s,
                    lambda: self._verify(unit),
                    name=f"climate-verify-{unit}",
                )
                return
            self._close(pending, verified=False, outcome="unverifiable")
            self._notify_unverifiable(config, pending)
            return

        if self._agrees(config, pending, power):
            self._close(pending, verified=True, outcome="verified", power_w=power)
            return

        if pending.attempts < config.max_attempts:
            _LOG.warning(
                "%s: commanded %s, circuit still reads %.1f W -- resending",
                unit,
                pending.command.describe(),
                power,
            )
            self._log_event(
                "climate.ir_lost",
                unit=unit,
                attempt=pending.attempts,
                power_w=power,
                expected="on" if pending.expects_power else "off",
            )
            self._transmit(config, pending)
            return

        self._close(pending, verified=False, outcome="failed", power_w=power)
        self._notify_failure(config, pending, power_w=power)

    @staticmethod
    def _agrees(config: ACConfig, pending: PendingCommand, power_w: float) -> bool:
        """Does the circuit power say the frame landed?

        An absolute threshold, not a delta from the reading at send time. A unit
        commanded off that was already off has nothing to change and must still
        count as success; a compressor that cycled on its own thermostat during
        the window has changed the reading without having heard anything.
        """
        if pending.expects_power:
            return power_w > config.off_max_w
        return power_w <= config.off_max_w

    def _on_power(self, config: ACConfig, power_w: Optional[float]) -> None:
        """A pushed meter reading. May settle a command in flight early.

        Only ever *shortens* the loop: a reading that already agrees with what
        was commanded is proof the frame landed, and waiting out the rest of the
        fifteen seconds to say so would be ceremony.
        """
        if power_w is None:
            return
        pending = self._pending.get(config.name)
        if pending is None or pending.resolved or pending.attempts == 0:
            return
        if self._agrees(config, pending, power_w):
            self._cancel(pending)
            self._close(pending, verified=True, outcome="verified", power_w=power_w)

    def _cancel(self, pending: PendingCommand) -> None:
        clock = getattr(self.agent, "clock", None)
        if clock is not None and pending.handle is not None:
            clock.cancel(pending.handle)
        pending.handle = None

    def _close(
        self,
        pending: PendingCommand,
        *,
        verified: bool,
        outcome: str,
        power_w: Optional[float] = None,
    ) -> None:
        """Retire a pending command, recording what became of it."""
        pending.resolved = True
        pending.verified = verified
        record = pending.as_dict()
        record["outcome"] = outcome
        record["power_w"] = power_w
        self.history.append(record)
        self._log_event(
            "climate.command_resolved",
            unit=pending.unit,
            outcome=outcome,
            attempts=pending.attempts,
            power_w=power_w,
            command=pending.command.as_dict(),
        )

    # ------------------------------------------------------------- notifying

    def _notify_failure(
        self,
        config: ACConfig,
        pending: PendingCommand,
        *,
        power_w: Optional[float] = None,
        reason: Optional[str] = None,
    ) -> None:
        """Three frames sent, nothing changed. Tell somebody.

        The tier depends on which way the command was going, and the asymmetry
        is real money. A unit that would not turn *off* keeps a 1.2 kW
        compressor running in a room nobody is in -- that is roughly nine rupees
        an hour draining away with no upper bound, so it is FINANCIAL. A unit
        that would not turn *on* costs nothing and inconveniences somebody who
        is standing right there and can see it did not work, so it is
        INFORMATIONAL and stays out of the push budget.

        Neither is SAFETY. Nothing here is worth waking a household at 3am, and
        a tier used for comfort faults is a tier nobody reads when it matters.
        """
        stuck_on = not pending.command.power
        tier = AlertTier.FINANCIAL if stuck_on else AlertTier.INFORMATIONAL
        if stuck_on:
            message = (
                f"The {config.room} air conditioner did not respond to "
                f"{pending.attempts} attempts to switch it off and is still "
                f"drawing {power_w:.0f} W. Check nothing is blocking the line of "
                "sight to the indoor unit."
                if power_w is not None
                else (
                    f"The {config.room} air conditioner did not respond to "
                    f"{pending.attempts} attempts to switch it off."
                )
            )
        else:
            message = (
                f"The {config.room} air conditioner did not respond to "
                f"{pending.attempts} attempts to switch it on. Check nothing is "
                "blocking the line of sight to the indoor unit."
            )
        if reason:
            message = f"{message} ({reason})"
        self.agent.raise_alert(
            Alert(
                type=AC_COMMAND_FAILED,
                tier=tier,
                message=message,
                room=config.room,
                detail={
                    "unit": config.name,
                    "attempts": pending.attempts,
                    "commanded": pending.command.as_dict(),
                    "power_w": power_w,
                    "baseline_w": pending.baseline_w,
                    "transport": self.transports[config.name].describe(),
                },
            )
        )

    def _notify_unverifiable(self, config: ACConfig, pending: PendingCommand) -> None:
        """The meter went quiet, so the hub does not know and says exactly that."""
        self.agent.raise_alert(
            Alert(
                type=AC_FEEDBACK_UNAVAILABLE,
                tier=AlertTier.INFORMATIONAL,
                message=(
                    f"The {config.room} air conditioner was commanded "
                    f"{pending.command.describe()}, but the circuit meter is not "
                    "reporting, so the hub cannot confirm it worked."
                ),
                room=config.room,
                detail={
                    "unit": config.name,
                    "power_entity": config.power_entity,
                    "attempts": pending.attempts,
                    "commanded": pending.command.as_dict(),
                },
            )
        )

    # --------------------------------------------------------------- the model

    def model(self, room: str) -> Optional[ThermalModel]:
        """The fitted model for a room, or None if there is not one yet."""
        return self._models.get(room)

    def refit(self, room: str, *, now: Optional[datetime] = None) -> Optional[ThermalModel]:
        """Re-run the regression for one room and keep the result.

        A fit that fails leaves the previous model in place rather than blanking
        it: an older model of this house beats no model, and a fortnight of
        continuous compressor running (which is what makes the system singular)
        is a heatwave, not a reason to forget everything.
        """
        now = now or self._now()
        self._last_fit[room] = now
        samples = self._window(room, now)
        fitted = fit_thermal_model(
            room,
            samples,
            min_samples=self.min_fit_samples,
            max_gap_s=max(4.0 * self.tick_s, 4.0 * DEFAULT_TICK_S),
            fitted_at=now,
        )
        if fitted is None:
            return self._models.get(room)
        self._models[room] = fitted
        _LOG.info("refit %s", fitted.describe())
        store = self._store()
        if store is not None:
            store.put_baseline(f"thermal.{room}", fitted.as_dict(), at=now)
        return fitted

    def _window(self, room: str, now: datetime) -> List[ThermalSample]:
        cutoff = now - timedelta(seconds=self.fit_window_s)
        return [s for s in self._samples.get(room, ()) if s.at >= cutoff]

    def samples(self, room: str) -> Tuple[ThermalSample, ...]:
        """Everything the module has observed about a room, oldest first."""
        return tuple(self._samples.get(room, ()))

    def observe(self, room: str, sample: ThermalSample) -> None:
        """Add one observation. Exposed so history can be replayed into a fit."""
        self._samples.setdefault(room, deque(maxlen=self.max_samples)).append(sample)

    def _sample(
        self, config: ACConfig, now: datetime, outdoor: Optional[float]
    ) -> Optional[ThermalSample]:
        """Take one reading of a room. Records nothing when it cannot read it."""
        indoor = self._number(config.indoor_temperature_entity)
        if indoor is None:
            return None
        power = self._power(config)
        if power is None:
            # No meter reading means the compressor state is a guess, and a
            # guessed duty is the one input that would corrupt the whole fit --
            # it is the variable the cooling coefficient is regressed on.
            return None
        sample = ThermalSample(
            at=now,
            indoor_c=indoor,
            outdoor_c=outdoor,
            compressor=1.0 if power >= config.running_w else 0.0,
        )
        self.observe(config.room, sample)
        store = self._store()
        if store is not None:
            store.record("climate.indoor_c", indoor, now, room=config.room)
            store.record("climate.ac_power_w", power, now, unit=config.name)
            if outdoor is not None:
                store.record("climate.outdoor_c", outdoor, now)
        return sample

    # ------------------------------------------------------------- pre-cool

    def precool_start(
        self,
        unit: str,
        target_c: float,
        deadline: datetime,
        *,
        now: Optional[datetime] = None,
    ) -> Optional[datetime]:
        """When to start so the room is at ``target_c`` by ``deadline``.

        This is the question the module exists to answer: *to reach 25 C by
        22:00, start at 21:34.*

        Args:
            unit: the AC.
            target_c: temperature wanted at the deadline.
            deadline: when it is wanted, from the injected clock's timeline.
            now: override for the current time; defaults to the clock.

        Returns:
            The start time. ``now`` when the room needs longer than there is
            left -- start immediately and get as close as possible, which is
            what a person would do. ``None`` when the hub does not know: no
            fitted model, no room sensor, or a target this unit cannot reach
            against the current outdoor temperature. None is a real answer and
            callers must not turn it into a guess.
        """
        config = self._unit(unit)
        model = self._models.get(config.room)
        if model is None:
            return None
        indoor = self._number(config.indoor_temperature_entity)
        if indoor is None:
            return None
        minutes = model.cool_minutes(
            indoor, target_c, self._number(self.outdoor_temperature_entity)
        )
        if minutes is None:
            return None
        now = now or self._now()
        start = deadline - timedelta(minutes=minutes)
        return max(start, now)

    def precool_plan(
        self, unit: str, target_c: float, deadline: datetime
    ) -> Dict[str, Any]:
        """The pre-cool answer with its provenance attached, for the app.

        Every figure a customer sees is labelled with how much it can be
        trusted, so the start time travels with a :class:`Reading` rather than
        as a bare number somebody could render as fact.
        """
        config = self._unit(unit)
        model = self._models.get(config.room)
        start = self.precool_start(unit, target_c, deadline)
        indoor = self._number(config.indoor_temperature_entity)
        minutes = (
            None if start is None else (deadline - start).total_seconds() / 60.0
        )
        return {
            "unit": unit,
            "room": config.room,
            "target_c": target_c,
            "deadline": deadline,
            "start_at": start,
            "indoor_c": indoor,
            "outdoor_c": self._number(self.outdoor_temperature_entity),
            "minutes": Reading(
                value=minutes,
                confidence=(
                    Confidence.UNKNOWN if minutes is None else Confidence.ESTIMATED
                ),
                unit="min",
            ),
            "model": None if model is None else model.describe(),
        }

    def schedule_precool(
        self, unit: str, target_c: float, deadline: datetime
    ) -> Optional[datetime]:
        """Arrange for the unit to start at the computed time.

        Cancels any pre-cool already scheduled for this unit, so re-planning
        after a fresh fit moves the start rather than adding a second one.

        Returns:
            The start time, or None when the model cannot say.
        """
        config = self._unit(unit)
        start = self.precool_start(unit, target_c, deadline)
        if start is None:
            return None
        handle = self._precool.pop(unit, None)
        if handle is not None:
            self.agent.clock.cancel(handle)
        delay = max(0.0, (start - self._now()).total_seconds())
        setpoint = config.clamp(target_c)

        def _fire() -> None:
            self._precool.pop(unit, None)
            self.command(
                unit,
                ACCommand(
                    power=True,
                    mode=config.default_mode,
                    setpoint_c=setpoint,
                    fan=config.default_fan,
                ),
                reason="precool",
            )

        self._precool[unit] = self.agent.clock.after(
            delay, _fire, name=f"climate-precool-{unit}"
        )
        self._log_event(
            "climate.precool_scheduled",
            unit=unit,
            start_at=start.isoformat(),
            target_c=target_c,
            deadline=deadline.isoformat(),
        )
        return start

    # -------------------------------------------------------------- comfort

    def heat_index(self, room: str) -> Reading:
        """Apparent temperature in a room, or an honest unknown.

        Needs both temperature and humidity. With one of them missing the answer
        is :attr:`Confidence.UNKNOWN` and carries no number -- a heat index
        computed from an assumed humidity is a made-up figure with a
        scientific-sounding name.
        """
        config = self._config_for_room(room)
        if config is None:
            return Reading.unknown(at=self._now())
        temperature = self._number(config.indoor_temperature_entity)
        humidity = self._number(config.indoor_humidity_entity)
        if temperature is None or humidity is None:
            return Reading.unknown(at=self._now())
        return Reading(
            value=heat_index_c(temperature, humidity),
            confidence=Confidence.MEASURED,
            at=self._now(),
            unit="C",
        )

    def preferred_setpoint(self, room: str) -> Reading:
        """What this household's own remote presses say they like.

        Learned from manual overrides only, and always ESTIMATED: it is an
        exponentially weighted average of what somebody chose on other evenings,
        not a measurement of what they want tonight.
        """
        preference = self._preferences.get(room)
        if preference is None or preference.setpoint_c is None:
            return Reading.unknown(at=self._now())
        return Reading(
            value=preference.setpoint_c,
            confidence=Confidence.ESTIMATED,
            at=self._now(),
            unit="C",
        )

    def comfort_setpoint(self, unit: str) -> float:
        """The setpoint to use, given what has been learned and what it feels like.

        Starts from the learned preference (or the configured default), then
        leans on it by up to one degree when the air is more oppressive than the
        conditions that preference was formed in. One degree is the whole
        authority this has: a comfort model that moved a setpoint three degrees
        on its own reasoning would be overriding the customer, and the customer
        has a remote.
        """
        config = self._unit(unit)
        preference = self._preferences.get(config.room)
        setpoint = config.default_setpoint_c
        if preference is not None and preference.setpoint_c is not None:
            setpoint = preference.setpoint_c
        index = self.heat_index(config.room)
        if (
            preference is not None
            and preference.heat_index_c is not None
            and index.known
            and index.value is not None
        ):
            excess = index.value - preference.heat_index_c
            setpoint -= max(-1.0, min(1.0, excess))
        return config.clamp(round(setpoint * 2.0) / 2.0)

    def _on_manual_override(self, config: ACConfig, value: Any) -> None:
        """The node's IR receiver heard a frame, so the customer used the remote.

        The receiver never hears the node's own blaster -- it listens for
        handsets and, per ``ac_ir_command_lost``, reports UNAVAILABLE while the
        hub is transmitting. So anything arriving here is a person, which makes
        it the one clean preference signal in the house.
        """
        if not isinstance(value, str) or not value:
            return
        if self._last_remote.get(config.name) == value:
            return  # a re-publish of the same frame is not a second press
        self._last_remote[config.name] = value
        setpoint = _setpoint_from_coolix(value)
        if setpoint is None:
            return
        index = self.heat_index(config.room)
        preference = self._preferences.setdefault(config.room, _Preference())
        preference.observe(config.clamp(setpoint), index.value if index.known else None)
        _LOG.info(
            "%s: manual override at %.1f C, preference now %.1f C",
            config.name,
            setpoint,
            preference.setpoint_c or setpoint,
        )
        store = self._store()
        if store is not None:
            store.put_baseline(
                f"comfort.{config.room}", preference.as_dict(), at=self._now()
            )
        self._log_event(
            "climate.manual_override",
            unit=config.name,
            setpoint_c=setpoint,
            code=value,
        )

    # -------------------------------------------------------------- plumbing

    def _restore(self) -> None:
        """Reload models and preferences learned before the last restart."""
        store = self._store()
        if store is None:
            return
        for room in self._samples:
            payload = store.get_baseline(f"thermal.{room}")
            if payload:
                try:
                    self._models[room] = ThermalModel.from_dict(payload)
                except (KeyError, TypeError, ValueError):
                    _LOG.warning("discarding unreadable thermal baseline for %s", room)
            comfort = store.get_baseline(f"comfort.{room}")
            if comfort:
                self._preferences[room] = _Preference.from_dict(comfort)

    def _unit(self, unit: str) -> ACConfig:
        try:
            return self.units[unit]
        except KeyError:
            raise ClimateConfigurationError(
                f"no AC unit {unit!r}; configured units are {sorted(self.units)}"
            ) from None

    def _config_for_room(self, room: str) -> Optional[ACConfig]:
        for config in self.units.values():
            if config.room == room:
                return config
        return None

    def _number(self, key: Optional[str]) -> Optional[float]:
        if not key or self.agent is None:
            return None
        return _finite(self.agent.state_of(key))

    def _power(self, config: ACConfig) -> Optional[float]:
        return self._number(config.power_entity)

    def _now(self) -> datetime:
        return self.agent.clock.now

    def _store(self) -> Any:
        return getattr(self.agent, "store", None)

    def _log_event(self, kind: str, **fields: Any) -> None:
        store = self._store()
        if store is None:
            return
        store.log_event(kind, self._now(), **fields)

    def snapshot(self) -> Dict[str, Any]:
        """Everything the app needs to render the climate page."""
        return {
            name: {
                "room": config.room,
                "transport": self.transports[name].describe(),
                "power_w": self._power(config),
                "indoor_c": self._number(config.indoor_temperature_entity),
                "heat_index": self.heat_index(config.room).value,
                "preferred_setpoint_c": self.preferred_setpoint(config.room).value,
                "model": (
                    None
                    if self._models.get(config.room) is None
                    else self._models[config.room].describe()
                ),
                "pending": None if self.pending(name) is None else self.pending(name).as_dict(),  # type: ignore[union-attr]
            }
            for name, config in self.units.items()
        }

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<ClimateModule units={sorted(self.units)} "
            f"models={sorted(self._models)} pending={len(self._pending)}>"
        )


def _setpoint_from_coolix(payload: str) -> Optional[float]:
    """Pull the setpoint out of an ``ir_last_received`` text-sensor value.

    The firmware publishes ``coolix:0xB2BFC0,0xB2BFC0`` -- the format is
    transcribed from the ``on_coolix`` lambda in
    ``firmware/packages/presence.yaml`` rather than paraphrased, because this
    string is the wire. Anything else is another protocol the receiver dumped to
    the log, and it is ignored rather than parsed hopefully.

    A frame that switches the unit *off* carries a setpoint too, and it is not a
    preference: "I am going out" says nothing about what temperature somebody
    likes. Only frames that turn the unit on, or leave its power alone, teach
    anything.
    """
    if not payload.startswith("coolix:"):
        return None
    first = payload[len("coolix:") :].split(",")[0].strip()
    try:
        word = int(first, 16) & COOLIX_WORD_MASK
    except ValueError:
        return None
    states_power = bool(word & (1 << 12))
    if states_power and not word & (1 << 11):
        return None
    setpoint = word & 0xFF
    if setpoint == 0:
        return None
    return float(setpoint)
