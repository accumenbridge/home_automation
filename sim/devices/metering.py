"""Simulated BL0940 energy meter, shared by every Veyviz node that measures.

One chip, one CT, one UART.  The switch module fits one; the DB module fits two
on separate UARTs with separate CTs.  Both instantiate this class, which is why
it lives on its own rather than inside either device.

Three behaviours here are load-bearing and none of them are cosmetic:

* **Anti-creep.**  Below :attr:`BL0940.ANTI_CREEP_W` or
  :attr:`BL0940.ANTI_CREEP_A` the published figure is *exactly* ``0.0``.  A
  meter that reports 0.3 W of ADC noise all night turns into 2.6 kWh a year of
  invented consumption on the customer's bill, and every "vampire load"
  dashboard built on top of it is then measuring the sensor.
* **Modified sine.**  A BL0940 integrates assuming a sinusoid.  Fed the stepped
  output of a cheap inverter its voltage and power registers are wrong by a
  margin that varies with the load, so both publish ``UNAVAILABLE``.  Current
  sensing is unaffected and keeps publishing -- a unit that goes fully silent
  has a bug, and one that reports voltage has a worse one
  (``docs/calibration.md`` §1.9).  Energy stops accruing for the duration:
  you cannot integrate a power you cannot measure.
* **Calibration constants.**  The four numbers a bench calibration produces
  (``docs/calibration.md`` §1.4) are substitutable here exactly as they are
  substitutable in firmware, so a scenario can model a mis-calibrated or
  batch-calibrated unit instead of assuming every board is perfect.

Nothing in here decides anything about the house.  It measures loads and
publishes numbers; the meaning of those numbers is the hub's problem.
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Union

from sim.devices.common import add_sensor, frozen_name
from sim.esphome_api import UNAVAILABLE, Entity

__all__ = ["BL0940", "Calibration", "CALIBRATION_KEYS"]

#: The constants ``docs/calibration.md`` §1.4 produces, and the only ones the
#: firmware's ``calibrate_linear`` filters can express.  Named here so a typo in
#: a scenario's calibration block fails loudly instead of being ignored.
CALIBRATION_KEYS = ("gain_v", "gain_i", "offset_i", "gain_p")


@dataclass(frozen=True)
class Calibration:
    """One meter's bench-derived correction, ``raw -> actual``.

    Voltage is a single-point ratiometric gain with no offset term: the divider
    is a ratio, and forcing a fit through the origin avoids inventing an offset
    out of measurement noise.  Current gets a two-point fit -- gain *and*
    offset -- because CT low-end non-linearity and burden tolerance are
    different error sources and one constant cannot absorb both.  Power is a
    single gain, checked against ``gain_v * gain_i``.

    Args:
        gain_v: voltage gain, ``V_ref(P2) / V_raw(P2)``.
        gain_i: current gain from the P1/P2 two-point fit.
        offset_i: current offset, amps.  Above 0.05 A the bench rejects the
            unit rather than baking a wiring fault into a constant.
        gain_p: active-power gain, ``P_ref(P2) / P_raw(P2)``.
    """

    gain_v: float = 1.0
    gain_i: float = 1.0
    offset_i: float = 0.0
    gain_p: float = 1.0

    @classmethod
    def from_spec(
        cls, spec: Optional[Union["Calibration", Mapping[str, float]]]
    ) -> "Calibration":
        """Build from a config mapping, an existing instance, or nothing."""
        if spec is None:
            return cls()
        if isinstance(spec, Calibration):
            return spec
        unknown = sorted(set(spec) - set(CALIBRATION_KEYS))
        if unknown:
            raise ValueError(
                f"unknown calibration constant(s) {unknown}; "
                f"a BL0940 has exactly {list(CALIBRATION_KEYS)}"
            )
        return cls(**{key: float(value) for key, value in spec.items()})

    def voltage(self, raw: float) -> float:
        return raw * self.gain_v

    def current(self, raw: float) -> float:
        return raw * self.gain_i + self.offset_i

    def power(self, raw: float) -> float:
        return raw * self.gain_p

    def as_dict(self) -> Dict[str, float]:
        return {key: float(getattr(self, key)) for key in CALIBRATION_KEYS}


class BL0940:
    """Simulated BL0940 on UART1, with anti-creep and modified-sine handling.

    Publishes ``<prefix>voltage`` (V), ``<prefix>current`` (A),
    ``<prefix>power`` (W) and ``<prefix>energy`` (kWh) on its owning device's
    API server.

    Args:
        device: the :class:`~sim.devices.base.VirtualDevice` this chip is
            soldered to.  Used for its API server and its event log only -- the
            meter never asks the device anything about the house.
        world: the world whose grid and loads are being measured.
        prefix: object_id prefix.  ``"meter_"`` on a switch module,
            ``"meter_a_"`` / ``"meter_b_"`` on a DB module.
        loads: names of the loads on **this CT channel**.  Exactly the loads
            the clamp encircles -- a meter that sums a load on another circuit
            is not measuring anything real.
        name_prefix: entity-name prefix.  Derived from ``prefix`` when empty,
            because ESPHome derives the object_id from the name and the two
            must agree.
        calibration: bench constants, as a mapping or a :class:`Calibration`.
        noise: optional ``{"voltage", "current", "power"}`` half-bands, in
            volts / amps / watts, for modelling ADC noise.  Drawn from a seeded
            generator private to this meter, so switching noise on cannot
            perturb any other stochastic stream in the run.
    """

    #: Below this the published power is exactly 0.0 W.
    ANTI_CREEP_W = 1.0
    #: Below this the published current is exactly 0.0 A.
    ANTI_CREEP_A = 0.02

    def __init__(
        self,
        device: Any,
        world: Any,
        *,
        prefix: str = "meter_",
        loads: Sequence[str],
        name_prefix: str = "",
        calibration: Optional[Union[Calibration, Mapping[str, float]]] = None,
        noise: Optional[Mapping[str, float]] = None,
    ) -> None:
        self.device = device
        self.world = world
        self.prefix = prefix
        self.name_prefix = name_prefix or _name_prefix_for(prefix)
        self.calibration = Calibration.from_spec(calibration)
        self.load_names: List[str] = list(loads)
        #: Resolved eagerly: a CT configured around a load that does not exist
        #: is a config error, and finding it at construction beats finding it
        #: as a silently-zero reading three simulated days in.
        self._loads = [world.load(name) for name in self.load_names]

        noise = dict(noise or {})
        unknown = sorted(set(noise) - {"voltage", "current", "power"})
        if unknown:
            raise ValueError(f"unknown meter noise channel(s) {unknown}")
        self._noise_v = abs(float(noise.get("voltage", 0.0)))
        self._noise_a = abs(float(noise.get("current", 0.0)))
        self._noise_w = abs(float(noise.get("power", 0.0)))
        self._rng = random.Random(_stable_seed(world, device, prefix))

        #: Accumulated energy, watt-hours.  Survives a reboot on purpose: real
        #: firmware restores the total from flash, and a meter that reset its
        #: lifetime figure on every KSEB blink could not be billed against.
        self._energy_wh = 0.0
        #: Seconds spent on a waveform this chip cannot integrate.
        self._unmetered_s = 0.0
        self._in_gap = False
        self._gap_started_s = 0.0

        #: Last published numbers, or ``None`` where the channel was
        #: unavailable.  Handy for a device that wants to log what it saw.
        self.last_voltage_v: Optional[float] = None
        self.last_current_a: Optional[float] = None
        self.last_power_w: Optional[float] = None

        self.voltage_entity: Optional[Entity] = None
        self.current_entity: Optional[Entity] = None
        self.power_entity: Optional[Entity] = None
        self.energy_entity: Optional[Entity] = None

    # ---------------------------------------------------------------- entities

    def build_entities(self) -> None:
        """Register the four sensor entities on the device's API server."""
        api = self.device.api
        self.voltage_entity = add_sensor(
            api,
            self._object_id("voltage"),
            self._entity_name("Voltage"),
            unit_of_measurement="V",
            device_class="voltage",
            accuracy_decimals=1,
        )
        self.current_entity = add_sensor(
            api,
            self._object_id("current"),
            self._entity_name("Current"),
            unit_of_measurement="A",
            device_class="current",
            accuracy_decimals=3,
        )
        self.power_entity = add_sensor(
            api,
            self._object_id("power"),
            self._entity_name("Power"),
            unit_of_measurement="W",
            device_class="power",
            accuracy_decimals=1,
        )
        self.energy_entity = add_sensor(
            api,
            self._object_id("energy"),
            self._entity_name("Energy"),
            unit_of_measurement="kWh",
            device_class="energy",
            state_class="total_increasing",
            accuracy_decimals=3,
        )

    def _object_id(self, suffix: str) -> str:
        return f"{self.prefix}{suffix}"

    def _entity_name(self, suffix: str) -> str:
        """Entity name whose ESPHome-derived object_id is the frozen one.

        ESPHome has no ``object_id:`` key -- the wire identity is sanitised
        from the name.  Checking the derivation here means a rename that would
        silently move an entity in real firmware fails in the simulator first,
        which is the whole point of the Phase 2 manifest diff.
        """
        return frozen_name(
            self._object_id(suffix.lower()), f"{self.name_prefix} {suffix}".strip()
        )

    # ------------------------------------------------------------ measurement

    @property
    def energy_wh(self) -> float:
        return self._energy_wh

    @property
    def energy_kwh(self) -> float:
        return self._energy_wh / 1000.0

    @property
    def unmetered_s(self) -> float:
        """Seconds this meter has been unable to integrate, cumulative."""
        return self._unmetered_s

    def reset_energy(self) -> None:
        """Clear the accumulator -- the bench's P4 energy check starts here."""
        self._energy_wh = 0.0

    def raw_power_w(self) -> float:
        """True power of the loads on this CT, before calibration or creep."""
        return sum(load.power_w for load in self._loads)

    def raw_current_a(self) -> float:
        """True RMS current of the loads on this CT."""
        return sum(load.current_a for load in self._loads)

    # ------------------------------------------------------------------- tick

    def tick(self, dt: float) -> None:
        """Take one sample: measure, integrate energy, publish.

        Args:
            dt: seconds since the previous sample.  Energy is integrated over
                this interval using the *published* power, so a reading the
                anti-creep logic suppressed contributes exactly nothing -- the
                meter's bill and the meter's display always agree.
        """
        if dt <= 0.0:
            return
        grid = self.world.grid

        if not grid.supply_present:
            # Zero volts on a dead supply is a true reading, not an unknown
            # one, and there is no ADC noise on a rail that is not there.
            self._close_gap()
            self._publish(0.0, 0.0, 0.0)
            self._publish_energy()
            return

        current = self.calibration.current(
            self._jitter(self.raw_current_a(), self._noise_a)
        )
        if current < self.ANTI_CREEP_A:
            current = 0.0

        if not grid.rms_voltage_valid:
            self._open_gap(grid)
            self._unmetered_s += dt
            self.last_voltage_v = None
            self.last_power_w = None
            self.last_current_a = current
            if self.voltage_entity is not None:
                self.voltage_entity.publish(UNAVAILABLE)
            if self.power_entity is not None:
                self.power_entity.publish(UNAVAILABLE)
            if self.current_entity is not None:
                self.current_entity.publish(current)
            # Energy is deliberately left where it was.  Publishing the frozen
            # total says "nothing was added"; publishing UNAVAILABLE would say
            # "the lifetime figure is unknown", which is a different and untrue
            # claim.  The gap itself is on the event log for anyone reconciling
            # the total against a KSEB bill.
            self._publish_energy()
            return

        self._close_gap()
        voltage = self.calibration.voltage(
            self._jitter(max(0.0, float(grid.voltage)), self._noise_v)
        )
        power = self.calibration.power(self._jitter(self.raw_power_w(), self._noise_w))
        if power < self.ANTI_CREEP_W:
            power = 0.0

        self._energy_wh += power * dt / 3600.0
        self._publish(voltage, current, power)
        self._publish_energy()

    # --------------------------------------------------------------- plumbing

    def _publish(self, voltage: float, current: float, power: float) -> None:
        self.last_voltage_v = voltage
        self.last_current_a = current
        self.last_power_w = power
        if self.voltage_entity is not None:
            self.voltage_entity.publish(voltage)
        if self.current_entity is not None:
            self.current_entity.publish(current)
        if self.power_entity is not None:
            self.power_entity.publish(power)

    def _publish_energy(self) -> None:
        if self.energy_entity is not None:
            self.energy_entity.publish(self.energy_kwh)

    def _jitter(self, value: float, band: float) -> float:
        """Add bounded ADC noise.  No band means no draw, so no RNG traffic."""
        if band <= 0.0:
            return value
        return max(0.0, value + self._rng.uniform(-band, band))

    def _open_gap(self, grid: Any) -> None:
        if self._in_gap:
            return
        self._in_gap = True
        self._gap_started_s = self.world.clock.monotonic()
        self.device.log_event(
            "meter.energy_gap_start",
            meter=self.prefix,
            waveform=grid.waveform.value,
        )

    def _close_gap(self) -> None:
        if not self._in_gap:
            return
        self._in_gap = False
        self.device.log_event(
            "meter.energy_gap_end",
            meter=self.prefix,
            duration_s=round(self.world.clock.monotonic() - self._gap_started_s, 3),
        )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<BL0940 {self.prefix!r} loads={self.load_names} "
            f"{self.energy_kwh:.3f}kWh>"
        )


def _name_prefix_for(prefix: str) -> str:
    """``"meter_a_"`` -> ``"Meter A"``, so the object_id derives back exactly."""
    return " ".join(part.capitalize() for part in prefix.strip("_").split("_") if part)


def _stable_seed(world: Any, device: Any, prefix: str) -> int:
    """Per-meter RNG seed, stable across processes.

    ``hash()`` is salted per interpreter, so a run seeded identically would
    still differ between two invocations if it were used here.
    """
    material = f"{getattr(world, 'seed', 0)}:{getattr(device, 'name', '')}:{prefix}"
    return int.from_bytes(hashlib.sha256(material.encode()).digest()[:8], "big")
