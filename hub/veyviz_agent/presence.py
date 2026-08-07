"""Hybrid room occupancy: radar for persistence, PIR for the casting vote.

WHY THIS MODULE EXISTS IN THIS SHAPE
------------------------------------
Two Phase 1 scenarios decide the whole design, and they pull in opposite
directions.

``mmwave_neighbour_bleed_through`` puts a body in bed2. The LD2410 in bed1 is
configured out to 600 cm in a 420 cm room, so 24 GHz passes through the thin
partition and the node reports a confident stationary target at 499 cm for
twenty unbroken minutes. Every number it publishes is correct. The PIR eighty
millimetres away on the same board stays dark for all twenty minutes, because
infrared does not pass through plasterboard, ever, at any range. A hub that
believed the radar would light bed1 every night for somebody who is not in it,
and the customer would not report that as a sensor fault -- they would report it
as the system being haunted.

``person_sits_still_20min`` puts a body in bed1 and has it stop moving. Now the
PIR is dark for the opposite reason: there is nothing for it to see. The radar
is the only sensor that knows the room is occupied, and a hub that believed only
the PIR would drop the lights on somebody who is sitting in the room reading.

So neither sensor may be trusted alone, and the resolution is not a vote, it is
an asymmetry:

    **The PIR gets the casting vote on turning things ON.
    The radar gets the casting vote on keeping them on.**

Infrared cannot cross a wall, so a PIR assertion proves the body is in *this*
room. That is the only evidence allowed to lift a room out of EMPTY --
:meth:`Zone.observe` has exactly one edge out of EMPTY and it is keyed on the
PIR. Radar can then hold that occupancy through a person sitting perfectly
still, which is the thing a PIR cannot do. Since every rule that energises a
load requires at least ``TRANSIENT`` (see ``rules.py``), "PIR must confirm
before any turn-on" falls out of the state machine rather than being a check
somebody has to remember to write. :meth:`PresenceModule.may_turn_on` states it
a second time anyway, because a guarantee worth having is worth asserting twice.

THE FOUR STATES
---------------
``EMPTY -> TRANSIENT -> OCCUPIED -> GRACE -> EMPTY``

``TRANSIENT`` is what stops ``walk_through_no_dwell`` from lighting a bedroom:
crossing bed1 in four seconds raises both sensors, correctly, in the right room,
and still must not switch anything -- the person is gone before a relay could
finish clicking. A dwell timer promotes to ``OCCUPIED``; a transit that ends
first drops straight back to ``EMPTY`` with no grace, because extending a
walk-through is exactly the failure ``GRACE`` must not cause.

``GRACE`` is the other half. A stationary body sits close to the module's gate
threshold and the return can dip below it for a few seconds -- a duvet moves, an
arm changes the cross-section. Dropping to ``EMPTY`` on that dip would put a
reading person in the dark, and they would then wave at the ceiling, which is
the single most recognisable symptom of a badly built presence install. So a
room that loses its evidence falls to ``GRACE`` and stays *usefully occupied*:
:meth:`PresenceModule.is_occupied` and :meth:`may_turn_on` both stay true, and
the rule engine ranks ``GRACE`` above ``TRANSIENT``, so a light that is already
on stays on while a light that is off will not start. Evidence returning inside
the window restores ``OCCUPIED`` without ever having released the load.

PER-ZONE CUTOFF
---------------
``cutoff_cm`` is the room's own depth, from the install survey. A radar return
measured beyond it is behind a wall by construction -- bed1 is 420 cm deep and
the neighbour reads 499 cm -- so it is not evidence about this room. That is a
second, independent guard against the bleed-through: the PIR rule already
refuses it, and the geometry refuses it again. Configure a cutoff on any node
whose configured reach exceeds the room it is mounted in; without one the hub
cannot tell a far target from a neighbour and says so in the docstring rather
than guessing.

TIME
----
Everything is on ``agent.clock``. There is no ``datetime.now()`` here. Dwell and
grace are deadline timers scheduled with ``clock.after``, so a month of virtual
time costs a handful of callbacks rather than a million polls; a slow periodic
tick exists as well, because a device that drops off the network stops pushing
and silence must eventually expire an occupancy rather than freeze it.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from veyviz_agent.types import RoomState

_LOG = logging.getLogger("veyviz.presence")

__all__ = [
    "PresenceConfigurationError",
    "DEFAULT_DWELL_S",
    "DEFAULT_GRACE_S",
    "DEFAULT_TICK_S",
    "NO_TARGET_CM",
    "ZoneConfig",
    "Evidence",
    "Transition",
    "Zone",
    "PresenceModule",
    "presence_sources",
]


# ------------------------------------------------------------------ constants

#: Thirty seconds. ``walk_through_no_dwell`` is a four-second crossing that
#: leaves the room reading occupied for about nine seconds once the PIR's
#: hardware hold has expired, so thirty is comfortably clear of it while still
#: being shorter than anybody's patience for a light coming on.
DEFAULT_DWELL_S = 30.0

#: Two minutes of holding a room that has gone quiet. Long enough to ride out a
#: stationary return dipping below the module's gate threshold; short enough
#: that a genuinely empty room is dark before anybody walks back past the door.
DEFAULT_GRACE_S = 120.0

#: Safety poll. Dwell and grace run on exact deadline timers, so this exists for
#: one case only: a node that drops off the network stops pushing, and the last
#: thing it pushed was "occupied". Nothing would ever expire that without a
#: heartbeat, and a room latched occupied forever is a room whose lights never
#: go off again.
DEFAULT_TICK_S = 30.0

#: What an LD2410 puts in a range field when it has no target of that kind: a
#: uint16 zero, not silence. It is a sentinel and not a measurement -- 0 cm is
#: inside the module's own blind zone, where no return can physically exist --
#: so a zero must never be read as "a target very close to the sensor".
NO_TARGET_CM = 0.0

#: Bounded so a hub that runs for a year does not accumulate a transition log
#: the size of the SD card.
DEFAULT_LOG_LIMIT = 500

#: Object ids published by ``firmware/packages/presence.yaml``. They are the
#: node's own names, derived by ESPHome from the entity ``name:`` -- the hub does
#: not get to choose them, so they are written out rather than constructed.
_ENTITY_DEFAULTS: Dict[str, str] = {
    "pir_entity": "pir",
    "presence_entity": "mmwave_presence",
    "moving_entity": "mmwave_moving",
    "still_entity": "mmwave_still",
    "moving_distance_entity": "mmwave_moving_distance",
    "still_distance_entity": "mmwave_still_distance",
    "detection_distance_entity": "mmwave_detection_distance",
    "moving_energy_entity": "mmwave_moving_energy",
    "still_energy_entity": "mmwave_still_energy",
}

_TRUE_WORDS = frozenset({"on", "true", "yes", "1"})


class PresenceConfigurationError(ValueError):
    """A zone that cannot be commissioned as described.

    Raised while the :class:`ZoneConfig` is built, which is load time. A zone
    with a mistyped key that quietly fell back to a default would be an install
    that looks correct and behaves like a different one.
    """


# ------------------------------------------------------------- state coercion


def _truthy(value: Any) -> bool:
    """Interpret a binary entity state without guessing at an unknown one.

    ``UNAVAILABLE`` from the device API is neither a bool nor a number and lands
    on the final ``False``: a sensor that is not reporting is not reporting
    presence. Deliberately duck-typed, because the hub must not import the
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
    """A numeric reading, or None when the device has nothing to say.

    Never performs arithmetic on the value before deciding: the API's
    ``UNAVAILABLE`` sentinel raises on comparison precisely so that a caller
    which averages it into a total gets an exception instead of a wrong number,
    and this function is the one place the hub is allowed to look at it.
    """
    if value is None or isinstance(value, (bool, str)):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return None if math.isnan(number) else number
    return None


def _clears(energy: Optional[float], gate: float) -> bool:
    """Does a gate energy clear the hub's own threshold?

    A gate of zero means "trust the module's flag", which is the default: the
    LD2410 has already compared each range gate against its configured
    sensitivity and the firmware publishes the raw energies so the hub *can*
    disagree, not so that it must. Where a site does configure a gate, a missing
    energy reading fails it -- the flag alone is not the corroboration that was
    asked for.
    """
    if gate <= 0.0:
        return True
    return energy is not None and energy >= gate


# ---------------------------------------------------------------- zone config


@dataclass(frozen=True)
class ZoneConfig:
    """How one room's presence node is commissioned.

    Args:
        room: the room this zone reports occupancy for.
        device: the presence node's device name, e.g. ``presence_bed1``. Entity
            keys are derived from it as ``device.object_id``.
        dwell_s: how long presence must persist before ``TRANSIENT`` is promoted
            to ``OCCUPIED``. This is the walk-through filter.
        grace_s: how long a room that has lost its evidence stays usefully
            occupied before going dark.
        cutoff_cm: the room's depth from the install survey. A radar return
            measured beyond it is behind a wall and is not evidence about this
            room. ``None`` disables the geometric check -- correct only for a
            node whose configured reach does not leave the room it is in.
        moving_energy_gate: hub-side minimum for the moving gates, 0..100.
            Zero trusts the module's own threshold.
        still_energy_gate: hub-side minimum for the stationary gates, 0..100.
        pir_entity: object id or full key of the PIR. Defaults to the firmware's
            own name; a full ``device.object_id`` may be given for an install
            where the PIR is on a different node from the radar.

    Raises:
        PresenceConfigurationError: on a value that cannot describe a real
            install -- a non-positive dwell, a negative grace, a cutoff at or
            below the module's blind zone.
    """

    room: str
    device: str
    dwell_s: float = DEFAULT_DWELL_S
    grace_s: float = DEFAULT_GRACE_S
    cutoff_cm: Optional[float] = None
    moving_energy_gate: float = 0.0
    still_energy_gate: float = 0.0
    pir_entity: str = ""
    presence_entity: str = ""
    moving_entity: str = ""
    still_entity: str = ""
    moving_distance_entity: str = ""
    still_distance_entity: str = ""
    detection_distance_entity: str = ""
    moving_energy_entity: str = ""
    still_energy_entity: str = ""

    def __post_init__(self) -> None:
        if not self.room:
            raise PresenceConfigurationError("a presence zone must name its room")
        if not self.device:
            raise PresenceConfigurationError(
                f"zone {self.room!r}: no presence node named; the hub reads "
                "occupancy over the device API and has no other source"
            )
        if self.dwell_s <= 0.0:
            raise PresenceConfigurationError(
                f"zone {self.room!r}: dwell_s must be positive -- a zero dwell "
                "promotes a four-second walk-through to a confirmed occupant"
            )
        if self.grace_s < 0.0:
            raise PresenceConfigurationError(
                f"zone {self.room!r}: grace_s cannot be negative"
            )
        if self.cutoff_cm is not None and self.cutoff_cm <= 0.0:
            raise PresenceConfigurationError(
                f"zone {self.room!r}: cutoff_cm={self.cutoff_cm!r} is not a "
                "room depth; use None to disable the geometric check"
            )
        for gate in (self.moving_energy_gate, self.still_energy_gate):
            if not 0.0 <= gate <= 100.0:
                raise PresenceConfigurationError(
                    f"zone {self.room!r}: energy gates are percentages, 0..100"
                )
        for attribute, object_id in _ENTITY_DEFAULTS.items():
            given = getattr(self, attribute) or object_id
            # A bare object id belongs to this zone's node; a dotted one names
            # its own device, so a site can put the PIR on a second board.
            key = given if "." in given else f"{self.device}.{given}"
            object.__setattr__(self, attribute, key)

    # ------------------------------------------------------------ inspection

    def keys(self) -> Tuple[str, ...]:
        """Every entity key this zone reads, for state-update routing."""
        return tuple(
            dict.fromkeys(getattr(self, attribute) for attribute in _ENTITY_DEFAULTS)
        )

    def in_room(self, distance_cm: Optional[float]) -> bool:
        """Is a return at this range a body in *this* room?

        A zero is the module's no-target sentinel and never a target. A missing
        range is accepted only where no cutoff is configured: if the geometry
        matters at all, a target the hub cannot place is a target it must not
        count -- silence beats a wrong number.
        """
        if distance_cm is None:
            return self.cutoff_cm is None
        if distance_cm <= NO_TARGET_CM:
            return False
        return self.cutoff_cm is None or distance_cm <= self.cutoff_cm

    def beyond_cutoff(self, distance_cm: Optional[float]) -> bool:
        """Is this return provably behind the partition? The bleed signature."""
        if self.cutoff_cm is None or distance_cm is None:
            return False
        return distance_cm > self.cutoff_cm

    # --------------------------------------------------------------- loading

    @classmethod
    def from_mapping(
        cls,
        room: str,
        spec: Optional[Mapping[str, Any]] = None,
        *,
        defaults: Optional[Mapping[str, Any]] = None,
    ) -> "ZoneConfig":
        """Build a zone from site configuration.

        Args:
            room: the room name, which is the key in the ``zones:`` mapping.
            spec: that room's settings.
            defaults: settings shared by every zone, from the ``presence:``
                section. Per-room settings win.

        Raises:
            PresenceConfigurationError: on an unrecognised key. A typo'd
                ``cuttoff_cm`` that was silently ignored would leave a node
                bleeding into the room next door with nothing to show for it.
        """
        merged: Dict[str, Any] = {
            key: value
            for key, value in (defaults or {}).items()
            if key not in {"zones", "tick_s"}
        }
        merged.update(dict(spec or {}))
        # ``node`` reads better in YAML next to a device name; it is the same
        # field and is normalised here rather than being a second concept.
        if "node" in merged:
            merged.setdefault("device", merged.pop("node"))
        else:
            merged.pop("node", None)
        # Missing rather than empty would be a TypeError from the constructor;
        # a zone with no node is a configuration error and must say so.
        merged.setdefault("device", "")

        known = {f for f in cls.__dataclass_fields__ if f != "room"}
        unknown = sorted(set(merged) - known)
        if unknown:
            raise PresenceConfigurationError(
                f"zone {room!r}: unknown setting(s) {unknown}; known settings are "
                f"{sorted(known)}"
            )
        return cls(room=str(room), **merged)


def presence_sources(zones: Iterable[ZoneConfig]) -> Dict[str, str]:
    """``device -> room``, the mapping the rule engine routes triggers on.

    Exposed so a site config can be built from the zone list rather than being
    written twice and drifting.
    """
    return {zone.device: zone.room for zone in zones}


# -------------------------------------------------------------------- reading


@dataclass(frozen=True)
class Evidence:
    """What the sensors say about one room at one instant.

    Kept as a value rather than being read inline so a failing install can be
    diagnosed from the log: every field here is a raw device reading or a stated
    consequence of one, and none of it is a decision.
    """

    at: datetime
    #: Infrared, and therefore proof the body is in this room and not next door.
    pir: bool
    moving_in_room: bool
    still_in_room: bool
    #: A return the module reported and the geometry places behind a partition.
    #: The bleed-through signature, counted rather than merely ignored.
    beyond_cutoff: bool
    #: The module's own ``mmwave_presence`` flag, whatever the hub makes of it.
    radar_reported: bool
    moving_distance_cm: Optional[float] = None
    still_distance_cm: Optional[float] = None
    detection_distance_cm: Optional[float] = None
    moving_energy: Optional[float] = None
    still_energy: Optional[float] = None

    @property
    def radar_in_room(self) -> bool:
        """A radar return the hub is willing to place inside this room."""
        return self.moving_in_room or self.still_in_room

    @property
    def holds(self) -> bool:
        """Enough to keep an already-confirmed occupancy alive.

        Either sensor will do here, which is the point of fitting both: the PIR
        covers a moving body the radar has lost, and the radar covers a still
        body the PIR cannot see.
        """
        return self.pir or self.radar_in_room

    @property
    def confirms(self) -> bool:
        """Enough to *start* an occupancy. Only ever the PIR.

        This is a one-line property so that the rule has one place to live and
        one place to be read. Radar cannot appear on the right-hand side.
        """
        return self.pir

    def as_dict(self) -> Dict[str, Any]:
        return {
            "at": self.at,
            "pir": self.pir,
            "moving_in_room": self.moving_in_room,
            "still_in_room": self.still_in_room,
            "beyond_cutoff": self.beyond_cutoff,
            "radar_reported": self.radar_reported,
            "moving_distance_cm": self.moving_distance_cm,
            "still_distance_cm": self.still_distance_cm,
            "detection_distance_cm": self.detection_distance_cm,
            "moving_energy": self.moving_energy,
            "still_energy": self.still_energy,
        }


@dataclass(frozen=True)
class Transition:
    """One room changing state, with the reason in plain language."""

    room: str
    previous: RoomState
    state: RoomState
    at: datetime
    why: str

    def as_dict(self) -> Dict[str, Any]:
        return {
            "room": self.room,
            "previous": self.previous.value,
            "state": self.state.value,
            "at": self.at,
            "why": self.why,
        }

    def __str__(self) -> str:  # pragma: no cover - log formatting
        return (
            f"{self.room}: {self.previous.value} -> {self.state.value} ({self.why})"
        )


# ----------------------------------------------------------------------- zone


class Zone:
    """The occupancy state machine for one room.

    Pure: it is fed :class:`Evidence` and returns :class:`Transition` objects.
    It holds no agent, reads no entity and switches nothing, so the whole policy
    can be tested by handing it a sequence of readings.
    """

    def __init__(self, config: ZoneConfig) -> None:
        self.config = config
        self.state: RoomState = RoomState.EMPTY
        #: When the current state was entered.
        self.changed_at: Optional[datetime] = None
        #: When the room last stopped being EMPTY. This is the dwell origin and
        #: it survives GRACE -- a person whose radar return blinked did not
        #: leave and come back, so their dwell must not restart.
        self.non_empty_since: Optional[datetime] = None
        #: When the room was first confirmed OCCUPIED in this occupancy.
        self.occupied_at: Optional[datetime] = None
        self.grace_since: Optional[datetime] = None
        self.last_pir_at: Optional[datetime] = None
        self.last_radar_at: Optional[datetime] = None
        #: A PIR in this room has confirmed a body since it stopped being empty.
        #: Redundant with ``state is not EMPTY`` by construction, and kept
        #: anyway: it is the invariant the whole module exists to hold, and a
        #: future edit that let radar promote a room would break it visibly.
        self.pir_confirmed: bool = False
        #: Diagnostics an installer can read off the app. A node with a high
        #: bleed count is aimed into the room next door and wants its reach
        #: reduced -- which is a commissioning fix, not a tuning knob.
        self.radar_only_rejections: int = 0
        self.bleed_rejections: int = 0

    # ------------------------------------------------------------ properties

    @property
    def room(self) -> str:
        return self.config.room

    @property
    def occupied(self) -> bool:
        """Settled occupancy, including the grace window.

        ``GRACE`` counts: the whole reason it exists is that a load which is on
        must not drop while the hub is still holding somebody.
        """
        return self.state in (RoomState.OCCUPIED, RoomState.GRACE)

    @property
    def may_turn_on(self) -> bool:
        """May a load be energised for this room right now?

        False in ``EMPTY``, and false without a PIR confirmation. The second
        clause cannot currently be reached with the first satisfied, which is
        the guarantee -- not dead weight.
        """
        return self.state is not RoomState.EMPTY and self.pir_confirmed

    def dwell(self, now: datetime) -> float:
        """Seconds the room has been continuously non-empty."""
        if self.non_empty_since is None:
            return 0.0
        return max(0.0, (now - self.non_empty_since).total_seconds())

    def deadline(self) -> Optional[datetime]:
        """When this zone next changes state on its own, if it does.

        Only ``TRANSIENT`` and ``GRACE`` have one; ``EMPTY`` and ``OCCUPIED``
        wait for a sensor. Returning it rather than polling for it is what keeps
        a month of virtual time cheap.
        """
        if self.state is RoomState.TRANSIENT and self.non_empty_since is not None:
            return self.non_empty_since + timedelta(seconds=self.config.dwell_s)
        if self.state is RoomState.GRACE and self.grace_since is not None:
            return self.grace_since + timedelta(seconds=self.config.grace_s)
        return None

    # ------------------------------------------------------------- machinery

    def observe(self, evidence: Evidence) -> Optional[Transition]:
        """Feed one reading in. Returns the transition it caused, or None."""
        if evidence.pir:
            self.last_pir_at = evidence.at
        if evidence.radar_in_room:
            self.last_radar_at = evidence.at
        if evidence.beyond_cutoff:
            self.bleed_rejections += 1

        decision = self._decide(evidence)
        if decision is None:
            return None
        state, why = decision
        previous = self.state
        self._enter(state, evidence.at)
        return Transition(
            room=self.config.room,
            previous=previous,
            state=state,
            at=evidence.at,
            why=why,
        )

    def _decide(self, ev: Evidence) -> Optional[Tuple[RoomState, str]]:
        """The state machine, and the only place it is written down."""
        if self.state is RoomState.EMPTY:
            if ev.confirms:
                return (
                    RoomState.TRANSIENT,
                    "the PIR confirmed a body in this room",
                )
            if ev.radar_in_room:
                # Radar with no PIR. This is the bleed-through signature and it
                # is refused here, once, for every room -- there is no zone
                # setting and no threshold that lets radar alone occupy a room,
                # because the neighbour's return is stronger and steadier than
                # a genuine still occupant's, not weaker.
                self.radar_only_rejections += 1
            return None

        if self.state is RoomState.TRANSIENT:
            if not ev.holds:
                # Straight to EMPTY with no grace. A grace window on an
                # unconfirmed transit would do exactly what the walk-through
                # scenario forbids: extend a four-second crossing.
                return RoomState.EMPTY, "the transit ended before the dwell timer"
            if self.dwell(ev.at) >= self.config.dwell_s:
                return (
                    RoomState.OCCUPIED,
                    f"present for {self.config.dwell_s:g}s, so not a walk-through",
                )
            return None

        if self.state is RoomState.OCCUPIED:
            if not ev.holds:
                return (
                    RoomState.GRACE,
                    "lost the occupant; holding the room rather than going dark",
                )
            return None

        # GRACE
        if ev.holds:
            return RoomState.OCCUPIED, "the occupant is still there"
        if self.grace_since is not None and (
            (ev.at - self.grace_since).total_seconds() >= self.config.grace_s
        ):
            return RoomState.EMPTY, f"nothing for {self.config.grace_s:g}s"
        return None

    def _enter(self, state: RoomState, at: datetime) -> None:
        self.state = state
        self.changed_at = at
        if state is RoomState.EMPTY:
            self.non_empty_since = None
            self.occupied_at = None
            self.grace_since = None
            # The next occupancy needs its own PIR confirmation. Carrying the
            # old one over would let a radar-only return re-occupy a room that
            # a person had genuinely left.
            self.pir_confirmed = False
            return
        if state is RoomState.GRACE:
            self.grace_since = at
            return
        self.grace_since = None
        if self.non_empty_since is None:
            self.non_empty_since = at
        if state is RoomState.TRANSIENT:
            self.pir_confirmed = True
        elif state is RoomState.OCCUPIED and self.occupied_at is None:
            self.occupied_at = at

    def snapshot(self) -> Dict[str, Any]:
        """Everything the app or a diagnostic dump wants about this zone."""
        return {
            "room": self.config.room,
            "device": self.config.device,
            "state": self.state.value,
            "changed_at": self.changed_at,
            "non_empty_since": self.non_empty_since,
            "occupied_at": self.occupied_at,
            "last_pir_at": self.last_pir_at,
            "last_radar_at": self.last_radar_at,
            "pir_confirmed": self.pir_confirmed,
            "radar_only_rejections": self.radar_only_rejections,
            "bleed_rejections": self.bleed_rejections,
        }

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Zone {self.config.room!r} {self.state.value}>"


# --------------------------------------------------------------------- module


class PresenceModule:
    """Occupancy for the whole house, as an agent module.

    Registered like any other::

        presence = agent.register("presence", PresenceModule.from_config(config))

    The rule engine finds it by duck typing -- it looks for a module with
    ``room_state`` -- so neither module imports the other and either can be
    tested with the other absent.

    Args:
        zones: the commissioned zones.
        tick_s: safety poll period. Dwell and grace run on exact deadline
            timers; this only exists to expire a room whose node has gone
            silent. Zero disables it, which is correct only in a test.
        on_transition: optional callback for every state change, for a module
            that wants transitions without polling.
        log_limit: how many transitions to retain.
    """

    #: Injected by ``agent.register``.
    agent: Any = None

    def __init__(
        self,
        zones: Iterable[ZoneConfig] = (),
        *,
        tick_s: float = DEFAULT_TICK_S,
        on_transition: Optional[Callable[[Transition], None]] = None,
        log_limit: int = DEFAULT_LOG_LIMIT,
    ) -> None:
        self.tick_s = float(tick_s)
        self._zones: Dict[str, Zone] = {}
        self._by_key: Dict[str, List[str]] = {}
        self._on_transition = on_transition
        self._log: List[Transition] = []
        self._log_limit = int(log_limit)
        self._deadlines: Dict[str, Any] = {}
        self._tick_handle: Any = None
        self._running = False
        for config in zones:
            self.add_zone(config)

    # -------------------------------------------------------------- assembly

    @classmethod
    def from_config(
        cls, config: Mapping[str, Any], **kwargs: Any
    ) -> "PresenceModule":
        """Build from a site config.

        The shape, which is the hub's own::

            presence:
              tick_s: 30
              grace_s: 120            # defaults for every zone
              zones:
                bed1: {device: presence_bed1, cutoff_cm: 420}
                living: {device: presence_living}

        A site that has only declared ``presence_sources`` (``device: room``,
        which the rule engine already needs for trigger routing) gets zones
        built from that instead, so a minimal install works without stating the
        same thing twice. Those zones have no cutoff, which is why a node whose
        reach leaves its room must be described in ``presence:`` properly.
        """
        section: Mapping[str, Any] = dict(config.get("presence") or {})
        raw_zones = section.get("zones") or {}
        zones: List[ZoneConfig] = []
        if raw_zones:
            for room, spec in raw_zones.items():
                zones.append(ZoneConfig.from_mapping(room, spec, defaults=section))
        else:
            for device, room in (config.get("presence_sources") or {}).items():
                zones.append(
                    ZoneConfig.from_mapping(
                        room, {"device": device}, defaults=section
                    )
                )
        kwargs.setdefault("tick_s", float(section.get("tick_s", DEFAULT_TICK_S)))
        return cls(zones, **kwargs)

    def add_zone(self, config: ZoneConfig) -> Zone:
        """Commission one room.

        Raises:
            PresenceConfigurationError: if the room already has a zone. Two
                nodes reporting one room would give the house two opinions
                about it, and nothing downstream could reconcile them.
        """
        if config.room in self._zones:
            raise PresenceConfigurationError(
                f"room {config.room!r} already has a presence zone "
                f"({self._zones[config.room].config.device})"
            )
        zone = Zone(config)
        self._zones[config.room] = zone
        for key in config.keys():
            self._by_key.setdefault(key, []).append(config.room)
        return zone

    # ------------------------------------------------------- module protocol

    def start(self) -> None:
        """Take a first reading and arm the safety tick."""
        self._running = True
        if self.agent is None:
            return
        if self.tick_s > 0.0 and self._tick_handle is None:
            self._tick_handle = self.agent.every(
                self.tick_s, self.tick, name="presence"
            )
        # A hub restarting into an occupied house must not decide the house is
        # empty until somebody moves; the first read starts from what the nodes
        # are already publishing.
        self.tick()

    def stop(self) -> None:
        """Cancel every timer. Leaves the zones' state alone for inspection."""
        self._running = False
        clock = getattr(self.agent, "clock", None)
        if clock is not None:
            for handle in self._deadlines.values():
                clock.cancel(handle)
            if self._tick_handle is not None:
                clock.cancel(self._tick_handle)
        self._deadlines.clear()
        self._tick_handle = None

    def on_state(self, key: str, value: Any) -> None:
        """A device pushed a new state. Re-read whichever zone cares."""
        rooms = self._by_key.get(key)
        if not rooms:
            return
        for room in rooms:
            self._evaluate(room, overrides={key: value})

    def tick(self) -> None:
        """Re-evaluate every zone against the current readings."""
        for room in list(self._zones):
            self._evaluate(room)

    # ------------------------------------------------------------ evaluation

    def evidence(
        self, room: str, overrides: Optional[Mapping[str, Any]] = None
    ) -> Evidence:
        """Read one zone's sensors, via the API cache and nothing else.

        Args:
            room: the room to read.
            overrides: a freshly pushed value, used in preference to the cache.
                The API client updates its cache before calling listeners, so
                this is belt and braces for a transport that does not.

        Returns:
            The :class:`Evidence` the state machine will be fed.
        """
        zone = self._zones[room]
        config = zone.config
        read = self._reader(overrides)

        moving_flag = _truthy(read(config.moving_entity))
        still_flag = _truthy(read(config.still_entity))
        moving_energy = _number(read(config.moving_energy_entity))
        still_energy = _number(read(config.still_energy_entity))
        moving_distance = _number(read(config.moving_distance_entity))
        still_distance = _number(read(config.still_distance_entity))

        moving_ok = moving_flag and _clears(moving_energy, config.moving_energy_gate)
        still_ok = still_flag and _clears(still_energy, config.still_energy_gate)

        return Evidence(
            at=self._now(),
            pir=_truthy(read(config.pir_entity)),
            moving_in_room=moving_ok and config.in_room(moving_distance),
            still_in_room=still_ok and config.in_room(still_distance),
            beyond_cutoff=(
                (moving_ok and config.beyond_cutoff(moving_distance))
                or (still_ok and config.beyond_cutoff(still_distance))
            ),
            radar_reported=_truthy(read(config.presence_entity)),
            moving_distance_cm=moving_distance,
            still_distance_cm=still_distance,
            detection_distance_cm=_number(read(config.detection_distance_entity)),
            moving_energy=moving_energy,
            still_energy=still_energy,
        )

    def _reader(
        self, overrides: Optional[Mapping[str, Any]]
    ) -> Callable[[str], Any]:
        """A closure over the API cache. The module's only source of readings.

        There is no fallback for a missing agent: an unregistered module has no
        clock and no devices, and inventing a reading for it would be exactly
        the guess this module exists to refuse.
        """
        agent = self.agent

        def read(key: str) -> Any:
            if overrides is not None and key in overrides:
                return overrides[key]
            return agent.state_of(key)

        return read

    def _evaluate(
        self, room: str, overrides: Optional[Mapping[str, Any]] = None
    ) -> Optional[Transition]:
        """Read a zone, apply the machine, publish and re-arm its deadline."""
        zone = self._zones[room]
        evidence = self.evidence(room, overrides)
        last: Optional[Transition] = None
        # A single reading causes at most one transition today. The loop is
        # bounded rather than absent so that a future state does not silently
        # need two ticks to settle.
        for _ in range(len(RoomState)):
            transition = zone.observe(evidence)
            if transition is None:
                break
            last = transition
            self._publish(transition)
        self._rearm(zone)
        return last

    def _rearm(self, zone: Zone) -> None:
        """Schedule the next dwell or grace expiry for one zone.

        Only reached from :meth:`_evaluate`, which already needs an agent to
        have read anything, so the clock is present by construction.
        """
        clock = self.agent.clock
        handle = self._deadlines.pop(zone.room, None)
        if handle is not None:
            clock.cancel(handle)
        if not self._running:
            return
        deadline = zone.deadline()
        if deadline is None:
            return
        delay = max(0.0, (deadline - self._now()).total_seconds())
        room = zone.room
        self._deadlines[room] = clock.after(
            delay, lambda: self._on_deadline(room), name=f"presence.{room}"
        )

    def _on_deadline(self, room: str) -> None:
        self._deadlines.pop(room, None)
        if self._running:
            self._evaluate(room)

    # -------------------------------------------------------------- fan-out

    def _publish(self, transition: Transition) -> None:
        """Record a transition and tell everything that wants to know."""
        self._log.append(transition)
        if len(self._log) > self._log_limit:
            del self._log[: len(self._log) - self._log_limit]
        _LOG.info("%s", transition)

        store = getattr(self.agent, "store", None)
        logger = getattr(store, "log_event", None)
        if callable(logger):
            logger(
                f"presence.{transition.state.value}",
                transition.at,
                room=transition.room,
                previous=transition.previous.value,
                state=transition.state.value,
                why=transition.why,
            )

        for module in self._note_listeners():
            # A downstream module raising must not take presence tracking down
            # with it: this runs inside a clock callback, and a dead scheduler
            # means a house that never notices anybody again.
            try:
                module.note_presence(transition.room, transition.state)
            except Exception:  # pragma: no cover - defensive
                _LOG.exception(
                    "note_presence failed for %s; presence tracking continues",
                    transition.room,
                )
        if self._on_transition is not None:
            self._on_transition(transition)

    def _note_listeners(self) -> List[Any]:
        """Modules wanting a presence push, found without importing them."""
        modules = getattr(self.agent, "modules", None) or {}
        return [
            module
            for module in modules.values()
            if module is not self and callable(getattr(module, "note_presence", None))
        ]

    def _now(self) -> datetime:
        return self.agent.clock.now

    # ------------------------------------------------------------ read model

    @property
    def rooms(self) -> Tuple[str, ...]:
        return tuple(self._zones)

    def zone(self, room: str) -> Zone:
        """The state machine for one room.

        Raises:
            KeyError: if the room has no presence node.
        """
        return self._zones[room]

    def room_state(self, room: str) -> RoomState:
        """Occupancy for one room. A room with no node reads EMPTY.

        This is the method the rule engine duck-types on. An unknown room is
        EMPTY rather than an error: a house may have rooms with no sensor in
        them, and the honest answer for those is "no evidence of anybody".
        """
        zone = self._zones.get(room)
        return RoomState.EMPTY if zone is None else zone.state

    def occupied_since(self, room: str) -> Optional[datetime]:
        """When the room last stopped being EMPTY, or None.

        The rule engine's dwell is measured from this, so it is deliberately the
        start of ``TRANSIENT`` and not of ``OCCUPIED``: the fan's three-minute
        dwell counts from when the person arrived, not from when the hub
        finished making its mind up. It survives ``GRACE`` for the same reason.
        """
        zone = self._zones.get(room)
        return None if zone is None else zone.non_empty_since

    def confirmed_at(self, room: str) -> Optional[datetime]:
        """When the room was promoted to OCCUPIED in this occupancy."""
        zone = self._zones.get(room)
        return None if zone is None else zone.occupied_at

    def dwell(self, room: str) -> float:
        """Seconds the room has been continuously non-empty.

        Zero for a room with no node, and zero before the module is registered:
        an unregistered module has no clock, and inventing one would be reading
        wall time by the back door.
        """
        zone = self._zones.get(room)
        if zone is None or zone.non_empty_since is None or self.agent is None:
            return 0.0
        return zone.dwell(self._now())

    def is_occupied(self, room: str) -> bool:
        """Settled occupancy, grace included."""
        zone = self._zones.get(room)
        return bool(zone and zone.occupied)

    def may_turn_on(self, room: str) -> bool:
        """May a load be energised for this room?

        The single question every actuating rule should ask. False for a room
        the hub has only ever seen on radar, however strong and however long.
        """
        zone = self._zones.get(room)
        return bool(zone and zone.may_turn_on)

    def occupied_rooms(self) -> Tuple[str, ...]:
        return tuple(room for room, zone in self._zones.items() if zone.occupied)

    def body_count(self) -> int:
        """How many bodies the house can account for.

        A *lower bound*, and stated as one: two people in the same room count
        once, because a PIR and a single-target radar cannot tell them apart.
        ``house_state`` compares this against itself over time -- an increase is
        what matters, not the absolute number.
        """
        return sum(
            1
            for zone in self._zones.values()
            if zone.state is not RoomState.EMPTY
        )

    def last_motion(self, room: str) -> Optional[datetime]:
        """When the PIR last asserted. The routine monitor reads this."""
        zone = self._zones.get(room)
        return None if zone is None else zone.last_pir_at

    def transitions(self, room: Optional[str] = None) -> Tuple[Transition, ...]:
        """Every state change so far, oldest first."""
        if room is None:
            return tuple(self._log)
        return tuple(t for t in self._log if t.room == room)

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        """Whole-house diagnostic dump, for the app and the support line."""
        return {room: zone.snapshot() for room, zone in self._zones.items()}

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        states = ", ".join(
            f"{room}={zone.state.value}" for room, zone in self._zones.items()
        )
        return f"<PresenceModule {states or 'no zones'}>"
