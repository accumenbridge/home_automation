"""Room air: temperature, humidity, light, and the walls between rooms.

The temperature model is the brief's first-order equation::

    dT/dt = -k_cool * compressor_on + k_gain * (T_out - T_in) + g_internal

and it is integrated **analytically**, not with an Euler step.  That matters
more than it looks: the eight-week appliance-baseline scenario runs with a
300-second tick, and an explicit integrator at dt=300 with a two-hour time
constant is not merely inaccurate, it is unstable.  The exponential form makes
a 300 s step give the same trajectory as a 1 s step, so a long scenario and a
short one are describing the same house.

Humidity uses the same first-order shape: infiltration pulls the room towards
outdoor RH, a running compressor pulls it towards the coil's dew point.  Both
terms are linear in RH, so the two collapse into one exponential and stay
exact at any dt.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from sim.world.occupancy import PartitionKind

__all__ = ["Room", "heat_index"]


@dataclass
class Room:
    """One room's air, and what it is connected to.

    Args:
        name: room identifier used everywhere else in the config.
        temperature: current air temperature, deg C.
        humidity: current relative humidity, %.
        adjacent: neighbouring room name -> partition between them.
        k_gain: coupling to outdoor air, 1/s.  ``1/k_gain`` is the room's
            thermal time constant, so 1.2e-4 is a shade over two hours.
        k_cool: cooling authority of the room's AC while its compressor runs,
            deg C per second.
        k_humidity: moisture infiltration constant, 1/s.
        humidity_offset: how far below outdoor RH a sealed room settles.
        depth_cm: distance from the presence node to the far wall.
        window_factor: fraction of outdoor illuminance reaching the room.
        internal_gain: temperature rise rate per watt of dissipated heat,
            deg C per second per watt.
    """

    name: str
    temperature: float = 28.0
    humidity: float = 55.0
    adjacent: Dict[str, PartitionKind] = field(default_factory=dict)
    k_gain: float = 1.2e-4
    k_cool: float = 4.5e-3
    k_humidity: float = 5.0e-5
    humidity_offset: float = 2.0
    depth_cm: float = 400.0
    window_factor: float = 0.014
    internal_gain: float = 5.0e-7
    #: Named apertures, so a scenario can say ``window.open: bed1_window``.
    windows: List[str] = field(default_factory=list)
    doors: List[str] = field(default_factory=list)
    windows_open: bool = False
    doors_open: bool = False
    #: Air-exchange multipliers applied to ``k_gain`` and ``k_humidity``.
    open_window_exchange: float = 8.0
    open_door_exchange: float = 2.5
    _world: Any = field(default=None, repr=False, compare=False)
    _pinned_temperature: Optional[float] = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.adjacent = {
            other: PartitionKind(kind) for other, kind in dict(self.adjacent).items()
        }

    # ------------------------------------------------------------- partitions

    def partition_to(self, other_room: str) -> PartitionKind:
        """Partition between this room and another.

        Anything not declared adjacent is treated as ``SOLID``: two rooms that
        do not share a boundary are, from a sensor's point of view, separated
        by everything in between.
        """
        if other_room == self.name:
            return PartitionKind.OPEN
        return self.adjacent.get(other_room, PartitionKind.SOLID)

    def can_pir_see(self, other_room: str) -> bool:
        """Infrared has no wall penetration at all.

        Only the room itself and anything across an ``OPEN`` boundary -- which
        is not a wall -- is visible.  A ``THIN`` partition stops IR dead.
        """
        return self.partition_to(other_room) is PartitionKind.OPEN

    def can_radar_see(self, other_room: str, *, through_thin: bool = False) -> bool:
        """24 GHz radar visibility into ``other_room``.

        ``through_thin`` is the sensor's configured reach past a partition.
        Bleed-through therefore needs two things to be true at once -- a thin
        partition and a range setting that goes past it -- which is what makes
        it a reproducible commissioning fault rather than bad luck.
        """
        partition = self.partition_to(other_room)
        if partition is PartitionKind.OPEN:
            return True
        if partition is PartitionKind.THIN:
            return bool(through_thin)
        return False

    # ------------------------------------------------------------ ventilation

    @property
    def air_exchange(self) -> float:
        """Multiplier on the infiltration constants for open apertures."""
        multiplier = 1.0
        if self.doors_open:
            multiplier = max(multiplier, self.open_door_exchange)
        if self.windows_open:
            multiplier = max(multiplier, self.open_window_exchange)
        return multiplier

    @property
    def closed(self) -> bool:
        return not (self.windows_open or self.doors_open)

    # -------------------------------------------------------------- readings

    @property
    def illuminance(self) -> float:
        """Illuminance at the presence node, lux.

        Daylight through the window plus whatever lights are actually drawing
        current in this room.  A light on a relay that has lost its supply
        contributes nothing, which is the whole reason this reads the load's
        electrical state rather than the relay's.
        """
        if self._world is None:
            return 0.0
        lux = self._world.weather.outdoor_lux * self.window_factor
        for load in self._world.loads.values():
            if load.room == self.name and load.lux and load.active:
                lux += load.lux
        return lux

    @property
    def heat_index(self) -> float:
        """Apparent temperature, deg C."""
        return heat_index(self.temperature, self.humidity)

    def pin_temperature(self, value: float) -> None:
        """Hold the air temperature at ``value``, ignoring the ODE.

        Used by tests and by scenarios that need to characterise something
        *else* (a compressor duty curve) at a known ambient without waiting for
        a house to settle.
        """
        self._pinned_temperature = float(value)
        self.temperature = float(value)

    def unpin_temperature(self) -> None:
        self._pinned_temperature = None

    # ------------------------------------------------------------ integration

    def step(
        self,
        dt: float,
        *,
        outdoor_c: float,
        outdoor_rh: float,
        cooling: float = 0.0,
        dehumidify_rate: float = 0.0,
        dehumidify_floor: float = 45.0,
        internal_w: float = 0.0,
    ) -> None:
        """Advance the room's air by ``dt`` seconds.

        Args:
            dt: step length in seconds.  Any value; the solution is exact.
            outdoor_c: outdoor air temperature over the step.
            outdoor_rh: outdoor relative humidity over the step.
            cooling: ``k_cool`` if the room's AC compressor is running, else 0.
            dehumidify_rate: moisture removal constant of the running coil, 1/s.
            dehumidify_floor: RH the coil drives the room towards.
            internal_w: watts of heat dissipated into this room by its loads.
        """
        if dt <= 0.0:
            return
        exchange = self.air_exchange

        if self._pinned_temperature is not None:
            self.temperature = self._pinned_temperature
        else:
            k = max(self.k_gain * exchange, 1e-12)
            gain = self.internal_gain * max(internal_w, 0.0)
            # Steady state of dT/dt = k(T_out - T) + gain - cooling.
            equilibrium = outdoor_c + (gain - cooling) / k
            self.temperature = equilibrium + (self.temperature - equilibrium) * math.exp(
                -k * dt
            )

        k_rh = max(self.k_humidity * exchange, 1e-12)
        target = _clamp(outdoor_rh - self.humidity_offset, 0.0, 100.0)
        d = max(dehumidify_rate, 0.0)
        total = k_rh + d
        # dRH/dt = k_rh(RH_out - RH) - d(RH - RH_floor): still first order, so
        # still exact under the same exponential.
        equilibrium_rh = (k_rh * target + d * dehumidify_floor) / total
        self.humidity = _clamp(
            equilibrium_rh + (self.humidity - equilibrium_rh) * math.exp(-total * dt),
            0.0,
            100.0,
        )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Room {self.name} {self.temperature:.2f}C {self.humidity:.1f}%>"


def heat_index(temp_c: float, rh: float) -> float:
    """Apparent temperature in deg C (Rothfusz regression, NWS procedure).

    The regression is defined in Fahrenheit, so the conversion happens here and
    the caller never has to think about it.  Below 80 F the NWS uses a simpler
    average instead, because Rothfusz misbehaves in mild weather.
    """
    t_f = temp_c * 9.0 / 5.0 + 32.0
    rh = _clamp(rh, 0.0, 100.0)

    simple = 0.5 * (t_f + 61.0 + (t_f - 68.0) * 1.2 + rh * 0.094)
    if (simple + t_f) / 2.0 < 80.0:
        return (simple - 32.0) * 5.0 / 9.0

    hi_f = (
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
        hi_f -= ((13.0 - rh) / 4.0) * math.sqrt((17.0 - abs(t_f - 95.0)) / 17.0)
    elif rh > 85.0 and 80.0 <= t_f <= 87.0:
        hi_f += ((rh - 85.0) / 10.0) * ((87.0 - t_f) / 5.0)
    return (hi_f - 32.0) * 5.0 / 9.0


def _clamp(value: float, low: float, high: float) -> float:
    return low if value < low else high if value > high else value
