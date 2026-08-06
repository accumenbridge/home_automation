"""The room presence node -- ``device_type = "presence"``.

One ESP32-C3 carrying an LD2410 24 GHz radar, a PIR, a BH1750 light sensor, an
AHT20 temperature/humidity sensor and an IR blaster with a receiver next to it.

**This node makes no decisions.**  It has no occupancy state machine, no lux
threshold, no dwell timer and no debounce beyond what the sensors themselves
do.  Every one of those belongs to the hub in Phase 3, and putting a second copy
here would create a second source of truth: the hub would then be reconciling
its own idea of "the room is occupied" against the node's, and the two would
disagree the first time a firmware update shipped without a hub update.  What
this file publishes is what the silicon measured.

The two behaviours that *are* here are properties of the sensors, not policy:

* **The PIR's hold.**  A PIR's output stays asserted for a few seconds after the
  last motion because that is what the chip's retriggerable monostable does.
  It is a hardware time constant, not a dwell timer.
* **The radar's gate thresholds.**  An LD2410 compares each range gate's energy
  against a configured sensitivity *on the module* and reports moving/stationary
  target flags over UART.  The node relays those flags; it does not invent them.
  The raw energies are published alongside, so the hub can disagree.

Two physical facts the scenarios turn on:

* A PIR **cannot see through any partition**, thin or solid.  Infrared does not
  pass plasterboard.  A person sitting perfectly still therefore leaves the PIR
  off entirely, which is the single most common false-negative in a presence
  install and the reason the radar exists at all.
* A 24 GHz radar **can** bleed through a thin partition when the node's
  configured range reaches past it -- the classic "the sensor in bed1 sees my
  neighbour in bed2" commissioning fault.  It happens here for exactly two
  reasons, both deterministic: the partition is thin, and the target's apparent
  range is inside ``mmwave_max_distance_cm``.  Nothing is drawn from an RNG, so
  a bleed-through either happens on every run or on none of them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from sim.devices.base import VirtualDevice
from sim.devices.common import (
    add_binary_sensor,
    add_sensor,
    add_text_sensor,
    resolve_tick_period,
)
from sim.esphome_api import UNAVAILABLE, Entity
from sim.world.occupancy import DEFAULT_PIR_HOLD_S
from sim.util import clamp as _clamp

__all__ = [
    "VirtualPresenceNode",
    "RadarTarget",
    "decode_ir_code",
    "encode_ir_code",
    "coolix_words",
    "coolix_command",
    "coolix_payload",
    "LD2410_MAX_RANGE_CM",
    "LD2410_BLIND_ZONE_CM",
    "BH1750_MAX_LX",
    "RADAR_THROTTLE_S",
]

#: Longest range an LD2410 can be configured for.  Gate 8 sits at 6 m and there
#: is no gate 9, so a house file asking for more is describing hardware that
#: does not exist -- better to say so than to quietly clamp and have a scenario
#: "prove" a 9 m sensor works.
LD2410_MAX_RANGE_CM = 600.0

#: Everything closer than this is inside the module's blind zone: the transmit
#: leakage swamps the return and no target is reported.
LD2410_BLIND_ZONE_CM = 20.0

#: BH1750 full-scale reading.  Above this the ADC has saturated and the number
#: coming out of it is a rail, not a measurement.
BH1750_MAX_LX = 65535.0

#: AHT20 specified operating range.  Outside it the part's own datasheet makes
#: no accuracy claim, so neither do we.
AHT20_TEMPERATURE_RANGE_C: Tuple[float, float] = (-40.0, 85.0)
AHT20_HUMIDITY_RANGE_PCT: Tuple[float, float] = (0.0, 100.0)

#: How long after the last movement the radar still resolves a body into its
#: moving gates.  This is the module's Doppler integration window, not a dwell
#: timer: a body that has stopped keeps being *detected*, it just stops being
#: detected as *moving*.
MOVING_PERSISTENCE_S = 2.0

#: Fraction of return strength lost between the sensor and its configured
#: maximum range.  Free-space loss is far steeper than this in reality; the
#: LD2410's per-gate sensitivity compensation is what flattens it out, and this
#: constant models the compensated result the module actually reports.
RANGE_ROLLOFF = 0.5

#: What one thin partition (plasterboard, a hollow-core door, glazing) does to
#: a 24 GHz return.  Enough to attenuate, nowhere near enough to block -- which
#: is the whole problem.
THIN_PARTITION_ATTENUATION = 0.55

#: Return a stationary body puts into the stationary gates.  Chest movement is
#: a smaller radar cross-section change than a walking body, hence < 1.
STILL_RETURN = 0.85
#: Micro-Doppler from a stationary body that still lands in the moving gates.
STILL_LEAK_TO_MOVING = 0.05
#: Return a moving body puts into the moving gates.
MOVING_RETURN = 1.0
#: A walking body is not a point target; some of it lands in the still gates.
MOVING_LEAK_TO_STILL = 0.12

#: Defaults matching ``firmware/packages/presence.yaml``.
DEFAULT_MAX_DISTANCE_CM = 500.0
DEFAULT_STILL_THRESHOLD = 20.0
DEFAULT_MOVING_THRESHOLD = 30.0

#: Slowest rate at which the five ld2410 *sensors* reach the API.  ESPHome's
#: ld2410 sensor schema ships a default filter chain of
#: ``timeout: {timeout: 1000ms, value: last}`` followed by
#: ``throttle_with_priority: 1000ms``, and ``firmware/packages/presence.yaml``
#: deliberately leaves it in place: distance and energy are telemetry, and
#: unthrottled the module's 10 Hz frame rate would push ten updates a second per
#: sensor at the API for no gain.  The *binary* sensors are a different story --
#: see :meth:`VirtualPresenceNode._publish_radar`.
RADAR_THROTTLE_S = 1.0

#: What an LD2410 reports in a distance field with no target of that kind: a
#: uint16 zero.  Verified in ``components/ld2410/ld2410.cpp`` -- every frame
#: publishes all three distances through ``SAFE_PUBLISH_SENSOR``, which is a
#: plain ``publish_state`` with a duplicate check.  There is no NaN and no
#: missing-state path, so the honest model of the wire is a zero, not silence.
#: The zero is a sentinel and not a measurement: nothing is 0 cm from the
#: module, and 0 cm is inside the blind zone where a real return cannot exist.
LD2410_NO_TARGET_CM = 0.0

#: Coolix carries two 24-bit words.  A normal frame repeats the same word, and
#: the firmware's ``send_ir_coolix`` action takes them as two plain ints.
COOLIX_WORD_MASK = 0xFFFFFF
#: High byte every Coolix frame carries.  Real, and the only real thing in the
#: packing below.
COOLIX_PREFIX = 0xB2

#: Tokens a bare word in an IR code is allowed to mean.
_POWER_WORDS = {
    "on": True,
    "off": False,
    "true": True,
    "false": False,
    "1": True,
    "0": False,
}
_MODE_WORDS = ("cool", "dry", "fan", "heat", "auto")
_SETPOINT_KEYS = ("setpoint", "setpoint_c", "temp", "temperature")


@dataclass(frozen=True)
class RadarTarget:
    """One body the radar has a return from.

    Args:
        room: room the body is physically in -- which is not necessarily the
            room the node is in.
        distance_cm: *apparent* range, i.e. what the module measures.  A body
            behind a partition is measured from the sensor, so its apparent
            range includes the depth of the room the sensor is standing in.
        moving: whether the body is inside the module's Doppler window.
        through_partition: whether this return arrived through a thin wall.
        moving_energy: energy in the moving gates, 0..100.
        still_energy: energy in the stationary gates, 0..100.
    """

    room: str
    distance_cm: float
    moving: bool
    through_partition: bool
    moving_energy: float
    still_energy: float


def decode_ir_code(code: str) -> Dict[str, Any]:
    """Turn a readable Veyviz code string into an AC command dict.

    A SIMULATOR CONVENIENCE, NOT A WIRE FORMAT.  What actually crosses the API
    is a pair of 24-bit Coolix words -- see :func:`coolix_words` and the
    ``send_ir_coolix`` action in ``firmware/packages/presence.yaml`` -- and what
    ``ir_last_received`` publishes is ``coolix:0xB2BFC0,0xB2BFC0``.  This
    readable form exists one level above that, so a scenario reads::

        "power=on;mode=cool;setpoint=24"
        "off"
        "cool 23"

    and a failing run says which setting was lost rather than which bit was.
    The harness converts it to a word pair at the point of transmission; no
    entity and no API action ever carries it.

    Args:
        code: the code string to decode.

    Returns:
        A command dict for :meth:`sim.world.ac.ACUnit.receive_ir`.  Tokens the
        codec does not recognise are dropped rather than guessed at, exactly as
        an AC ignores a frame meant for a different appliance.
    """
    command: Dict[str, Any] = {}
    text = str(code).replace(";", " ").replace(",", " ")
    for token in text.split():
        key, sep, value = token.partition("=")
        key = key.strip().lower()
        value = value.strip()
        if not sep:
            _decode_bare_token(command, key)
            continue
        if key == "power":
            if value.lower() in _POWER_WORDS:
                command["power"] = _POWER_WORDS[value.lower()]
        elif key == "mode":
            if value.lower() in _MODE_WORDS:
                command["mode"] = value.lower()
        elif key in _SETPOINT_KEYS:
            number = _as_float(value)
            if number is not None:
                command["setpoint"] = number
        elif key == "fan":
            command["fan"] = value.lower()
    return command


def _decode_bare_token(command: Dict[str, Any], token: str) -> None:
    if token in _POWER_WORDS:
        command["power"] = _POWER_WORDS[token]
        return
    if token in _MODE_WORDS:
        command["mode"] = token
        return
    number = _as_float(token)
    if number is not None:
        command["setpoint"] = number


def _as_float(text: str) -> Optional[float]:
    try:
        return float(text)
    except ValueError:
        return None


def encode_ir_code(**command: Any) -> str:
    """Build a code string from an AC command -- the inverse of the decoder.

    Given to scenarios and to the harness so nobody has to hand-write the
    format and get it subtly wrong.
    """
    parts: List[str] = []
    if "power" in command and command["power"] is not None:
        parts.append("power=on" if command["power"] else "power=off")
    if command.get("mode"):
        parts.append(f"mode={command['mode']}")
    for key in _SETPOINT_KEYS:
        if command.get(key) is not None:
            parts.append(f"setpoint={float(command[key]):g}")
            break
    if command.get("fan"):
        parts.append(f"fan={command['fan']}")
    return ";".join(parts)


# ---------------------------------------------------------------------------
# Coolix words -- the two integers that actually cross the API
# ---------------------------------------------------------------------------
#
# ``firmware/packages/presence.yaml`` exposes exactly one API action:
#
#     send_ir_coolix(code_first: int, code_second: int)
#
# ESPHome actions accept only bool/int/float/string and arrays of those, and
# the node does no parsing -- it shifts the two words out of an LED and has no
# idea what "24 degrees" means.  That is the surface the hub will program
# against, so it is the surface the simulator exposes.
#
# The *packing* below is a simulator convention and is not the real Coolix bit
# layout.  Writing a genuine Coolix encoder and a genuine Coolix decoder whose
# only job is to cancel each other out would add a hundred lines of bit
# fiddling that no scenario can observe.  What the scenarios need is that the
# API carries two opaque integers -- so a Phase 3 rule cannot accidentally be
# written against a readable payload that the hardware will never see -- and
# that the pair round-trips deterministically.  Both hold here.

_MODE_INDEX = {mode: index for index, mode in enumerate(_MODE_WORDS)}
_INDEX_MODE = {index: mode for mode, index in _MODE_INDEX.items()}
_FAN_WORDS = ("low", "medium", "high", "auto")
_FAN_INDEX = {fan: index + 1 for index, fan in enumerate(_FAN_WORDS)}
_INDEX_FAN = {index: fan for fan, index in _FAN_INDEX.items()}


def coolix_words(command: Optional[Dict[str, Any]] = None, **kwargs: Any) -> Tuple[int, int]:
    """Pack an AC command into the two 24-bit words the API action carries.

    Args:
        command: a command dict, or ``None`` to build one from ``kwargs``.

    Returns:
        ``(code_first, code_second)``.  The second word repeats the first,
        which is what an ordinary Coolix frame does and what the firmware's
        comment on ``send_ir_coolix`` says callers usually pass.
    """
    merged: Dict[str, Any] = dict(command or {})
    merged.update(kwargs)

    word = COOLIX_PREFIX << 16
    setpoint = None
    for key in _SETPOINT_KEYS:
        if merged.get(key) is not None:
            setpoint = int(round(float(merged[key])))
            break
    if setpoint is not None:
        word |= max(0, min(255, setpoint))
    mode = merged.get("mode")
    if mode in _MODE_INDEX:
        word |= (_MODE_INDEX[mode] + 1) << 8
    if merged.get("power") is not None:
        word |= 1 << 12
        if merged["power"]:
            word |= 1 << 11
    fan = merged.get("fan")
    if fan in _FAN_INDEX:
        word |= _FAN_INDEX[fan] << 13
    word &= COOLIX_WORD_MASK
    return word, word


def coolix_command(code_first: int, code_second: int) -> Dict[str, Any]:
    """Unpack a word pair back into an AC command dict.

    The inverse of :func:`coolix_words`.  On real hardware this decode happens
    *inside the air conditioner*, not on the node; it lives here only because
    the virtual :class:`~sim.world.ac.ACUnit` takes a command dict at its
    ingress rather than a bit pattern.  Nothing on the simulated node reads the
    result -- it is handed straight to the AC, exactly as the real node hands
    the bits straight to the LED.
    """
    word = int(code_first) & COOLIX_WORD_MASK
    if int(code_second) & COOLIX_WORD_MASK != word:
        # Two different words is a legal Coolix frame; this codec has no second
        # meaning to give the second word, so it takes the first and says so.
        pass
    command: Dict[str, Any] = {}
    setpoint = word & 0xFF
    if setpoint:
        command["setpoint"] = float(setpoint)
    mode_bits = (word >> 8) & 0x7
    if mode_bits:
        command["mode"] = _INDEX_MODE[mode_bits - 1]
    if word & (1 << 12):
        command["power"] = bool(word & (1 << 11))
    fan_bits = (word >> 13) & 0x7
    if fan_bits in _INDEX_FAN:
        command["fan"] = _INDEX_FAN[fan_bits]
    return command


def coolix_payload(code_first: int, code_second: int) -> str:
    """The exact string the firmware's ``on_coolix`` lambda builds.

    ``snprintf(buf, sizeof(buf), "coolix:0x%06X,0x%06X", x.first, x.second)``
    -- transcribed rather than paraphrased, because this string is what a hub
    rule will match on.
    """
    return (
        f"coolix:0x{int(code_first) & COOLIX_WORD_MASK:06X},"
        f"0x{int(code_second) & COOLIX_WORD_MASK:06X}"
    )


class VirtualPresenceNode(VirtualDevice):
    """Radar + PIR + light + climate sensing for one room, and an IR blaster.

    Entities: ``mmwave_presence``, ``mmwave_moving``, ``mmwave_still``, ``pir``
    (binary_sensor); ``mmwave_moving_distance``, ``mmwave_still_distance``,
    ``mmwave_detection_distance``, ``mmwave_moving_energy``,
    ``mmwave_still_energy``, ``illuminance``, ``temperature``, ``humidity``
    (sensor); ``ir_last_received`` (text_sensor).  API action:
    ``send_ir_coolix(code_first, code_second)``.

    **The radar is an LD2410 and the entity names are its own.**  An earlier
    draft of this file carried ``mmwave_distance`` and ``mmwave_target_count``,
    and neither exists: the LD2410 reports *three* distances and no count at
    all, while ``target_count`` is an LD2450 quantity.  The two modules do not
    expose the same measurements and the firmware picks one (see the header of
    ``firmware/packages/presence.yaml`` for why it is the LD2410 -- the hub's
    rules are written against the still/moving energies, which the LD2450 does
    not have).  ESPHome derives an entity's wire identity from its name, so
    those names are not this simulator's to choose.

    Config keys (from the house YAML ``devices:`` block):
        room: room the node is mounted in.  Required.
        mmwave_max_distance_cm: configured radar reach, 20..600 cm.
        mmwave_min_distance_cm: blind zone; defaults to the module's 20 cm.
        still_threshold: stationary-gate sensitivity, 0..100.
        moving_threshold: moving-gate sensitivity, 0..100.
        bleed_rooms: rooms behind a *thin* partition this node's radar is
            configured to reach into.  Naming a room behind concrete buys
            nothing -- the world model refuses to bleed through it.
        pir_hold_s: PIR retrigger hold; defaults to the part's 5 s.
        tick_period: sampling period; defaults to the world's physics tick.
    """

    device_type = "presence"

    #: All set in :meth:`build_entities`, which runs before the first boot.
    room_name: str
    max_distance_cm: float
    min_distance_cm: float
    still_threshold: float
    moving_threshold: float
    bleed_rooms: List[str]
    pir_hold_s: float

    # ------------------------------------------------------------- entity set

    def build_entities(self) -> None:
        self._read_config()

        # Icons and device classes are the ones the real ld2410 platform applies
        # from its own schema (components/ld2410/binary_sensor.py), not choices
        # made here.  They are written out so the descriptor this device hands
        # the hub matches the compiled firmware field for field, which is what
        # tools/entity_diff.py and the Phase 3 dashboards both read.
        self.presence_entity = self._binary(
            "mmwave_presence", "mmWave Presence", "occupancy", icon="mdi:account"
        )
        self.moving_entity = self._binary(
            "mmwave_moving", "mmWave Moving", "motion", icon="mdi:motion-sensor"
        )
        self.still_entity = self._binary(
            "mmwave_still", "mmWave Still", "occupancy", icon="mdi:motion-sensor"
        )
        # No icon: the PIR is a plain `platform: gpio` binary sensor and the gpio
        # schema supplies none.
        self.pir_entity = self._binary("pir", "PIR", "motion")

        # THREE distances, because the module measures three things. The moving
        # and still ranges are the ranges of the moving and stationary
        # *components* of the return; the detection distance is the module's own
        # resolved target range. Collapsing them would throw away the one number
        # that diagnoses a thin-partition bleed-through -- a neighbour through a
        # wall shows up as a *still* return at a range past the partition, and
        # only the still range says so.
        self.moving_distance_entity = self._distance(
            "mmwave_moving_distance", "mmWave Moving Distance"
        )
        self.still_distance_entity = self._distance(
            "mmwave_still_distance", "mmWave Still Distance"
        )
        self.detection_distance_entity = self._distance(
            "mmwave_detection_distance", "mmWave Detection Distance"
        )
        self.moving_energy_entity = self._sensor(
            "mmwave_moving_energy",
            "mmWave Moving Energy",
            unit_of_measurement="%",
            accuracy_decimals=0,
            icon="mdi:motion-sensor",
        )
        self.still_energy_entity = self._sensor(
            "mmwave_still_energy",
            "mmWave Still Energy",
            unit_of_measurement="%",
            accuracy_decimals=0,
            icon="mdi:flash",
        )
        self.illuminance_entity = self._sensor(
            "illuminance",
            "Illuminance",
            unit_of_measurement="lx",
            device_class="illuminance",
            accuracy_decimals=1,
        )
        self.temperature_entity = self._sensor(
            "temperature",
            "Temperature",
            unit_of_measurement="°C",
            device_class="temperature",
            # One decimal, not two: the sht3xd platform ships
            # accuracy_decimals: 1 and claiming a second place here would be the
            # simulator advertising precision the part is not sold with.
            accuracy_decimals=1,
        )
        self.humidity_entity = self._sensor(
            "humidity",
            "Humidity",
            unit_of_measurement="%",
            device_class="humidity",
            accuracy_decimals=1,
        )
        self.ir_entity = add_text_sensor(
            self.api,
            "ir_last_received",
            "IR Last Received",
            icon="mdi:remote",
            entity_category="diagnostic",
        )

        # Two typed ints, and no protocol argument: the firmware's action is
        # Coolix-specific and an ESPHome action cannot take a dict anyway.
        self.api.register_service("send_ir_coolix", self.send_ir_coolix)

        #: Monotonic time the radar sensors last went out.  ``None`` means
        #: "nothing published yet", which is the state a fresh boot is in.
        self._radar_published_at: Optional[float] = None

        # Set before boot() registers the tick timer.
        self.tick_period = resolve_tick_period(self)

    def _read_config(self) -> None:
        room = self.config.get("room")
        if not room:
            raise ValueError(f"{self.name}: a presence node must state its room")
        self.room_name = str(room)
        # Resolved eagerly: a node mounted in a room that does not exist is a
        # config error, and finding it now beats finding it as a sensor that
        # reports nothing three simulated days in.
        self.world.room(self.room_name)

        self.max_distance_cm = float(
            self.config.get("mmwave_max_distance_cm", DEFAULT_MAX_DISTANCE_CM)
        )
        self.min_distance_cm = float(
            self.config.get("mmwave_min_distance_cm", LD2410_BLIND_ZONE_CM)
        )
        if not 0.0 < self.max_distance_cm <= LD2410_MAX_RANGE_CM:
            raise ValueError(
                f"{self.name}: mmwave_max_distance_cm={self.max_distance_cm} is "
                f"outside 0..{LD2410_MAX_RANGE_CM:.0f} cm -- an LD2410's last "
                "range gate is at 6 m and there is no gate beyond it"
            )
        if self.min_distance_cm >= self.max_distance_cm:
            raise ValueError(
                f"{self.name}: mmwave_min_distance_cm={self.min_distance_cm} is not "
                f"below mmwave_max_distance_cm={self.max_distance_cm}"
            )

        self.still_threshold = float(
            self.config.get("still_threshold", DEFAULT_STILL_THRESHOLD)
        )
        self.moving_threshold = float(
            self.config.get("moving_threshold", DEFAULT_MOVING_THRESHOLD)
        )
        self.bleed_rooms = [str(r) for r in (self.config.get("bleed_rooms") or [])]
        self.pir_hold_s = float(self.config.get("pir_hold_s", DEFAULT_PIR_HOLD_S))

    def _binary(
        self, object_id: str, name: str, device_class: str, **kwargs: Any
    ) -> Entity:
        """Register a binary sensor.

        ``device_class`` is a rendering hint for the dashboard -- it tells Home
        Assistant which icon pair to draw.  It carries no logic and is not a
        claim about the room: ``mmwave_presence`` says "this module has a
        return above its gate threshold", and whether that means somebody lives
        here is the hub's question, asked with several sensors at once.
        """
        return add_binary_sensor(self.api, object_id, name, device_class, **kwargs)

    def _sensor(self, object_id: str, name: str, **kwargs: Any) -> Entity:
        return add_sensor(self.api, object_id, name, **kwargs)

    def _distance(self, object_id: str, name: str) -> Entity:
        """One of the LD2410's three range sensors, with the platform's fields.

        ``accuracy_decimals: 0`` because the module reports whole centimetres
        over UART -- a decimal place would be invented precision -- and
        ``mdi:signal-distance-variant`` because that is ``ICON_SIGNAL``, which
        the ld2410 sensor schema stamps on all three.
        """
        return add_sensor(
            self.api,
            object_id,
            name,
            unit_of_measurement="cm",
            device_class="distance",
            accuracy_decimals=0,
            icon="mdi:signal-distance-variant",
        )

    # ------------------------------------------------------------------ radar

    def radar_targets(self) -> List[RadarTarget]:
        """Every return the module has right now, nearest first.

        Includes returns whose energy is below the configured gate thresholds:
        the module measures them, so they are published.  Deciding whether a
        26 % stationary return from the far side of a partition counts as a
        person is not a decision a range gate can make.
        """
        occupancy = getattr(self.world, "occupancy", None)
        if occupancy is None:
            return []
        here = self.world.room(self.room_name)
        own_depth = float(getattr(here, "depth_cm", 400.0))

        targets: List[RadarTarget] = []
        for other in occupancy.radar_rooms(self.room_name, bleed_rooms=self.bleed_rooms):
            if other == self.room_name:
                offset, through = 0.0, False
            else:
                # A body behind a wall is still measured from the sensor, so its
                # apparent range carries the depth of the room the sensor is in
                # -- which is exactly why bleed-through looks like a far target.
                offset = own_depth
                # ``radar_rooms`` already filtered to what this node can see; a
                # room it could not see without ``through_thin`` is by
                # definition behind a thin partition.
                through = not here.can_radar_see(other, through_thin=False)
            for person in occupancy.people_in(other):
                distance = round(offset + float(person.distance_cm), 1)
                if not self.min_distance_cm <= distance <= self.max_distance_cm:
                    continue
                strength = self._return_strength(distance, through)
                moving = self._moving(person)
                if moving:
                    moving_energy = strength * MOVING_RETURN
                    still_energy = strength * MOVING_LEAK_TO_STILL
                else:
                    moving_energy = strength * STILL_LEAK_TO_MOVING
                    still_energy = strength * STILL_RETURN
                targets.append(
                    RadarTarget(
                        room=other,
                        distance_cm=distance,
                        moving=moving,
                        through_partition=through,
                        # The module reports whole-percent gate energies.
                        moving_energy=float(round(_clamp(moving_energy, 0.0, 100.0))),
                        still_energy=float(round(_clamp(still_energy, 0.0, 100.0))),
                    )
                )
        targets.sort(key=lambda target: target.distance_cm)
        return targets

    def _return_strength(self, distance_cm: float, through_partition: bool) -> float:
        """Gate energy a body at ``distance_cm`` produces, 0..100."""
        reach = _clamp(distance_cm / max(self.max_distance_cm, 1e-9), 0.0, 1.0)
        strength = 100.0 * (1.0 - RANGE_ROLLOFF * reach)
        if through_partition:
            strength *= THIN_PARTITION_ATTENUATION
        return strength

    def _moving(self, person: Any) -> bool:
        """Is this body inside the module's Doppler window?

        A body placed by the house config and never moved since has no motion
        timestamp at all: it was already sitting there when the run started, so
        it is a stationary target, not a moving one.
        """
        last_motion = getattr(person, "last_motion", None)
        if last_motion is None:
            return False
        stationary_since = getattr(person, "stationary_since", None)
        if stationary_since is not None and stationary_since > last_motion:
            # An explicit stop was recorded after the last movement.
            return False
        return (self.clock.now - last_motion).total_seconds() < MOVING_PERSISTENCE_S

    # -------------------------------------------------------------------- PIR

    def pir_asserted(self) -> bool:
        """Would the PIR's output pin be high right now?

        Motion in this room, or in a room on the far side of an *open*
        boundary, within the part's retrigger hold.  Never through a wall: a
        thin partition is opaque to infrared just as a solid one is, and the
        difference between that and the radar is the entire reason both sensors
        are on the board.
        """
        occupancy = getattr(self.world, "occupancy", None)
        if occupancy is None:
            return False
        return bool(occupancy.pir_triggered(self.room_name, hold_s=self.pir_hold_s))

    # --------------------------------------------------------------------- IR

    def send_ir_coolix(self, code_first: int, code_second: int) -> None:
        """Transmit a Coolix frame at the AC serving this node's room.

        This is the node's entire API surface for IR, and it is two integers
        because that is what ``firmware/packages/presence.yaml`` exposes: an
        ESPHome action takes bool/int/float/string only, and the node parses
        nothing.  It does not know what "24 degrees" means and must not learn --
        a node that understood the payload would be a second place where the
        AC's protocol is encoded, and it would drift from the hub's copy the
        first time either shipped alone.

        Returns nothing, and that is the specification rather than an omission.
        An IR blaster is an open-loop transmitter: with a hand, a curtain or a
        wardrobe door in the way the frame is simply not received, and no
        acknowledgement was ever coming back to tell anyone.  A device that
        raised here -- or returned ``False`` -- would hand the hub a success
        signal that the real hardware cannot produce, and Phase 3's
        power-feedback retry loop would be tested against a lie.

        Args:
            code_first: first 24-bit Coolix word.
            code_second: second word.  An ordinary frame repeats the first.
        """
        first = int(code_first) & COOLIX_WORD_MASK
        second = int(code_second) & COOLIX_WORD_MASK
        payload = coolix_payload(first, second)

        unit = self._ac_unit()
        self.log_event(
            "ir.sent",
            protocol="coolix",
            code=payload,
            ac=None if unit is None else unit.name,
        )
        if unit is None:
            # Nothing in this room listens on IR.  Also silent: a blaster does
            # not know whether anything is out there.
            return
        # The decode belongs to the air conditioner and happens here only
        # because the virtual unit's ingress takes a command dict.  See
        # :func:`coolix_command`.
        command = coolix_command(first, second)
        command["protocol"] = "coolix"
        command["code"] = payload
        unit.receive_ir(command)

    def receive_coolix(self, code_first: int, code_second: int) -> None:
        """A Coolix frame arrived at the node's IR *receiver*.

        Published in the firmware's exact format so an installer can point a
        customer's own handset at the node and read back what it sent, without
        a laptop.  The node does not act on it: what a button press should mean
        is a hub question.

        Only Coolix is published, because only ``on_coolix`` is wired to the
        text sensor.  ``dump: all`` puts every other protocol in the log for the
        installer, and nothing at all on the API -- a node that published a
        Samsung frame into a sensor named for Coolix would be lying about what
        it decoded.
        """
        first = int(code_first) & COOLIX_WORD_MASK
        second = int(code_second) & COOLIX_WORD_MASK
        self.ir_entity.publish(coolix_payload(first, second))
        self.log_event("ir.received", protocol="coolix", code=coolix_payload(first, second))

    def _ac_unit(self) -> Any:
        finder = getattr(self.world, "ac_in", None)
        return None if finder is None else finder(self.room_name)

    # ------------------------------------------------------------------ ticks

    def on_boot(self) -> None:
        # A real node publishes its first readings within a second of coming up;
        # leaving every sensor unavailable until the first tick would make a
        # scenario asserting on a fresh boot read a state the hardware never has.
        self._radar_published_at = None
        self._publish_all()

    def on_tick(self, dt: float) -> None:
        self._publish_all()

    def _publish_all(self) -> None:
        self._publish_radar()
        self.pir_entity.publish(self.pir_asserted())
        self._publish_environment()

    def _publish_radar(self) -> None:
        targets = self.radar_targets()
        moving_energy = max((t.moving_energy for t in targets), default=0.0)
        still_energy = max((t.still_energy for t in targets), default=0.0)
        # The module's own gate comparison, done on the module.  Both raw
        # energies go out alongside so the hub can apply its own view.
        moving = moving_energy > self.moving_threshold
        still = still_energy > self.still_threshold
        moving_targets = [t for t in targets if t.moving_energy > self.moving_threshold]
        still_targets = [t for t in targets if t.still_energy > self.still_threshold]
        reported = [t for t in targets if t in moving_targets or t in still_targets]

        # The binary sensors go out on the edge, with no settle and no debounce.
        # The ld2410 platform defaults them to `settle: 1000ms` and the firmware
        # overrides that to `filters: []` on purpose: settle is a dwell timer,
        # the hub owns dwell, and a second of latency baked into the firmware
        # cannot be given back hub-side.  The instantaneous transitions below
        # are therefore correct -- do not "fix" them by adding a settle here.
        self.moving_entity.publish(moving)
        self.still_entity.publish(still)
        self.presence_entity.publish(bool(reported))

        # The five *sensors* keep the platform's filter chain, so they reach the
        # API at 1 Hz at most however fast the module frames.
        now = self.clock.monotonic()
        if (
            self._radar_published_at is not None
            and now - self._radar_published_at < RADAR_THROTTLE_S - 1e-9
        ):
            return
        self._radar_published_at = now

        self.moving_energy_entity.publish(moving_energy)
        self.still_energy_entity.publish(still_energy)
        # A distance field with no target of that kind carries a uint16 zero,
        # not silence: the module puts all three ranges in every frame and the
        # component publishes them verbatim.  0 cm is a sentinel -- it is inside
        # the blind zone, where no return can exist -- and a hub that trended it
        # as a distance would be trending a fiction.  Modelling it as
        # UNAVAILABLE would be tidier and would not be what arrives on the wire.
        self.moving_distance_entity.publish(_range_of(moving_targets))
        self.still_distance_entity.publish(_range_of(still_targets))
        self.detection_distance_entity.publish(_range_of(reported))

    def _publish_environment(self) -> None:
        room = self.world.room(self.room_name)

        lux = float(room.illuminance)
        if lux > BH1750_MAX_LX:
            # Saturated: the number in the register is the top of scale, not a
            # measurement of the light in the room.
            self.illuminance_entity.publish(UNAVAILABLE)
        else:
            self.illuminance_entity.publish(round(max(lux, 0.0), 1))

        self.temperature_entity.publish(
            _in_domain(float(room.temperature), AHT20_TEMPERATURE_RANGE_C, 1)
        )
        self.humidity_entity.publish(
            _in_domain(float(room.humidity), AHT20_HUMIDITY_RANGE_PCT, 1)
        )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<VirtualPresenceNode {self.name} room={self.room_name!r} "
            f"reach={self.max_distance_cm:.0f}cm bleed={self.bleed_rooms}>"
        )


def _range_of(targets: List[RadarTarget]) -> float:
    """Nearest target's range in whole centimetres, or the no-target zero.

    Whole centimetres because the module's range fields are uint16 counts of
    centimetres -- there is no fractional part to report and
    ``accuracy_decimals: 0`` on all three sensors says so.
    """
    if not targets:
        return LD2410_NO_TARGET_CM
    return float(round(targets[0].distance_cm))


def _in_domain(value: float, domain: Tuple[float, float], decimals: int) -> Any:
    """Round a reading, or hand back ``UNAVAILABLE`` if it is off the scale."""
    low, high = domain
    if not low <= value <= high:
        return UNAVAILABLE
    return round(value, decimals)
