"""Per-circuit attribution, cost accrual, and what to do when the mains dies.

This module answers three questions and refuses to answer a fourth.

1. **Where is the electricity going?** Every metered channel is attributed, and
   whatever the incomer sees that no sub-meter accounts for is reported as
   unattributed rather than being quietly dropped or quietly assigned.
2. **What is it costing?** In rupees, never in kWh, and always as a *share of
   the whole bill* -- see :meth:`EnergyModule.cost_attribution`. Under a
   telescopic tariff there is no such thing as a per-circuit rate.
3. **The house is on battery: how long have I got, and what do I switch off
   first?** :meth:`EnergyModule.battery_runtime` and
   :meth:`EnergyModule.shed_plan`.

The fourth question -- "how many kWh have I used during this power cut?" -- is
one the module deliberately declines. During an outage a kWh figure is both
unmeasurable and beside the point.

WHY INVERTER MODE IS THE WHOLE FILE
-----------------------------------
A BL0940 computes RMS voltage and active power by integrating samples on the
assumption that it is looking at a sinusoid. A 12,000-rupee home inverter
synthesises a stepped modified sine wave. The chip does not know, does the
arithmetic anyway, and returns numbers that are wrong by a margin that moves
with the load. There is no calibration constant for this: the error is not a
gain, it is a broken premise. Real firmware therefore publishes UNAVAILABLE for
voltage and power on the inverter and keeps publishing current, because a shunt
or a CT does not care what shape the waveform is (``firmware/packages/
metering.yaml``, and the ``inverter_modified_sine`` scenario).

So the hub has to *notice*. The only observable that distinguishes "the house is
on battery" from "the house is on mains" is a disagreement between two
measurements that sit on opposite sides of the changeover contactor:

* ``db.grid_voltage`` -- the mains-side sense, **before** the changeover. It
  reads a true ``0.0 V`` during an outage and is never UNAVAILABLE, because zero
  volts on a dead feed is a measurement and "I do not know" is a different
  claim with a different fix.
* the meters -- **after** the changeover. They still see current flowing.

Mains dead, load flowing: the house is on battery. Nothing else in the system
can tell you that. :meth:`EnergyModule.evaluate` is that inference and
:data:`SupplyMode` is its answer.

Once the mode is INVERTER every number this module produces is derived from
current alone at an assumed 230 V, and is therefore tagged
:data:`~veyviz_agent.types.Confidence.ESTIMATED` -- every one of them, with no
exception anywhere, which ``test_energy_marked_estimated_on_inverter`` proves by
iterating :meth:`EnergyModule.readings`. Rule 5 of the architecture says silence
beats a wrong number; the corollary is that a number that has to be shown at all
must arrive carrying how much it can be trusted.

Two deliberate consequences of estimating from current only:

* The estimate is **apparent** power (VA), not active power (W). Power factor
  cannot be recovered from current alone, and inventing one would be inventing
  precision. VA is the larger figure, so the battery is assumed to drain faster
  than it really will -- the runtime shown is pessimistic, which is the correct
  direction to be wrong in when somebody is deciding whether to start cooking.
* The unit on those readings is ``"VA"`` and not ``"W"``, so the difference
  survives into whatever renders them.

WHAT THIS MODULE NEVER DOES
---------------------------
It never actuates. Not one call to ``agent.command`` appears below, and
``test_energy_module_never_actuates`` inspects the source to prove it. Load
shedding is a *ranking handed to a person*, not a hub that starts opening
contactors: the socket at the top of the list can have an immersion rod or a
CPAP machine in it, and ``rules.py`` refuses to automate sockets for exactly
that reason. During an outage the customer is standing in their own house and is
better placed to choose than we are. We tell them how long they have and which
switch buys the most time.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from veyviz_agent.rules import LoadKind
from veyviz_agent.tariff import (
    CURRENT_ORDER,
    CycleType,
    Phase,
    TariffOrder,
    bill as bill_for_units,
    rupees,
)
from veyviz_agent.types import Alert, AlertTier, Confidence, Reading

__all__ = [
    "SupplyMode",
    "Circuit",
    "ShedLoad",
    "ShedCandidate",
    "BatterySpec",
    "EnergyModule",
    "ASSUMED_VOLTAGE_V",
    "GRID_LIVE_V",
    "LOAD_CURRENT_A",
    "SHED_ORDER",
    "NEVER_SHED",
    "INVERTER_MODE_ALERT",
    "BATTERY_LOW_ALERT",
    "DEFAULT_GRID_VOLTAGE_ENTITY",
    "DEFAULT_GRID_FREQUENCY_ENTITY",
    "DEFAULT_MAIN_CIRCUIT",
    "DEFAULT_TICK_S",
    "DEFAULT_LOW_RUNTIME_MIN",
    "MIN_RUNTIME_LOAD_W",
]

#: The voltage the current-only estimate assumes. Indian LV nominal, and the
#: reference house's ``grid.nominal_voltage``. It is an assumption and it is
#: named here once so that every figure derived from it is traceable to it.
ASSUMED_VOLTAGE_V = 230.0

#: At or above this the mains-side sense is reporting a live feed. Not an
#: invented threshold: ``firmware/packages/db_module.yaml`` sets
#: ``grid_voltage_deadband: 20.0`` and the firmware itself publishes exactly
#: 0.0 below it, because under 20 V the divider is measuring its own noise
#: floor. Using the same number here means the hub and the device agree on what
#: "no mains" means.
GRID_LIVE_V = 20.0

#: Current above which a meter is genuinely seeing a load. The BL0940 package
#: forces anything under 0.02 A to exactly zero (anti-creep), so this sits
#: comfortably above the noise floor -- "the meters still see load" must not be
#: a claim about the meter's own creep.
LOAD_CURRENT_A = 0.05

#: Below this the load is a standby draw, and dividing a battery by it produces
#: a runtime in days that nobody should be shown.
MIN_RUNTIME_LOAD_W = 5.0

#: Mains-side sense on the reference house's DB module.
DEFAULT_GRID_VOLTAGE_ENTITY = "db.grid_voltage"
DEFAULT_GRID_FREQUENCY_ENTITY = "db.grid_frequency"
#: Incomer CT. Matches ``tariff.DEFAULT_ENERGY_ENTITY``'s device and prefix, so
#: the two modules are talking about the same clamp.
DEFAULT_MAIN_CIRCUIT = "db.meter_a"

#: How often to re-evaluate. The meters publish every 10 s; matching that keeps
#: the integrated battery draw aligned with the samples it is integrating.
DEFAULT_TICK_S = 10.0

#: Runtime at which the customer is told the battery is nearly out, in minutes.
#: Long enough to finish what they are doing and shed something.
DEFAULT_LOW_RUNTIME_MIN = 15.0

#: Alert types. Named constants so a rename cannot make an assertion vacuous.
INVERTER_MODE_ALERT = "inverter_mode"
BATTERY_LOW_ALERT = "battery_low"

#: Shed order by kind, most-shed-first. A geyser is 3 kW of water heating that
#: an 800 W inverter cannot carry at all; a light is 9 W and is the thing the
#: customer wants during a power cut. The ordering is by *how little the load is
#: missed per watt saved*, not by watts alone, which is why the pump (750 W)
#: sits above outdoor lighting (15 W) but below the AC.
SHED_ORDER: Tuple[LoadKind, ...] = (
    LoadKind.GEYSER,
    LoadKind.AC,
    LoadKind.PUMP,
    LoadKind.OUTDOOR,
    LoadKind.SOCKET,
    LoadKind.CORRIDOR,
    LoadKind.FAN,
    LoadKind.LIGHT,
)

#: Never appears in a shed ranking, at any position, under any load. A shrine
#: going dark because software suggested it is a different kind of harm, and
#: five watts of LED buys nobody any runtime worth having. ``rules.py`` refuses
#: to automate it; this module refuses even to recommend it.
NEVER_SHED = frozenset({LoadKind.POOJA_LAMP})

_SHED_TIER: Dict[LoadKind, int] = {kind: i for i, kind in enumerate(SHED_ORDER)}


class SupplyMode(str, Enum):
    """What is energising the house, as far as the hub can tell.

    The distinction between :attr:`INVERTER` and :attr:`OUTAGE` is not
    cosmetic: on the inverter there are loads to shed and a battery to budget,
    while in a full outage there is nothing running and nothing to say. The
    distinction between either of those and :attr:`UNKNOWN` is rule 5 -- if the
    mains-side sense itself is not reporting, the hub does not know what is
    happening and must not claim to.
    """

    #: Mains present, waveform is a sinusoid, every register means what the
    #: datasheet says it means.
    GRID = "grid"
    #: Mains dead, load still flowing. The house is on battery: voltage and
    #: power-factor arithmetic is invalid and every figure is estimated.
    INVERTER = "inverter"
    #: Mains dead and nothing is drawing. A dark house.
    OUTAGE = "outage"
    #: The mains-side sense is unavailable, so mains and battery cannot be told
    #: apart. No conclusion is drawn and no number is published.
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Circuit:
    """One metered channel and what it is a meter of.

    Attributes:
        name: unique key, conventionally the entity prefix that identifies it
            on the wire (``"db.meter_a"``, ``"sw_living.meter"``). Two devices
            can both call their meter ``meter_``, so the device name is part of
            the identity.
        current_entity: ``device.entity`` of the RMS current sensor. Required:
            it is the one reading that survives a modified sine wave, and a
            circuit without it cannot be estimated during an outage.
        power_entity: active power in W, valid only on a sinusoid.
        voltage_entity: RMS voltage in V, valid only on a sinusoid.
        energy_entity: cumulative kWh.
        room: room this circuit feeds, for display.
        kind: what sort of load, for the shed ranking.
        main: True for the incomer. Everything else is downstream of it, which
            is what makes the unattributed remainder meaningful.
        switch_entity: what a person would switch to kill this circuit. Carried
            for display only -- this module never sends a command.
        rated_w: nameplate watts, used only when the circuit is unmetered.
        label: customer-facing name. Defaults to :attr:`name`.
    """

    name: str
    current_entity: str
    power_entity: Optional[str] = None
    voltage_entity: Optional[str] = None
    energy_entity: Optional[str] = None
    room: Optional[str] = None
    kind: Optional[LoadKind] = None
    main: bool = False
    switch_entity: Optional[str] = None
    rated_w: Optional[float] = None
    label: str = ""

    @property
    def title(self) -> str:
        return self.label or self.name


@dataclass(frozen=True)
class ShedLoad:
    """One switchable load that could be recommended for shedding.

    Attributes:
        name: unique key.
        kind: decides where it falls in :data:`SHED_ORDER`, and whether it may
            be recommended at all -- see :data:`NEVER_SHED`.
        label: customer-facing name.
        rated_w: nameplate watts, used when the load has no meter of its own.
        circuit: circuit whose measurement is this load's, when the load is
            alone on that circuit. Measured beats nameplate.
        switch_entity: the entity a person would switch. Display only.
        room: for display.
        essential: never recommended. A CPAP machine, an oxygen concentrator, a
            fish tank pump -- the customer declares these at install and the
            hub does not second-guess them.
    """

    name: str
    kind: Optional[LoadKind] = None
    label: str = ""
    rated_w: Optional[float] = None
    circuit: Optional[str] = None
    switch_entity: Optional[str] = None
    room: Optional[str] = None
    essential: bool = False

    @property
    def title(self) -> str:
        return self.label or self.name


@dataclass(frozen=True)
class ShedCandidate:
    """A load worth switching off, and what switching it off buys.

    This is a recommendation to a human being. There is deliberately no
    ``apply()`` and no entity command anywhere in this module -- see the module
    docstring.

    Attributes:
        load: the load being recommended.
        watts: its estimated draw. ESTIMATED whenever the house is on battery,
            because everything is.
        rank: 1 for "switch this off first".
        minutes_gained: extra battery runtime from shedding this load alone.
        runtime_after_min: runtime if this load and every higher-ranked one are
            shed. Cumulative, so a customer can stop reading when the number is
            big enough.
        reason: one line of plain language.
    """

    load: ShedLoad
    watts: Reading
    rank: int
    minutes_gained: Optional[float]
    runtime_after_min: Optional[float]
    reason: str

    def as_dict(self) -> Dict[str, Any]:
        return {
            "load": self.load.name,
            "label": self.load.title,
            "room": self.load.room,
            "kind": None if self.load.kind is None else self.load.kind.value,
            "switch_entity": self.load.switch_entity,
            "rank": self.rank,
            "watts": None if self.watts.value is None else round(self.watts.value, 1),
            "watts_confidence": self.watts.confidence.value,
            "watts_unit": self.watts.unit,
            "minutes_gained": (
                None if self.minutes_gained is None else round(self.minutes_gained, 1)
            ),
            "runtime_after_min": (
                None
                if self.runtime_after_min is None
                else round(self.runtime_after_min, 1)
            ),
            "reason": self.reason,
            # Stated in the payload rather than assumed by the reader: nothing
            # here is going to happen unless a person makes it happen.
            "advisory_only": True,
        }


@dataclass(frozen=True)
class BatterySpec:
    """The inverter's battery, as far as anyone has told the hub.

    A cheap home inverter publishes nothing over any bus. There is no state of
    charge to read, no battery voltage entity, no runtime estimate -- which is
    precisely why :meth:`EnergyModule.battery_runtime` is ESTIMATED rather than
    MEASURED, and why an unconfigured battery yields UNKNOWN rather than a
    plausible-looking number.

    Attributes:
        usable_wh: usable energy at full charge, in watt-hours, after the
            inverter's own cut-off. ``0.0`` means nobody has told us, and the
            runtime is then unknown.
        efficiency: DC-to-AC conversion efficiency. Battery watt-hours are
            drawn faster than load watt-hours by this factor.
        max_output_w: continuous rating. Exceeding it trips the inverter
            outright, which is a different and more urgent problem than running
            the battery down.
        recharge_w: assumed charging rate on mains. Used to carry state forward
            across the second cut of an afternoon -- a battery that has been
            back on mains for six minutes is not full again.
        reserve_fraction: fraction of :attr:`usable_wh` held back from the
            runtime figure, for customers who would rather be told less.
    """

    usable_wh: float = 0.0
    efficiency: float = 0.85
    max_output_w: Optional[float] = None
    recharge_w: float = 150.0
    reserve_fraction: float = 0.0

    @property
    def budget_wh(self) -> float:
        """Watt-hours the runtime figure is allowed to spend."""
        return max(0.0, self.usable_wh * (1.0 - self.reserve_fraction))

    @property
    def known(self) -> bool:
        return self.budget_wh > 0.0


# --------------------------------------------------------------------- helpers


def _number(value: Any) -> Optional[float]:
    """A finite float, or ``None`` for anything that is not a usable reading.

    ``sim.esphome_api.UNAVAILABLE`` raises on ``__float__`` rather than
    converting, so it lands here as "no reading" -- which is the entire point of
    the sentinel. ``bool`` is excluded because a switch state is not a
    measurement, and NaN because ESPHome uses it to mean missing.
    """
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _kind(value: Any) -> Optional[LoadKind]:
    """Parse a load kind from config, or ``None`` when it is not stated."""
    if value is None or isinstance(value, LoadKind):
        return value
    text = str(value).strip().lower()
    for member in LoadKind:
        if member.value == text:
            return member
    return None


class EnergyModule:
    """Attribution, cost, and the inverter.

    Registered like any other module::

        agent.register("energy", EnergyModule.from_config(config))

    Reads meters over the API and nothing else. Never commands anything.

    Args:
        circuits: metered channels. Empty means "discover them from what the
            devices published at attach", which is what a stock install does.
        loads: switchable loads for the shed ranking. Empty falls back to
            ranking the circuits themselves.
        battery: the inverter's battery, if anyone has specified one.
        grid_voltage_entity: the mains-side sense, before the changeover. This
            single entity is what makes inverter detection possible.
        grid_frequency_entity: corroborating evidence; UNAVAILABLE with no
            mains, which is a second signature of the same event.
        main_circuit: name of the incomer circuit.
        tick_s: how often to re-evaluate and integrate the battery draw.
        low_runtime_min: runtime at which the customer is told.
        assumed_voltage: the voltage the current-only estimate assumes.
        order, cycle, phase: tariff context for :meth:`cost_attribution`, used
            only when no ``tariff`` module is registered on the agent.
    """

    #: Injected by ``agent.register``.
    agent: Any = None

    def __init__(
        self,
        *,
        circuits: Sequence[Circuit] = (),
        loads: Sequence[ShedLoad] = (),
        battery: Optional[BatterySpec] = None,
        grid_voltage_entity: str = DEFAULT_GRID_VOLTAGE_ENTITY,
        grid_frequency_entity: str = DEFAULT_GRID_FREQUENCY_ENTITY,
        main_circuit: str = DEFAULT_MAIN_CIRCUIT,
        tick_s: float = DEFAULT_TICK_S,
        low_runtime_min: float = DEFAULT_LOW_RUNTIME_MIN,
        assumed_voltage: float = ASSUMED_VOLTAGE_V,
        order: TariffOrder = CURRENT_ORDER,
        cycle: CycleType = CycleType.MONTHLY,
        phase: Phase = Phase.SINGLE,
    ) -> None:
        self.circuits: List[Circuit] = list(circuits)
        self.loads: List[ShedLoad] = list(loads)
        self.battery = battery or BatterySpec()
        self.grid_voltage_entity = grid_voltage_entity
        self.grid_frequency_entity = grid_frequency_entity
        self.main_circuit = main_circuit
        self.tick_s = float(tick_s)
        self.low_runtime_min = float(low_runtime_min)
        self.assumed_voltage = float(assumed_voltage)
        self.order = order
        self.cycle = cycle
        self.phase = phase

        self.mode: SupplyMode = SupplyMode.UNKNOWN
        self.mode_reason: str = "no reading from the mains-side sense yet"
        #: Cumulative seconds the house has spent off grid metering. The gap a
        #: bill reconciliation needs the boundaries of.
        self.unmetered_s: float = 0.0
        #: Closed inverter episodes, oldest first.
        self.episodes: List[Dict[str, Any]] = []

        self._tick_handle: Any = None
        self._watched: frozenset[str] = frozenset()
        self._counters: Dict[str, float] = {}
        self._kwh: Dict[str, float] = {}
        self._battery_wh_drawn = 0.0
        self._inverter_started_at: Optional[datetime] = None
        self._inverter_ended_at: Optional[datetime] = None
        self._last_sample_at: Optional[datetime] = None
        self._announced_inverter = False
        self._announced_low = False

    # ------------------------------------------------------------- assembly

    @classmethod
    def from_config(cls, config: Mapping[str, Any], **kwargs: Any) -> "EnergyModule":
        """Build from a site config.

        The shape, which is the hub's own::

            energy:
              main_circuit: db.meter_a
              grid_voltage_entity: db.grid_voltage
              circuits:
                - name: db.meter_b
                  current_entity: db.meter_b_current
                  power_entity: db.meter_b_power
                  energy_entity: db.meter_b_energy
                  kind: geyser
                  room: bath1
              loads:
                - name: geyser
                  kind: geyser
                  rated_w: 3000
                  circuit: db.meter_b
                  switch_entity: db.relay1
              battery:
                usable_wh: 1200
                efficiency: 0.85
                max_output_w: 800

        Everything is optional. An install that states nothing gets circuits
        discovered from the devices' own entity lists and a battery of unknown
        size, which produces an honest UNKNOWN runtime rather than a guess.
        """
        section: Mapping[str, Any] = dict(config.get("energy") or {})

        circuits = [_circuit_from_config(row) for row in section.get("circuits") or []]
        loads = [_load_from_config(row) for row in section.get("loads") or []]

        battery_cfg = section.get("battery")
        battery = None
        if battery_cfg:
            battery = BatterySpec(
                usable_wh=float(battery_cfg.get("usable_wh", 0.0) or 0.0),
                efficiency=float(battery_cfg.get("efficiency", 0.85) or 0.85),
                max_output_w=(
                    None
                    if battery_cfg.get("max_output_w") is None
                    else float(battery_cfg["max_output_w"])
                ),
                recharge_w=float(battery_cfg.get("recharge_w", 150.0) or 150.0),
                reserve_fraction=float(battery_cfg.get("reserve_fraction", 0.0) or 0.0),
            )

        kwargs.setdefault("circuits", circuits)
        kwargs.setdefault("loads", loads)
        if battery is not None:
            kwargs.setdefault("battery", battery)
        for key in (
            "grid_voltage_entity",
            "grid_frequency_entity",
            "main_circuit",
        ):
            if section.get(key) is not None:
                kwargs.setdefault(key, str(section[key]))
        for key in ("tick_s", "low_runtime_min", "assumed_voltage"):
            if section.get(key) is not None:
                kwargs.setdefault(key, float(section[key]))
        return cls(**kwargs)

    # ------------------------------------------------------- module protocol

    def start(self) -> None:
        """Discover circuits if none were configured, then arm the tick."""
        if self.agent is None:
            return
        if not self.circuits:
            self.circuits = self.discover_circuits()
        self._rebuild_watch_set()
        self._last_sample_at = self.agent.clock.now
        if self.tick_s > 0.0 and self._tick_handle is None:
            self._tick_handle = self.agent.every(self.tick_s, self.tick, name="energy")
        self.tick()

    def stop(self) -> None:
        """Cancel the tick. Accumulated state survives, because a hub restart
        is not a new billing cycle and not a new outage."""
        clock = getattr(self.agent, "clock", None)
        if clock is not None and self._tick_handle is not None:
            clock.cancel(self._tick_handle)
        self._tick_handle = None

    def on_state(self, key: str, value: Any) -> None:
        """React to a pushed meter or grid-sense reading.

        Pushes are what make inverter detection fast: ``grid_voltage`` going to
        zero arrives as a state message, and the mode changes on that message
        rather than up to ten seconds later on the next tick.
        """
        if key not in self._watched:
            return
        if key.endswith("_energy"):
            self._read_counter(key, value)
        self.evaluate()

    def tick(self) -> None:
        """Poll, integrate and re-evaluate.

        Polling as well as listening is not belt-and-braces: a hub that
        restarts mid-outage has no pushes to catch up on, and the energy
        counters must be re-anchored against the meters' own totals.
        """
        if self.agent is None:
            return
        for circuit in self.circuits:
            if circuit.energy_entity:
                self._read_counter(
                    circuit.energy_entity, self.agent.state_of(circuit.energy_entity)
                )
        self.evaluate()

    # ------------------------------------------------------------- discovery

    def discover_circuits(self) -> List[Circuit]:
        """Build the circuit list from what the devices said they have.

        The hub may only read what arrives over the API, and ``agent.entities``
        is exactly that: the entity lists the devices published at attach. Any
        ``<prefix>_current`` sensor is a metered channel, and its siblings are
        whichever of ``<prefix>_voltage``, ``_power`` and ``_energy`` the same
        device also published.

        Current is the anchor rather than power on purpose: on the inverter the
        power entity goes UNAVAILABLE and current does not, so a circuit list
        keyed on power would shrink at precisely the moment it is needed.
        """
        entities: Mapping[str, str] = getattr(self.agent, "entities", {}) or {}
        found: List[Circuit] = []
        for key in sorted(entities):
            if not key.endswith("_current"):
                continue
            prefix = key[: -len("_current")]
            found.append(
                Circuit(
                    name=prefix,
                    current_entity=key,
                    power_entity=self._if_present(entities, f"{prefix}_power"),
                    voltage_entity=self._if_present(entities, f"{prefix}_voltage"),
                    energy_entity=self._if_present(entities, f"{prefix}_energy"),
                    main=prefix == self.main_circuit,
                )
            )
        return found

    @staticmethod
    def _if_present(entities: Mapping[str, str], key: str) -> Optional[str]:
        return key if key in entities else None

    def _rebuild_watch_set(self) -> None:
        watched = {self.grid_voltage_entity, self.grid_frequency_entity}
        for circuit in self.circuits:
            for entity in (
                circuit.current_entity,
                circuit.power_entity,
                circuit.voltage_entity,
                circuit.energy_entity,
            ):
                if entity:
                    watched.add(entity)
        self._watched = frozenset(watched)

    def circuit(self, name: str) -> Optional[Circuit]:
        """The circuit with this name, or None."""
        for circuit in self.circuits:
            if circuit.name == name:
                return circuit
        return None

    @property
    def main(self) -> Optional[Circuit]:
        """The incomer, by the ``main`` flag or by name."""
        for circuit in self.circuits:
            if circuit.main:
                return circuit
        return self.circuit(self.main_circuit)

    # ------------------------------------------------------- mode detection

    def grid_voltage(self) -> Reading:
        """The mains-side sense, before the changeover.

        MEASURED even when it reads zero, and especially then: zero volts on a
        dead utility feed is a true measurement by a powered, working sense
        circuit. Calling it estimated or unknown would throw away the one
        observable the rest of this module is built on.
        """
        now = self._now()
        value = _number(self._state(self.grid_voltage_entity))
        if value is None:
            return Reading.unknown(at=now)
        return Reading(value=value, confidence=Confidence.MEASURED, at=now, unit="V")

    def load_seen(self) -> bool:
        """Whether any meter is reporting current above the anti-creep floor."""
        for circuit in self.circuits:
            current = _number(self._state(circuit.current_entity))
            if current is not None and current > LOAD_CURRENT_A:
                return True
            power = _number(self._state(circuit.power_entity))
            if power is not None and power > 1.0:
                return True
        return False

    def meters_reporting(self) -> bool:
        """Whether any meter is publishing anything at all.

        A node is powered from the circuit it switches. If a meter is talking
        while the mains-side sense reads zero, something is carrying that node,
        and the only something in the house is the inverter.
        """
        for circuit in self.circuits:
            for entity in (circuit.current_entity, circuit.power_entity):
                if entity and _number(self._state(entity)) is not None:
                    return True
        return False

    def detect_mode(self) -> Tuple[SupplyMode, str]:
        """Decide what is energising the house, and say why.

        The reason string is returned alongside the mode because this inference
        is the one a support call will be about, and "inverter" on its own is
        not something anyone can check.
        """
        grid = self.grid_voltage()
        if not grid.known or grid.value is None:
            return (
                SupplyMode.UNKNOWN,
                "the mains-side sense is not reporting, so mains and battery "
                "cannot be told apart",
            )
        if grid.value >= GRID_LIVE_V:
            return (
                SupplyMode.GRID,
                f"mains present at {grid.value:.0f} V",
            )
        if self.load_seen():
            return (
                SupplyMode.INVERTER,
                f"mains reads {grid.value:.1f} V while the meters still see "
                "current: the house is on battery",
            )
        if self.meters_reporting():
            return (
                SupplyMode.INVERTER,
                f"mains reads {grid.value:.1f} V but the metering nodes are "
                "still powered, so something is carrying them",
            )
        return (
            SupplyMode.OUTAGE,
            f"mains reads {grid.value:.1f} V and nothing is drawing",
        )

    @property
    def estimating(self) -> bool:
        """Whether every published figure is currently an estimate.

        True off the grid. Voltage and power-factor arithmetic is invalid on a
        modified sine wave, so anything derived from it is an assumption made
        visible rather than a measurement.
        """
        return self.mode in (SupplyMode.INVERTER, SupplyMode.OUTAGE)

    @property
    def confidence(self) -> Confidence:
        """The confidence every reading below carries right now."""
        if self.mode is SupplyMode.GRID:
            return Confidence.MEASURED
        if self.estimating:
            return Confidence.ESTIMATED
        return Confidence.UNKNOWN

    # ------------------------------------------------------------ evaluation

    def evaluate(self) -> SupplyMode:
        """Re-detect the mode, integrate the battery, and alert if needed."""
        if self.agent is None:
            return self.mode
        now = self._now()
        mode, reason = self.detect_mode()
        previous = self.mode
        self.mode, self.mode_reason = mode, reason

        self._integrate(now)

        if mode is not previous:
            self._on_mode_change(previous, mode, now)
        if mode is SupplyMode.INVERTER:
            self._maybe_warn_low_battery(now)
        self._record(now)
        return mode

    def _on_mode_change(
        self, previous: SupplyMode, mode: SupplyMode, now: datetime
    ) -> None:
        """Open or close an inverter episode and tell the store about it."""
        store = getattr(self.agent, "store", None)
        if mode is SupplyMode.INVERTER and previous is not SupplyMode.INVERTER:
            self._begin_episode(now)
            if store is not None and hasattr(store, "log_event"):
                store.log_event(
                    "energy.inverter_started",
                    now,
                    reason=self.mode_reason,
                    battery_wh_drawn=round(self._battery_wh_drawn, 2),
                )
            self._announce_inverter(now)
        elif previous is SupplyMode.INVERTER and mode is not SupplyMode.INVERTER:
            self._end_episode(now, store)

        if store is not None and hasattr(store, "log_event"):
            store.log_event(
                "energy.supply_mode",
                now,
                mode=mode.value,
                previous=previous.value,
                reason=self.mode_reason,
            )

    def _begin_episode(self, now: datetime) -> None:
        """Start counting a stretch on battery.

        The battery is not assumed full: whatever was drawn during an earlier
        cut this afternoon is carried forward, less whatever the charger has
        put back at :attr:`BatterySpec.recharge_w` since. Kerala cuts arrive in
        pairs, and a hub that reset to "full" between them would tell somebody
        they had ninety minutes when they had twenty.
        """
        if self._inverter_ended_at is not None and self._battery_wh_drawn > 0.0:
            hours = max(
                0.0, (now - self._inverter_ended_at).total_seconds() / 3600.0
            )
            recovered = self.battery.recharge_w * hours
            self._battery_wh_drawn = max(0.0, self._battery_wh_drawn - recovered)
        else:
            self._battery_wh_drawn = 0.0
        self._inverter_started_at = now
        self._announced_inverter = False
        self._announced_low = False

    def _end_episode(self, now: datetime, store: Any) -> None:
        started = self._inverter_started_at
        duration = 0.0 if started is None else (now - started).total_seconds()
        episode = {
            "started_at": started,
            "ended_at": now,
            "duration_s": duration,
            "battery_wh_drawn": round(self._battery_wh_drawn, 2),
            "unmetered_s": round(duration, 1),
        }
        self.episodes.append(episode)
        self._inverter_ended_at = now
        self._inverter_started_at = None
        if store is not None and hasattr(store, "log_event"):
            # The gap has two ends on purpose. A missing interval whose
            # boundaries had to be inferred from absent readings is a gap
            # nobody reconciles against a KSEB bill.
            store.log_event(
                "energy.inverter_ended",
                now,
                duration_s=round(duration, 1),
                battery_wh_drawn=round(self._battery_wh_drawn, 2),
            )

    def _integrate(self, now: datetime) -> None:
        """Advance the battery draw and the unmetered-time counter.

        Left-hand rectangle rule over the interval since the last sample: the
        load is whatever it was measured to be at the start of the interval.
        With a ten-second tick against loads that change in steps, the error is
        one tick of one switching event, which is far below the uncertainty
        already carried by assuming 230 V.
        """
        last = self._last_sample_at
        self._last_sample_at = now
        if last is None:
            return
        dt = (now - last).total_seconds()
        if dt <= 0.0:
            return
        if not self.estimating:
            # An UNKNOWN supply does not extend the metering gap. Losing the
            # mains-side sense on a perfectly good mains leaves the BL0940s
            # integrating correctly, and counting that time as unmetered would
            # put a hole in a bill reconciliation that never existed.
            return
        self.unmetered_s += dt
        if self.mode is not SupplyMode.INVERTER:
            return
        load = self.house_power().value
        if load is None or load <= 0.0:
            return
        efficiency = max(0.05, min(1.0, self.battery.efficiency))
        self._battery_wh_drawn += (load / efficiency) * (dt / 3600.0)

    def _record(self, now: datetime) -> None:
        """Write the house figure to the store, labelled with its confidence.

        Recorded in both modes -- an outage is part of the history somebody
        will want to look at -- but the series names differ so that an
        estimated watt-hour can never be averaged in with a measured one.
        """
        store = getattr(self.agent, "store", None)
        if store is None or not hasattr(store, "record"):
            return
        power = self.house_power()
        if power.value is None:
            return
        series = (
            "energy.house_power"
            if power.confidence is Confidence.MEASURED
            else "energy.house_power_estimated"
        )
        store.record(series, power.value, now, mode=self.mode.value)

    # ---------------------------------------------------------- measurement

    def circuit_power(self, name: str) -> Reading:
        """Power on one circuit.

        On the grid this is the meter's active power in watts, MEASURED. Off
        it, the meter's power register is arithmetic performed on a false
        premise, so the figure is rebuilt from current alone at the assumed
        voltage and returned as apparent power in VA, ESTIMATED.
        """
        circuit = self.circuit(name)
        if circuit is None:
            return Reading.unknown(at=self._now())
        return self._power_of(circuit)

    def _power_of(self, circuit: Circuit) -> Reading:
        now = self._now()
        if self.mode is SupplyMode.GRID:
            watts = _number(self._state(circuit.power_entity))
            if watts is not None:
                return Reading(
                    value=watts, confidence=Confidence.MEASURED, at=now, unit="W"
                )
            # A meter that has dropped its power register while the mains is up
            # is a meter with a problem, not a house on battery. Estimating
            # from current is still better than silence, and it is still an
            # estimate, so it is labelled as one.
        current = _number(self._state(circuit.current_entity))
        if current is None:
            return Reading.unknown(at=now)
        return Reading(
            value=current * self.assumed_voltage,
            confidence=Confidence.ESTIMATED,
            at=now,
            unit="VA",
        )

    def circuit_current(self, name: str) -> Reading:
        """RMS current on one circuit.

        Current survives a modified sine wave -- a shunt measurement does not
        care about waveform shape -- but it is reported as ESTIMATED off the
        grid all the same, because everything is, and a mixed table where one
        row is measured and the rest are not is a table that gets misread.
        """
        circuit = self.circuit(name)
        now = self._now()
        if circuit is None:
            return Reading.unknown(at=now)
        current = _number(self._state(circuit.current_entity))
        if current is None:
            return Reading.unknown(at=now)
        return Reading(value=current, confidence=self.confidence, at=now, unit="A")

    def house_power(self) -> Reading:
        """Total draw, from the incomer if there is one.

        Falling back to the sum of the sub-circuits is marked ESTIMATED even on
        the grid: the sum of the metered circuits is not the house, it is the
        metered part of the house, and the fridge on an unmetered spur is
        exactly the load a customer would notice missing.
        """
        now = self._now()
        main = self.main
        if main is not None:
            reading = self._power_of(main)
            if reading.value is not None:
                return reading
        total = 0.0
        seen = False
        for circuit in self.circuits:
            if circuit.main:
                continue
            value = self._power_of(circuit).value
            if value is not None:
                total += value
                seen = True
        if not seen:
            return Reading.unknown(at=now)
        return Reading(
            value=total,
            confidence=Confidence.ESTIMATED,
            at=now,
            unit="VA" if self.estimating else "W",
        )

    def unattributed_power(self) -> Reading:
        """What the incomer sees that no sub-meter accounts for.

        Always ESTIMATED. It is a difference between two measurements taken by
        different chips at slightly different instants, floored at zero, and a
        floored difference is a derived quantity however good its inputs were.
        """
        now = self._now()
        main = self.main
        if main is None:
            return Reading.unknown(at=now)
        total = self._power_of(main).value
        if total is None:
            return Reading.unknown(at=now)
        attributed = 0.0
        for circuit in self.circuits:
            if circuit.main:
                continue
            value = self._power_of(circuit).value
            if value is not None:
                attributed += value
        return Reading(
            value=max(0.0, total - attributed),
            confidence=Confidence.ESTIMATED,
            at=now,
            unit="VA" if self.estimating else "W",
        )

    def attribution(self) -> Dict[str, Reading]:
        """Power per circuit plus the unattributed remainder."""
        out: Dict[str, Reading] = {}
        for circuit in self.circuits:
            if circuit.main:
                continue
            out[circuit.name] = self._power_of(circuit)
        out["unattributed"] = self.unattributed_power()
        return out

    # --------------------------------------------------------------- energy

    def _read_counter(self, key: str, value: Any) -> None:
        """Fold one cumulative kWh counter reading in.

        Only ever called on the grid path by :meth:`energy_kwh`'s callers; a
        counter that stops advancing on the inverter simply contributes nothing,
        which is the truth. A negative delta means the node rebooted and its
        accumulator restarted at zero, so the new reading *is* the energy since
        the reset -- differencing across it would subtract somebody's month.
        """
        reading = _number(value)
        if reading is None:
            return
        previous = self._counters.get(key)
        self._counters[key] = reading
        if previous is None:
            return
        delta = reading - previous
        if delta < 0.0:
            delta = max(reading, 0.0)
        if delta <= 0.0:
            return
        self._kwh[key] = self._kwh.get(key, 0.0) + delta

    def energy_kwh(self, name: str) -> Reading:
        """Energy accrued on one circuit since the hub started watching it.

        UNKNOWN off the grid, and that is the point: during an outage the
        customer does not want a kWh figure, the meter cannot integrate one,
        and the energy that *is* flowing came out of a battery that KSEB billed
        months ago. A number here would be wrong in both directions at once.
        """
        now = self._now()
        if self.mode is not SupplyMode.GRID:
            return Reading.unknown(at=now)
        circuit = self.circuit(name)
        if circuit is None or not circuit.energy_entity:
            return Reading.unknown(at=now)
        value = self._kwh.get(circuit.energy_entity)
        if value is None:
            return Reading.unknown(at=now)
        return Reading(
            value=value, confidence=Confidence.MEASURED, at=now, unit="kWh"
        )

    def house_energy_kwh(self) -> Reading:
        """Energy through the incomer since the hub started watching."""
        main = self.main
        if main is None:
            return Reading.unknown(at=self._now())
        return self.energy_kwh(main.name)

    # ----------------------------------------------------------------- cost

    def cost_attribution(self) -> Dict[str, Any]:
        """Per-circuit rupees, as a share of the whole bill.

        There is no per-circuit rate under a telescopic tariff and it is worth
        being blunt about why: the price of a unit depends on how many units
        the *house* used this cycle, so the geyser's "rate" changes when the AC
        runs. The only defensible attribution is proportional -- each circuit
        carries its share of the one bill the household will actually receive.

        Uses the registered ``tariff`` module's cycle total when there is one,
        so the two modules cannot disagree about how many units have been used.

        Returns:
            ``{"units", "energy_charge_inr", "circuits": {...}, "confidence",
            "disclosure"}``. Empty of rupees when nothing has been metered yet.
        """
        tariff = self._tariff_module()
        if tariff is not None:
            units_float = float(tariff.units_so_far)
            billed = tariff.final_bill()
        else:
            main = self.main
            units_float = 0.0
            if main is not None and main.energy_entity:
                units_float = self._kwh.get(main.energy_entity, 0.0)
            billed = bill_for_units(
                int(round(units_float)), self.order, self.cycle, self.phase
            )

        charge = float(rupees(billed.energy_charge))
        shares: Dict[str, Any] = {}
        metered = {
            circuit.name: self._kwh.get(circuit.energy_entity, 0.0)
            for circuit in self.circuits
            if not circuit.main and circuit.energy_entity
        }
        measured_total = sum(metered.values())
        for name, kwh in sorted(metered.items()):
            share = (kwh / measured_total) if measured_total > 0.0 else 0.0
            shares[name] = {
                "kwh": round(kwh, 3),
                "share": round(share, 4),
                "rupees": round(charge * share, 2),
            }
        return {
            "units": round(units_float, 3),
            "energy_charge_inr": charge,
            "circuits": shares,
            # A bill missing its Grade C components is an estimate and says so.
            "confidence": billed.confidence.value,
            "disclosure": billed.disclosure(),
            "order_ref": billed.order_ref,
        }

    def _tariff_module(self) -> Any:
        modules = getattr(self.agent, "modules", None) or {}
        module = modules.get("tariff")
        if module is None:
            return None
        if not hasattr(module, "units_so_far") or not hasattr(module, "final_bill"):
            return None
        return module

    # -------------------------------------------------------------- battery

    def battery_remaining_wh(self) -> Reading:
        """Watt-hours believed left in the battery.

        ESTIMATED, always, and UNKNOWN when nobody has told the hub how big the
        battery is. A cheap inverter publishes no state of charge over any bus,
        so this is a budget being run down by integration rather than a
        measurement being read -- which is exactly the kind of number that must
        never be presented as measured.
        """
        now = self._now()
        if not self.battery.known or self.mode is not SupplyMode.INVERTER:
            return Reading.unknown(at=now)
        remaining = max(0.0, self.battery.budget_wh - self._battery_wh_drawn)
        return Reading(
            value=remaining, confidence=Confidence.ESTIMATED, at=now, unit="Wh"
        )

    def battery_fraction(self) -> Reading:
        """Fraction of the battery budget left, 0.0 to 1.0."""
        now = self._now()
        remaining = self.battery_remaining_wh()
        if remaining.value is None or self.battery.budget_wh <= 0.0:
            return Reading.unknown(at=now)
        return Reading(
            value=remaining.value / self.battery.budget_wh,
            confidence=Confidence.ESTIMATED,
            at=now,
        )

    def runtime_at_load(self, load_w: Optional[float]) -> Optional[float]:
        """Minutes the battery would last at ``load_w``, or None.

        None rather than a large number when the load is negligible: a house
        drawing four watts would show a runtime in days, which is arithmetic
        rather than advice.
        """
        if load_w is None or load_w < MIN_RUNTIME_LOAD_W:
            return None
        remaining = self.battery_remaining_wh().value
        if remaining is None:
            return None
        efficiency = max(0.05, min(1.0, self.battery.efficiency))
        draw_w = load_w / efficiency
        if draw_w <= 0.0:
            return None
        return (remaining / draw_w) * 60.0

    def battery_runtime(self) -> Reading:
        """Minutes of battery left at the present load.

        This is the number the customer actually wants during a power cut, and
        every input to it is an assumption: the battery's size comes from the
        install survey, its charge from integrating an estimate, and the load
        from current at an assumed 230 V. ESTIMATED is not a formality here.
        """
        now = self._now()
        minutes = self.runtime_at_load(self.house_power().value)
        if minutes is None:
            return Reading.unknown(at=now)
        return Reading(
            value=minutes, confidence=Confidence.ESTIMATED, at=now, unit="min"
        )

    @property
    def overloaded(self) -> bool:
        """Whether the load exceeds the inverter's continuous rating.

        A different and more urgent problem than a flat battery: the inverter
        trips on overload in seconds, and the house goes dark with charge still
        in the cells.
        """
        rating = self.battery.max_output_w
        load = self.house_power().value
        return bool(rating and load is not None and load > rating)

    # ---------------------------------------------------------- load shedding

    def shed_plan(self) -> List[ShedCandidate]:
        """What to switch off, in order, and what each one buys.

        A recommendation, never an action. The ordering is by kind first --
        :data:`SHED_ORDER`, roughly "how little is this missed per watt saved"
        -- and by measured draw within a kind. The pooja lamp is not in the
        list at any position, and neither is anything the customer declared
        essential.
        """
        candidates: List[Tuple[int, float, ShedLoad, Reading]] = []
        for load in self._shed_loads():
            if load.essential or (load.kind is not None and load.kind in NEVER_SHED):
                continue
            watts = self._load_watts(load)
            if watts.value is None or watts.value <= 0.0:
                # Nothing observable to switch off. Telling somebody to turn
                # off a load the hub cannot see running wastes the one piece of
                # attention it has during an outage.
                continue
            tier = _SHED_TIER.get(load.kind, len(SHED_ORDER)) if load.kind else len(
                SHED_ORDER
            )
            candidates.append((tier, -watts.value, load, watts))

        candidates.sort(key=lambda row: (row[0], row[1], row[2].name))

        house = self.house_power().value
        now_runtime = self.runtime_at_load(house)
        plan: List[ShedCandidate] = []
        shed_so_far = 0.0
        for index, (_tier, _negative, load, watts) in enumerate(candidates, start=1):
            assert watts.value is not None  # filtered above
            alone = (
                self.runtime_at_load(house - watts.value) if house is not None else None
            )
            gained = (
                None
                if alone is None or now_runtime is None
                else max(0.0, alone - now_runtime)
            )
            shed_so_far += watts.value
            cumulative = (
                self.runtime_at_load(house - shed_so_far)
                if house is not None
                else None
            )
            plan.append(
                ShedCandidate(
                    load=load,
                    watts=watts,
                    rank=index,
                    minutes_gained=gained,
                    runtime_after_min=cumulative,
                    reason=self._shed_reason(load, watts, gained),
                )
            )
        return plan

    def _shed_reason(
        self, load: ShedLoad, watts: Reading, gained: Optional[float]
    ) -> str:
        value = watts.value or 0.0
        unit = watts.unit or "W"
        parts = [f"{load.title} is drawing about {value:.0f} {unit}"]
        if self.overloaded and load.kind in (
            LoadKind.GEYSER,
            LoadKind.AC,
            LoadKind.PUMP,
        ):
            # Said first, because it is the more urgent of the two facts: an
            # inverter over its rating trips in seconds with charge still in
            # the cells, and a runtime figure alone would quietly imply the
            # customer had those minutes to spend.
            parts.append(
                "more than the inverter can carry -- it will trip before the "
                "battery runs out"
            )
        if gained is not None:
            parts.append(f"switching it off adds about {gained:.0f} minutes")
        return "; ".join(parts) + "."

    def _shed_loads(self) -> List[ShedLoad]:
        """Configured loads, or the circuits themselves when none are configured.

        The fallback matters: an install where nobody filled in the load
        inventory still has metered circuits, and ranking those by draw is far
        more useful than an empty list at the moment the lights go out.
        """
        if self.loads:
            return list(self.loads)
        fallback: List[ShedLoad] = []
        for circuit in self.circuits:
            if circuit.main:
                continue
            fallback.append(
                ShedLoad(
                    name=circuit.name,
                    kind=circuit.kind,
                    label=circuit.title,
                    rated_w=circuit.rated_w,
                    circuit=circuit.name,
                    switch_entity=circuit.switch_entity,
                    room=circuit.room,
                )
            )
        return fallback

    def _load_watts(self, load: ShedLoad) -> Reading:
        """What this load is drawing: measured if it can be, nameplate if not."""
        now = self._now()
        if load.circuit:
            reading = self.circuit_power(load.circuit)
            if reading.value is not None:
                return reading
        if load.rated_w is None:
            return Reading.unknown(at=now)
        if load.switch_entity is not None:
            state = self._state(load.switch_entity)
            if state is not True:
                # Off, or unknown. Either way there is nothing to recommend:
                # "switch off the geyser" to somebody whose geyser is already
                # off is how an outage screen loses its credibility.
                return Reading.unknown(at=now)
        return Reading(
            value=float(load.rated_w),
            confidence=Confidence.ESTIMATED,
            at=now,
            unit="VA" if self.estimating else "W",
        )

    # --------------------------------------------------------------- alerts

    def _announce_inverter(self, now: datetime) -> None:
        """Tell the app the house is on battery, once per episode.

        INFORMATIONAL, deliberately. A person standing in a house whose mains
        has just failed does not need a push notification telling them so, and
        the two-per-month cap on non-critical pushes exists to protect the
        alerts that do need to interrupt somebody. This lands in the in-app log
        and on the local WebSocket, where the app can show a live runtime that
        no notification could keep up with anyway.
        """
        if self._announced_inverter:
            return
        self._announced_inverter = True
        runtime = self.battery_runtime()
        plan = self.shed_plan()
        detail: Dict[str, Any] = {
            "mode": self.mode.value,
            "reason": self.mode_reason,
            "confidence": Confidence.ESTIMATED.value,
            "assumed_voltage_v": self.assumed_voltage,
            "runtime_min": None if runtime.value is None else round(runtime.value, 1),
            "shed": [candidate.as_dict() for candidate in plan[:3]],
            "overloaded": self.overloaded,
        }
        self.agent.raise_alert(
            Alert(
                type=INVERTER_MODE_ALERT,
                tier=AlertTier.INFORMATIONAL,
                message=self._inverter_message(runtime, plan),
                at=now,
                detail=detail,
            )
        )

    def _inverter_message(
        self, runtime: Reading, plan: Sequence[ShedCandidate]
    ) -> str:
        if runtime.value is None:
            head = (
                "Mains is off and the house is on the inverter. Battery runtime "
                "is not known -- the battery's capacity has not been recorded "
                "for this house."
            )
        else:
            head = (
                f"Mains is off and the house is on the inverter. About "
                f"{runtime.value:.0f} minutes of battery at the present load "
                "(estimated: on an inverter the meters cannot measure voltage "
                "or power, so this is worked out from current alone)."
            )
        if plan:
            head += f" Switch off {plan[0].load.title} first."
        return head

    def _maybe_warn_low_battery(self, now: datetime) -> None:
        """One warning per episode when the runtime gets short."""
        if self._announced_low:
            return
        runtime = self.battery_runtime()
        if runtime.value is None or runtime.value > self.low_runtime_min:
            return
        self._announced_low = True
        plan = self.shed_plan()
        self.agent.raise_alert(
            Alert(
                type=BATTERY_LOW_ALERT,
                tier=AlertTier.INFORMATIONAL,
                message=(
                    f"About {runtime.value:.0f} minutes of inverter battery left "
                    "at the present load (estimated). "
                    + (
                        f"Switching off {plan[0].load.title} would add about "
                        f"{plan[0].minutes_gained:.0f} minutes."
                        if plan and plan[0].minutes_gained is not None
                        else "Switch off what you can."
                    )
                ),
                at=now,
                detail={
                    "confidence": Confidence.ESTIMATED.value,
                    "runtime_min": round(runtime.value, 1),
                    "shed": [candidate.as_dict() for candidate in plan[:3]],
                },
            )
        )

    # ------------------------------------------------------------- reporting

    def readings(self) -> Dict[str, Reading]:
        """Every derived quantity this module publishes about the electricity.

        This mapping is the contract that ``test_energy_marked_estimated_on_
        inverter`` checks: off the grid, every entry in it that carries a value
        carries :data:`~veyviz_agent.types.Confidence.ESTIMATED`.

        ``grid_voltage`` is deliberately **not** here. It is not a figure about
        the customer's consumption -- it is the evidence for the mode, it is
        genuinely measured even when it reads zero, and folding it in would
        force a real measurement to be relabelled as an estimate to satisfy a
        rule about derived values.
        """
        out: Dict[str, Reading] = {"house_power": self.house_power()}
        for circuit in self.circuits:
            out[f"circuit.{circuit.name}.power"] = self._power_of(circuit)
            out[f"circuit.{circuit.name}.current"] = self.circuit_current(circuit.name)
        out["unattributed_power"] = self.unattributed_power()
        if self.mode is SupplyMode.GRID:
            # No kWh figure off the grid, at all. See energy_kwh().
            out["house_energy"] = self.house_energy_kwh()
            for circuit in self.circuits:
                out[f"circuit.{circuit.name}.energy"] = self.energy_kwh(circuit.name)
        else:
            out["battery_remaining"] = self.battery_remaining_wh()
            out["battery_runtime"] = self.battery_runtime()
            out["battery_fraction"] = self.battery_fraction()
        return out

    def snapshot(self) -> Dict[str, Any]:
        """Everything the app needs, with a confidence beside every number."""
        readings = self.readings()
        out: Dict[str, Any] = {
            "mode": self.mode.value,
            "mode_reason": self.mode_reason,
            "estimated": self.estimating,
            "confidence": self.confidence.value,
            "assumed_voltage_v": self.assumed_voltage if self.estimating else None,
            "grid_voltage_v": self.grid_voltage().value,
            "unmetered_s": round(self.unmetered_s, 1),
            "overloaded": self.overloaded,
            "readings": {
                name: {
                    "value": None if reading.value is None else round(reading.value, 3),
                    "confidence": reading.confidence.value,
                    "unit": reading.unit,
                }
                for name, reading in readings.items()
            },
        }
        if self.estimating:
            out["shed_plan"] = [c.as_dict() for c in self.shed_plan()]
            out["disclosure"] = (
                "Estimated. On the inverter's modified sine wave the meters "
                "cannot measure voltage or power, so these figures are worked "
                f"out from current alone at an assumed {self.assumed_voltage:.0f} V."
            )
        else:
            out["cost"] = self.cost_attribution()
        return out

    # -------------------------------------------------------------- plumbing

    def _state(self, key: Optional[str]) -> Any:
        if not key or self.agent is None:
            return None
        return self.agent.state_of(key)

    def _now(self) -> Optional[datetime]:
        if self.agent is None:
            return None
        return self.agent.clock.now

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<EnergyModule mode={self.mode.value} "
            f"circuits={len(self.circuits)} unmetered={self.unmetered_s:.0f}s>"
        )


# ----------------------------------------------------------------- config bits


def _circuit_from_config(row: Mapping[str, Any]) -> Circuit:
    """One ``energy.circuits`` entry.

    ``current_entity`` defaults to ``<name>_current`` and its siblings likewise,
    because the four BL0940 entities always travel together and spelling all
    four out per circuit is four chances to typo one.
    """
    name = str(row["name"])

    def entity(suffix: str) -> Optional[str]:
        value = row.get(f"{suffix}_entity")
        if value is not None:
            return str(value)
        return f"{name}_{suffix}"

    return Circuit(
        name=name,
        current_entity=str(row.get("current_entity") or f"{name}_current"),
        power_entity=entity("power"),
        voltage_entity=entity("voltage"),
        energy_entity=entity("energy"),
        room=None if row.get("room") is None else str(row["room"]),
        kind=_kind(row.get("kind")),
        main=bool(row.get("main", False)),
        switch_entity=(
            None if row.get("switch_entity") is None else str(row["switch_entity"])
        ),
        rated_w=None if row.get("rated_w") is None else float(row["rated_w"]),
        label=str(row.get("label") or ""),
    )


def _load_from_config(row: Mapping[str, Any]) -> ShedLoad:
    """One ``energy.loads`` entry."""
    return ShedLoad(
        name=str(row["name"]),
        kind=_kind(row.get("kind")),
        label=str(row.get("label") or ""),
        rated_w=None if row.get("rated_w") is None else float(row["rated_w"]),
        circuit=None if row.get("circuit") is None else str(row["circuit"]),
        switch_entity=(
            None if row.get("switch_entity") is None else str(row["switch_entity"])
        ),
        room=None if row.get("room") is None else str(row["room"]),
        essential=bool(row.get("essential", False)),
    )
