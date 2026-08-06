"""Overhead tank, sump and the pump between them.

The one design decision worth stating out loud: the pump here is *dumb*.  It
will happily run with a dry sump and it will happily overflow the tank, because
the interlocks that stop both live on the utility node, not in the physics.  A
test can only prove an interlock exists if the command reaches something that
would otherwise obey it -- a tank that refused to be overfilled would make the
overflow test pass with the interlock deleted.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["Tank"]


@dataclass
class Tank:
    """Overhead tank with an ultrasonic level sensor above it.

    Args:
        capacity_l: usable volume of the overhead tank.
        level_l: current contents.
        inflow_lpm: delivery rate of the pump when it is running wet.
        draw_lpm: household consumption.
        height_cm: internal height of the tank, empty floor to full surface.
        sensor_offset_cm: mounting height of the JSN-SR04T above the full
            level.  The sensor measures air, so a full tank is the *shortest*
            distance it ever reports.
        pump_running: contactor state.  Commandable with a dry source.
        source_available: whether the sump has water to lift.
    """

    capacity_l: float = 1000.0
    level_l: float = 500.0
    inflow_lpm: float = 30.0
    draw_lpm: float = 0.0
    height_cm: float = 100.0
    sensor_offset_cm: float = 15.0
    pump_running: bool = False
    source_available: bool = True
    #: Level at or below which the tank counts as empty, percent.
    empty_pct: float = 5.0
    #: Level at or above which the tank counts as full, percent.
    full_pct: float = 98.0
    #: Cumulative statistics a scenario can assert on.
    pump_runtime_s: float = 0.0
    dry_runtime_s: float = 0.0
    delivered_l: float = 0.0
    overflow_l: float = 0.0

    def __post_init__(self) -> None:
        self.level_l = _clamp(float(self.level_l), 0.0, float(self.capacity_l))

    # -------------------------------------------------------------- readings

    @property
    def level_pct(self) -> float:
        if self.capacity_l <= 0.0:  # pragma: no cover - degenerate config
            return 0.0
        return 100.0 * self.level_l / self.capacity_l

    @property
    def water_height_cm(self) -> float:
        return self.height_cm * _clamp(self.level_pct / 100.0, 0.0, 1.0)

    @property
    def distance_cm(self) -> float:
        """What the ultrasonic transducer actually sees, centimetres.

        Air gap from the sensor face to the water surface: the mounting offset
        plus whatever part of the tank is empty.
        """
        return self.sensor_offset_cm + (self.height_cm - self.water_height_cm)

    @property
    def is_empty(self) -> bool:
        return self.level_pct <= self.empty_pct

    @property
    def is_full(self) -> bool:
        return self.level_pct >= self.full_pct

    @property
    def pumping_dry(self) -> bool:
        """Running with no water to lift -- what burns a pump out."""
        return self.pump_running and not self.source_available

    # -------------------------------------------------------------- controls

    def set_source(self, available: bool) -> None:
        """Sump has water, or does not.  Does not touch the pump."""
        self.source_available = bool(available)

    def set_level_pct(self, pct: float) -> None:
        self.level_l = _clamp(pct / 100.0 * self.capacity_l, 0.0, self.capacity_l)

    # ----------------------------------------------------------- integration

    def step(self, dt: float) -> None:
        """Advance the water balance by ``dt`` seconds."""
        if dt <= 0.0:
            return
        minutes = dt / 60.0
        if self.pump_running:
            self.pump_runtime_s += dt
            if not self.source_available:
                self.dry_runtime_s += dt
        inflow_l = self.inflow_lpm * minutes if (self.pump_running and self.source_available) else 0.0
        outflow_l = self.draw_lpm * minutes
        self.delivered_l += inflow_l
        new_level = self.level_l + inflow_l - outflow_l
        if new_level > self.capacity_l:
            self.overflow_l += new_level - self.capacity_l
        self.level_l = _clamp(new_level, 0.0, self.capacity_l)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<Tank {self.level_pct:.1f}% pump={'on' if self.pump_running else 'off'} "
            f"source={'wet' if self.source_available else 'dry'}>"
        )


def _clamp(value: float, low: float, high: float) -> float:
    return low if value < low else high if value > high else value
