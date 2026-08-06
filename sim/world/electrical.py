"""Supply, storage and loads -- the electrical truth a meter tries to measure.

Three things in here exist specifically because the metering scenarios turn on
them:

* :class:`Load` has a *profile*, not just a wattage.  A ceiling fan pulls four
  times its rated current for a third of a second at start-up, and a meter that
  reports that as a 240 W fan is telling the truth about the wrong instant.
* A compressor's duty cycle is a function of ambient temperature and seal
  health, and :meth:`Load.duty_cycle_window` reports the duty **measured over a
  trailing window** rather than the parameter that generated it.  A vitals
  baseline computed from the generating parameter proves nothing.
* :attr:`Grid.rms_voltage_valid` is false on a modified sine wave.  A BL0940
  integrating a stepped waveform cannot produce a trustworthy RMS voltage or
  power figure, and the honest output is ``UNAVAILABLE``, not a plausible
  number.  Current sensing is unaffected and keeps working.
"""

from __future__ import annotations

import bisect
import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, List, Optional, Tuple

__all__ = ["Waveform", "LoadProfile", "Load", "Inverter", "Grid"]


class Waveform(str, Enum):
    SINE = "sine"
    MODIFIED_SINE = "modified_sine"


class LoadProfile(str, Enum):
    """How a load behaves electrically, beyond its rated wattage."""

    RESISTIVE = "resistive"
    MOTOR = "motor"
    COMPRESSOR = "compressor"
    ELECTRONIC = "electronic"
    LED = "led"


#: Typical start-up current multiples, for configs that do not state one.
TYPICAL_INRUSH = {
    LoadProfile.RESISTIVE: 1.0,
    LoadProfile.LED: 1.0,
    LoadProfile.ELECTRONIC: 1.5,
    LoadProfile.MOTOR: 4.0,
    LoadProfile.COMPRESSOR: 6.0,
}


_LOAD_KIND_CLASS: Any = None
_LOAD_KIND_LOOKED_UP = False


def _load_kind_class() -> Any:
    """Fetch ``sim.devices.base.LoadKind``, or ``None`` if it is unavailable.

    Imported lazily and defensively on purpose.  The world model must not
    depend on the device layer at import time -- ``sim.devices`` imports every
    device module and every device module imports the world -- so the enum is
    fetched the first time a load is constructed, by which point both packages
    are loaded.

    The retry is not superstition: importing ``sim.devices.base`` runs the
    package ``__init__`` first, and if that ``__init__`` fails partway (a
    half-built tree during development) it has *already* cached
    ``sim.devices.base`` in ``sys.modules`` on its way past.  A second attempt
    therefore finds the real module -- and finding the real one matters,
    because a second copy of the enum would not be identical to the members
    the devices compare against.
    """
    global _LOAD_KIND_CLASS, _LOAD_KIND_LOOKED_UP
    if not _LOAD_KIND_LOOKED_UP:
        _LOAD_KIND_LOOKED_UP = True
        for _attempt in range(2):
            try:
                from sim.devices.base import LoadKind  # noqa: PLC0415

                _LOAD_KIND_CLASS = LoadKind
                break
            except Exception:
                continue
    return _LOAD_KIND_CLASS


def _resolve_load_kind(value: Any) -> Any:
    """Coerce a load-kind string into the device layer's ``LoadKind``.

    When the device layer is not importable at all -- a world-only unit test --
    the string is kept.  It compares equal to the enum member anyway, because
    ``LoadKind`` is a ``str`` enum.
    """
    if value is None:
        value = "other"
    if not isinstance(value, str):
        return value
    kind_class = _load_kind_class()
    if kind_class is not None:
        try:
            return kind_class(value)
        except ValueError:
            pass
    return _KindString(value)


class _KindString(str):
    """Stand-in for ``LoadKind`` when the device layer is not importable."""

    @property
    def value(self) -> str:
        return str(self)


@dataclass
class Load:
    """One electrical load and the current profile it actually draws.

    Args:
        name: load identifier referenced by relay channels and scenarios.
        room: room the load sits in; its heat and light land there.
        kind: :class:`~sim.devices.base.LoadKind` value.
        profile: electrical character of the load.
        rated_w: steady-state power draw with the load fully running.
        power_factor: displacement factor used to turn watts into amps.
        inrush_multiple: start-up current multiple (motor ~4x, compressor ~6x).
        inrush_s: how long the start-up surge lasts.
        on: whether the load is energised (a relay closed, a plug live).
        duty_cycling: the load runs its own thermostat, like a fridge.
        health: 1.0 is new; a worn door seal is < 1.0 and makes a compressor
            run proportionally longer for the same job.
        standby_w: draw while energised but with the compressor idle.
        lux: illuminance this load adds to its room while running.
        heat_fraction: fraction of consumed power that becomes room air heat.
    """

    name: str
    room: str
    kind: Any = "other"
    profile: LoadProfile = LoadProfile.RESISTIVE
    rated_w: float = 0.0
    power_factor: float = 1.0
    inrush_multiple: float = 1.0
    inrush_s: float = 0.3
    on: bool = False
    duty_cycling: bool = False
    health: float = 1.0
    standby_w: float = 0.0
    lux: float = 0.0
    heat_fraction: float = 1.0
    #: Compressor cycle length for a duty-cycling load, seconds.
    duty_period_s: float = 1800.0
    #: (ambient deg C, duty) anchor points; duty interpolates linearly between
    #: them and extrapolates outside.  A fridge: 35 % at 28 C, 55 % at 38 C.
    duty_low: Tuple[float, float] = (28.0, 0.35)
    duty_high: Tuple[float, float] = (38.0, 0.55)
    #: Set by an owning appliance (an AC unit) instead of an internal thermostat.
    external_compressor: bool = False
    energy_wh: float = 0.0
    compressor_on: bool = False
    #: Fallbacks used when the load is not attached to a grid (unit tests).
    _supplied: bool = True
    _voltage: float = 230.0
    #: Set by the world; makes supply and voltage live rather than sampled once
    #: per physics tick.  A device reading a load one second after an outage
    #: must see the outage, even in a scenario whose world tick is 300 s.
    _grid: Any = field(default=None, repr=False, compare=False)

    #: Sampling interval for the duty-cycle history, seconds.
    history_resolution_s: float = 60.0
    #: How far back the duty history reaches, seconds (70 days).
    history_keep_s: float = 6_048_000.0

    _t: float = field(default=0.0, repr=False)
    _phase: float = field(default=0.0, repr=False)
    _run_seconds: float = field(default=0.0, repr=False)
    _active_since: Optional[float] = field(default=None, repr=False)
    _frac: float = field(default=0.0, repr=False)
    _hist_t: List[float] = field(default_factory=lambda: [0.0], repr=False)
    _hist_run: List[float] = field(default_factory=lambda: [0.0], repr=False)
    _cycle_starts: List[float] = field(default_factory=list, repr=False)
    _start_count: int = field(default=0, repr=False)

    def __post_init__(self) -> None:
        self.kind = _resolve_load_kind(self.kind)
        self.profile = LoadProfile(self.profile)
        self.health = max(float(self.health), 0.05)
        if self.on:
            self._active_since = 0.0
            if not self.has_compressor:
                self.compressor_on = True

    # ------------------------------------------------------------------ state

    @property
    def supplied(self) -> bool:
        """Is there a live supply behind this load right now?"""
        if self._grid is not None:
            return self._grid.supply_present
        return self._supplied

    @supplied.setter
    def supplied(self, value: bool) -> None:
        self._supplied = bool(value)

    @property
    def voltage(self) -> float:
        """Supply voltage at the load's terminals."""
        if self._grid is not None:
            return self._grid.voltage
        return self._voltage

    @voltage.setter
    def voltage(self, value: float) -> None:
        self._voltage = float(value)

    @property
    def has_compressor(self) -> bool:
        """Does this load have a part that cycles independently of its supply?"""
        return self.duty_cycling or self.external_compressor

    @property
    def active(self) -> bool:
        """Is the load drawing its full running power right now?"""
        if not (self.on and self.supplied):
            return False
        if self.has_compressor:
            return self.compressor_on
        return True

    @property
    def energised(self) -> bool:
        """Is there voltage across the load, whatever it is doing with it?"""
        return bool(self.on and self.supplied)

    def mark_switched(self, on: bool) -> None:
        """Energise or de-energise the load, recording the switching instant.

        The world calls this rather than assigning ``on`` so the inrush window
        starts at the moment the contact closes, not at the next tick.
        """
        on = bool(on)
        if on and not self.on:
            self._active_since = self._t
            if not self.has_compressor:
                self.compressor_on = True
                self._start_count += 1
                self._cycle_starts.append(self._t)
        if not on:
            self.compressor_on = False
        self.on = on

    def set_compressor(self, running: bool) -> None:
        """Drive the compressor from an owning appliance (an AC unit)."""
        running = bool(running) and self.energised
        if running and not self.compressor_on:
            self._active_since = self._t
            self._start_count += 1
            self._cycle_starts.append(self._t)
        self.compressor_on = running

    def degrade(self, health: float) -> None:
        """Age the load.  A worn seal means longer runs for the same job."""
        self.health = max(float(health), 0.05)

    # ------------------------------------------------------------ electricals

    def target_duty(self, ambient_c: float) -> float:
        """Compressor duty this load would settle at, at ``ambient_c``.

        Linear in ambient between the two configured anchors and divided by
        health, because a degraded seal lets heat back in faster and the
        compressor answers by running longer, not harder.
        """
        (t_low, d_low), (t_high, d_high) = self.duty_low, self.duty_high
        if abs(t_high - t_low) < 1e-9:  # pragma: no cover - degenerate config
            duty = d_low
        else:
            slope = (d_high - d_low) / (t_high - t_low)
            duty = d_low + slope * (ambient_c - t_low)
        return _clamp(duty / self.health, 0.0, 1.0)

    @property
    def power_w(self) -> float:
        """Instantaneous power draw, including the start-up surge."""
        if not self.energised:
            return 0.0
        if self.has_compressor and not self.compressor_on:
            return self.standby_w
        power = self.rated_w + (self.standby_w if self.has_compressor else 0.0)
        if (
            self._active_since is not None
            and self.inrush_multiple > 1.0
            and (self._t - self._active_since) < self.inrush_s
        ):
            power *= self.inrush_multiple
        return power

    @property
    def current_a(self) -> float:
        """RMS current.  Valid under any waveform -- current sensing survives."""
        power = self.power_w
        if power <= 0.0 or self.voltage <= 0.0:
            return 0.0
        return power / (self.voltage * max(self.power_factor, 0.05))

    @property
    def heat_w(self) -> float:
        """Watts this load dumps into its room's air."""
        return self.power_w * self.heat_fraction

    # ------------------------------------------------------------ integration

    def step_state(self, dt: float, ambient_c: float) -> None:
        """Advance the compressor state and work out the on-fraction of ``dt``.

        The on-fraction is computed as the exact overlap of the step with the
        duty window, not by sampling the state at the end of the step.  With a
        300 s tick and a 1800 s compressor cycle, sampling would quantise a
        35 % duty into 50 %; measuring the overlap keeps it at 35 % no matter
        how coarsely the scenario runs.
        """
        if dt <= 0.0:
            self._frac = 0.0
            return
        if not self.energised:
            self.compressor_on = False
            self._frac = 0.0
            return

        if self.duty_cycling:
            duty = self.target_duty(ambient_c)
            span = dt / max(self.duty_period_s, 1e-9)
            start = self._phase
            self._frac = _duty_overlap(start, span, duty)
            starts = int(math.floor(start + span))
            if starts:
                self._start_count += starts
                period = max(self.duty_period_s, 1e-9)
                for n in range(starts):
                    # Phase reaches zero when (start + elapsed/period) hits n+1.
                    self._cycle_starts.append(self._t + (n + 1 - start) * period)
            end_phase = math.fmod(start + span, 1.0)
            was_on = self.compressor_on
            self.compressor_on = end_phase < duty
            if self.compressor_on and not was_on:
                self._active_since = self._t + dt * (1.0 - self._frac)
            self._phase = end_phase
        elif self.external_compressor:
            self._frac = 1.0 if self.compressor_on else 0.0
        else:
            if not self.compressor_on:
                # The load was energised outside ``mark_switched`` (a config
                # default, a direct assignment in a test); treat this tick as
                # the start.
                self.compressor_on = True
                if self._active_since is None:
                    self._active_since = self._t
            self._frac = 1.0

    def step_energy(self, dt: float) -> None:
        """Accumulate energy, runtime and duty history over ``dt``."""
        if dt <= 0.0:
            return
        if self.energised:
            if self.has_compressor:
                running_w = self.rated_w + self.standby_w
                average_w = self._frac * running_w + (1.0 - self._frac) * self.standby_w
            else:
                average_w = self._frac * self.rated_w
            self.energy_wh += average_w * dt / 3600.0
            self._run_seconds += self._frac * dt
        self._t += dt
        self._record_history()

    def _record_history(self) -> None:
        if self._t - self._hist_t[-1] >= self.history_resolution_s:
            self._hist_t.append(self._t)
            self._hist_run.append(self._run_seconds)
            cutoff = self._t - self.history_keep_s
            if self._hist_t[0] < cutoff:
                index = bisect.bisect_left(self._hist_t, cutoff)
                del self._hist_t[:index]
                del self._hist_run[:index]
                self._cycle_starts = [t for t in self._cycle_starts if t >= cutoff]

    # ------------------------------------------------------------ measurement

    @property
    def runtime_s(self) -> float:
        """Total seconds this load has actually been running."""
        return self._run_seconds

    @property
    def start_count(self) -> int:
        return self._start_count

    def duty_cycle_window(self, seconds: float) -> float:
        """Duty cycle **measured** over the trailing ``seconds``.

        Reads the recorded runtime history, so a scenario computing a vitals
        baseline is observing the appliance rather than reading back the
        parameter that drives it.  A window longer than the recorded history is
        truncated to what actually happened.
        """
        if seconds <= 0.0:
            return 0.0
        start = max(self._t - seconds, self._hist_t[0])
        span = self._t - start
        if span <= 0.0:
            return 0.0
        return _clamp((self._run_seconds - self._run_at(start)) / span, 0.0, 1.0)

    def cycles_in_window(self, seconds: float) -> int:
        """Compressor starts in the trailing ``seconds``."""
        if seconds <= 0.0:
            return 0
        cutoff = self._t - seconds
        return sum(1 for t in self._cycle_starts if t >= cutoff)

    def cycles_per_hour(self, seconds: float) -> float:
        if seconds <= 0.0:
            return 0.0
        return self.cycles_in_window(seconds) * 3600.0 / seconds

    def energy_kwh(self) -> float:
        return self.energy_wh / 1000.0

    def _run_at(self, when: float) -> float:
        """Cumulative runtime at virtual load-time ``when``, interpolated."""
        times = self._hist_t
        if when <= times[0]:
            return self._hist_run[0]
        if when >= self._t:
            return self._run_seconds
        index = bisect.bisect_right(times, when) - 1
        if index >= len(times) - 1:
            t0, r0 = times[-1], self._hist_run[-1]
            t1, r1 = self._t, self._run_seconds
        else:
            t0, r0 = times[index], self._hist_run[index]
            t1, r1 = times[index + 1], self._hist_run[index + 1]
        if t1 <= t0:  # pragma: no cover - identical samples
            return r0
        return r0 + (r1 - r0) * (when - t0) / (t1 - t0)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Load {self.name} on={self.on} {self.power_w:.1f}W>"


def _duty_overlap(start: float, span: float, duty: float) -> float:
    """Fraction of a phase window ``[start, start+span)`` inside ``[0, duty)``."""
    if duty <= 0.0:
        return 0.0
    if duty >= 1.0:
        return 1.0
    if span <= 0.0:
        return 0.0
    whole = math.floor(span)
    total = whole * duty
    remainder = span - whole
    end = start + remainder
    total += _segment(start, min(end, 1.0), duty)
    if end > 1.0:
        total += _segment(0.0, end - 1.0, duty)
    return total / span


def _segment(a: float, b: float, duty: float) -> float:
    return max(0.0, min(b, duty) - min(a, duty))


@dataclass
class Inverter:
    """Battery inverter on a changeover contactor.

    Args:
        battery_wh: usable battery energy at full charge.
        soc: state of charge, 0.0 .. 1.0.
        max_output_w: continuous output rating; more than this trips it off.
        waveform: what it actually synthesises.  The cheap ones -- which is
            what is in most Kerala homes -- produce a modified sine.
        online: whether it is currently carrying the house.
        efficiency: DC-to-AC conversion efficiency.
    """

    battery_wh: float = 1200.0
    soc: float = 1.0
    max_output_w: float = 800.0
    waveform: Waveform = Waveform.MODIFIED_SINE
    online: bool = False
    efficiency: float = 0.85
    output_voltage: float = 230.0
    sag_v_per_w: float = 0.012
    #: Short-term surge rating, as a multiple of the continuous rating.  A
    #: fridge compressor starting draws six times its running current for a
    #: third of a second; an inverter that tripped on that would be useless.
    surge_multiple: float = 2.0
    #: How long a load above the continuous rating is tolerated before the
    #: inverter drops out.
    overload_grace_s: float = 5.0
    overloaded: bool = False
    depleted: bool = False
    _overload_s: float = field(default=0.0, repr=False)
    _log: Optional[Callable[..., None]] = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.waveform = Waveform(self.waveform)
        self.soc = _clamp(float(self.soc), 0.0, 1.0)

    @property
    def available_wh(self) -> float:
        return self.battery_wh * _clamp(self.soc, 0.0, 1.0)

    @property
    def can_supply(self) -> bool:
        return self.online and self.available_wh > 0.0

    def runtime_remaining_s(self, load_w: float) -> float:
        """Seconds the battery can carry ``load_w``.

        ``inf`` at zero load: an inverter with nothing plugged into it does not
        run out, and reporting a finite number there would be a fiction.
        """
        if not self.online or self.available_wh <= 0.0:
            return 0.0
        if load_w <= 0.0:
            return math.inf
        return self.available_wh * 3600.0 * self.efficiency / load_w

    def turn_on(self) -> None:
        self.online = True
        self.overloaded = False
        self._overload_s = 0.0
        if self.available_wh <= 0.0:
            self.depleted = True
            self.online = False

    def turn_off(self) -> None:
        self.online = False
        self._overload_s = 0.0

    def step(self, dt: float, load_w: float) -> None:
        """Drain the battery for ``dt`` seconds at ``load_w``."""
        if dt <= 0.0 or not self.online:
            return
        if self._overload_trips(dt, load_w):
            return
        if load_w <= 0.0:
            return
        drawn_wh = load_w * dt / 3600.0 / max(self.efficiency, 0.05)
        self.soc = _clamp(self.soc - drawn_wh / max(self.battery_wh, 1e-9), 0.0, 1.0)
        if self.soc <= 0.0:
            self.online = False
            self.depleted = True
            if self._log:
                self._log("inverter.battery_empty")

    def _overload_trips(self, dt: float, load_w: float) -> bool:
        """Decide whether this step takes the inverter off line.

        Two ways out: instantly above the surge rating, or after
        ``overload_grace_s`` of sustained draw above the continuous rating.
        """
        if load_w > self.max_output_w * self.surge_multiple:
            self._trip(load_w)
            return True
        if load_w > self.max_output_w:
            self._overload_s += dt
            if self._overload_s >= self.overload_grace_s:
                self._trip(load_w)
                return True
        else:
            self._overload_s = 0.0
        return False

    def _trip(self, load_w: float) -> None:
        self.online = False
        self.overloaded = True
        self._overload_s = 0.0
        if self._log:
            self._log("inverter.overload", load_w=round(load_w, 1))


@dataclass
class Grid:
    """The supply at the meter board.

    ``mains_present`` is the utility feed.  ``supply_present`` is whether any
    source is carrying the house, which is a different question the moment an
    inverter exists -- and keeping them separate is what lets the DB module
    report zero volts on the mains side while the lights are still on.
    """

    mains_present: bool = True
    nominal_voltage: float = 230.0
    frequency: float = 50.0
    inverter: Optional[Inverter] = None
    #: Volts of sag per watt of house load.  6 mV/W puts a 1 kW load 6 V down.
    sag_v_per_w: float = 0.006
    #: House load, refreshed by the world each tick.
    load_w: float = 0.0
    _log: Optional[Callable[..., None]] = field(default=None, repr=False)

    # -------------------------------------------------------------- questions

    @property
    def supply_present(self) -> bool:
        """Is anything at all energising the house?"""
        if self.mains_present:
            return True
        return self.inverter is not None and self.inverter.can_supply

    @property
    def on_inverter(self) -> bool:
        return not self.mains_present and bool(
            self.inverter is not None and self.inverter.can_supply
        )

    @property
    def waveform(self) -> Waveform:
        """What the house is actually being fed."""
        if self.mains_present:
            return Waveform.SINE
        if self.on_inverter and self.inverter is not None:
            return self.inverter.waveform
        return Waveform.SINE

    @property
    def rms_voltage_valid(self) -> bool:
        """Can an RMS voltage / power figure be trusted right now?

        No, on a modified sine wave.  The BL0940 samples and integrates
        assuming a sinusoid; a stepped waveform makes its voltage and power
        registers wrong by a margin that varies with the load, so the only
        honest reading is no reading.  Current sensing is unaffected.
        """
        return self.waveform is not Waveform.MODIFIED_SINE

    @property
    def voltage(self) -> float:
        """Voltage at the load, sagging with demand.  0.0 with no supply."""
        if self.mains_present:
            return max(0.0, self.nominal_voltage - self.sag_v_per_w * self.load_w)
        inverter = self.inverter
        if inverter is not None and inverter.can_supply:
            return max(0.0, inverter.output_voltage - inverter.sag_v_per_w * self.load_w)
        return 0.0

    @property
    def mains_voltage(self) -> float:
        """Voltage on the *utility* side of the changeover.

        Zero during an outage even while the inverter carries the house.  Zero
        volts on the mains side is a true reading, not an unknown one, which is
        why this never goes unavailable.
        """
        if not self.mains_present:
            return 0.0
        return max(0.0, self.nominal_voltage - self.sag_v_per_w * self.load_w)

    @property
    def mains_frequency(self) -> float:
        return self.frequency if self.mains_present else 0.0

    def runtime_remaining_s(self) -> float:
        """Inverter autonomy at the present load, seconds."""
        if self.inverter is None:
            return 0.0
        return self.inverter.runtime_remaining_s(self.load_w)

    # --------------------------------------------------------------- controls

    def outage(self) -> None:
        """Lose the utility feed."""
        if not self.mains_present:
            return
        self.mains_present = False
        if self._log:
            self._log("grid.outage")

    def restore(self) -> None:
        """Utility feed comes back; the changeover drops the inverter out."""
        if self.mains_present:
            return
        self.mains_present = True
        if self.inverter is not None and self.inverter.online:
            self.inverter.turn_off()
        if self._log:
            self._log("grid.restore")

    def step(self, dt: float, load_w: float) -> None:
        """Refresh the metered load and drain the inverter if it is carrying."""
        self.load_w = max(0.0, load_w)
        if self.inverter is not None and not self.mains_present:
            self.inverter.step(dt, self.load_w)


def _clamp(value: float, low: float, high: float) -> float:
    return low if value < low else high if value > high else value
