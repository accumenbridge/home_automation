"""The utility-room node -- ``device_type = "utility"``.

One ESP32-C3 in the utility room with a JSN-SR04T ultrasonic transducer looking
down into the overhead tank, a contactor driving the borewell pump, an aux
contact read back off that contactor, and a float switch in the sump.

Almost everything here is measurement.  The one exception is the pair of pump
interlocks, and the shape they take is the whole point of this file:

* **They are a last-resort safety net, not the control policy.**  Deciding
  *when* the pump should run -- overnight, off-peak, ahead of a forecast outage
  -- is hub work in Phase 3, where changing the answer does not mean reflashing
  a node bolted next to a distribution board.  What lives on the chip is the
  refusal to burn the pump out or flood the terrace when the hub is wrong,
  asleep or unreachable.

* **The switch accepts the command; the interlock is what refuses.**  This
  looks like a bug the first time you read it and it is deliberate.  ``pump``
  carries the *commanded intent* and ``pump_running`` carries the *contactor's
  aux contact*, and during a lockout the two disagree.  That disagreement is
  the only observable that distinguishes "the hub never asked" from "the hub
  asked and the node refused", and it is what a test asserts on.  A device that
  rejected the command outright would leave the interlock untestable: the
  overflow test would pass with the interlock deleted, because nothing would
  ever have reached it.

The ultrasonic obeys rule 3 without exception.  A JSN-SR04T is specified from
20 cm to 400 cm; outside that band the number in the register is a timeout, an
echo off the tank wall or ringdown from the transmit burst, and none of those
are a water level.  Both ``tank_distance`` and ``tank_level`` go
``UNAVAILABLE`` -- and so do ``tank_full`` and ``tank_empty``, which are
statements about the same measurement and cannot be more certain than it is.
"""

from __future__ import annotations

import math
from collections import deque
from datetime import date
from enum import Enum
from typing import Any, Deque, Dict, Optional

from sim.devices.base import (
    LoadKind,
    RelayChannel,
    RelayKind,
    RestoreMode,
    VirtualDevice,
)
from sim.devices.common import (
    add_binary_sensor,
    add_sensor,
    add_switch,
    add_text_sensor,
    resolve_tick_period,
)
from sim.esphome_api import UNAVAILABLE, Entity
from sim.util import clamp as _clamp

__all__ = [
    "VirtualUtilityNode",
    "PumpLockout",
    "JSN_SR04T_MIN_CM",
    "JSN_SR04T_MAX_CM",
    "MEDIAN_WINDOW",
    "SENSOR_FAULT_MODES",
    "SUMP_FLOAT_DEBOUNCE_S",
    "RUNTIME_PUBLISH_S",
]

#: JSN-SR04T specified measuring range, centimetres.  Below the minimum the
#: transmit burst has not finished ringing down when the echo arrives; above the
#: maximum the return is below the comparator threshold and the module reports
#: its timeout constant.  Neither is a distance.
JSN_SR04T_MIN_CM = 20.0
JSN_SR04T_MAX_CM = 400.0

#: Samples in the median filter.  Five is the smallest odd window that survives
#: two bad samples in a row, which is what a splash from the inlet pipe or an
#: echo off a passing ripple actually looks like.
MEDIAN_WINDOW = 5

#: What the module reports when it hears no echo at all -- far beyond the
#: specified ceiling, which is exactly how a no-echo condition presents.
DEFAULT_FAULT_DISTANCE_CM = 999.0

#: Fault modes :meth:`VirtualUtilityNode.inject_sensor_fault` understands.
SENSOR_FAULT_MODES = ("out_of_range", "stuck", "disconnect")

#: ``delayed_on_off: 1s`` on the sump float, from the firmware.  A float switch
#: in a sump chatters on every ripple, so neither edge is believed until it has
#: held for a second.  It is a second of protection the hardware does not give,
#: and a simulator that reacted instantly would be claiming one it does.
SUMP_FLOAT_DEBOUNCE_S = 1.0

#: ``update_interval: 60s`` on the duty_time platform.  It publishes on every
#: edge of the sensor it is counting, plus once per interval while that sensor
#: is on -- not once per tick, which is what an earlier version of this file
#: did and which would have had a scenario counting state messages off by two
#: orders of magnitude.
RUNTIME_PUBLISH_S = 60.0


class PumpLockout(str, Enum):
    """Why the contactor is being held open against a live command."""

    #: No interlock active.  The contactor follows the command.
    NONE = "none"
    #: The sump has nothing to lift.  Running on air destroys the seal and then
    #: the winding, in minutes, silently.
    DRY_RUN = "dry_run"
    #: The overhead tank is at or above its full mark.  Continuing spills clean
    #: water down the outside of the building for as long as nobody notices.
    OVERFLOW = "overflow"


class VirtualUtilityNode(VirtualDevice):
    """Tank level sensing and the pump contactor, with two interlocks.

    Entities: ``tank_distance`` (cm) and ``tank_level`` (%) (sensor); ``pump``
    (switch, commanded intent); ``pump_running`` (binary_sensor, the contactor's
    aux contact); ``sump_float`` (binary_sensor, the source float switch);
    ``tank_full`` and ``tank_empty`` (binary_sensor); ``pump_runtime_today``
    (sensor, s); ``pump_lockout`` (text_sensor,
    ``none`` | ``dry_run`` | ``overflow``).

    Config keys (from the house YAML ``devices:`` block):
        pump_load: name of the world load the contactor energises.
        tank_height_cm: internal height of the tank, floor to full surface.
            Defaults to the world tank's, because both stand for the same
            number an installer measures once at commissioning and types into
            the node -- the node does not read the water, it reads its own
            calibration.
        sensor_offset_cm: mounting height of the transducer above the full
            level.  Defaults, and for the same reason, to the world tank's.
        full_pct: level at or above which ``tank_full`` asserts *and* the
            overflow interlock trips.  One number, because they are one
            statement about the same tank.
        empty_pct: level at or below which ``tank_empty`` asserts.  Reported
            only -- it drives nothing, because an empty overhead tank is a
            reason to run the pump, not to refuse to.
        fault_distance_cm: what the module reports with no echo, for the
            ``out_of_range`` fault injection.
        tick_period: sampling period; defaults to the world's physics tick.
    """

    device_type = "utility"

    #: All set in :meth:`build_entities`, which runs before the first boot.
    pump_load: Optional[str]
    tank_height_cm: float
    sensor_offset_cm: float
    full_pct: float
    empty_pct: float

    # -------------------------------------------------------------- entity set

    def build_entities(self) -> None:
        self._read_config()

        # Icons are the ones the real platforms carry, so this device's
        # descriptor matches the compiled firmware field for field.
        self.distance_entity = self._sensor(
            "tank_distance",
            "Tank Distance",
            unit_of_measurement="cm",
            device_class="distance",
            accuracy_decimals=1,
            icon="mdi:altimeter",
        )
        self.level_entity = self._sensor(
            "tank_level",
            "Tank Level",
            unit_of_measurement="%",
            accuracy_decimals=1,
            icon="mdi:water-percent",
        )
        self.runtime_entity = add_sensor(
            self.api,
            "pump_runtime_today",
            "Pump Runtime Today",
            unit_of_measurement="s",
            device_class="duration",
            # It resets to zero at local midnight, which is precisely the case
            # ``total_increasing`` exists to describe.
            state_class="total_increasing",
            accuracy_decimals=0,
            icon="mdi:timer-play-outline",
        )
        # Not assumed: this entity reports the command the node is holding,
        # which the node knows exactly.  Whether the motor turned is a
        # different question, asked of ``pump_running``.
        self.pump_entity = add_switch(self.api, "pump", "Pump", icon="mdi:water-pump")
        self.pump_entity.command_handler = self._pump_command

        self.pump_running_entity = self._binary(
            "pump_running", "Pump Running", "running"
        )
        self.tank_full_entity = self._binary(
            "tank_full", "Tank Full", None, icon="mdi:cup-water"
        )
        self.tank_empty_entity = self._binary(
            "tank_empty", "Tank Empty", "problem", icon="mdi:cup-outline"
        )
        # The sump float, published raw. Without it the hub learns there is no
        # source water only by commanding the pump and reading "dry_run" back
        # off pump_lockout -- it can never decide *not* to ask. A float switch is
        # measurement, and rule 2 says measurement goes on the API.
        self.sump_float_entity = self._binary(
            "sump_float", "Sump Float", "moisture"
        )
        self.lockout_entity = add_text_sensor(
            self.api,
            "pump_lockout",
            "Pump Lockout",
            icon="mdi:water-pump-off",
            entity_category="diagnostic",
        )

        self._build_contactor()

        #: Commanded intent, independent of whether the contactor obeyed it.
        self._pump_intent = False
        self._lockout = PumpLockout.NONE
        self._runtime_s = 0.0
        self._runtime_day: Optional[date] = None

        #: Debounced sump float, and the raw reading it is chasing.  ``None``
        #: until the first sample, which is what a node that has not read the
        #: pin yet actually knows.
        self._float_state: Optional[bool] = None
        self._float_raw: Optional[bool] = None
        self._float_raw_since: float = 0.0
        #: Monotonic time ``pump_runtime_today`` last reached the API.
        self._runtime_published_at: Optional[float] = None

        #: Raw transducer samples, newest last.  A sample the module could not
        #: give is kept as a NaN rather than dropped: ESPHome's median filter
        #: keeps the slot and ignores the value, so one dropout in five is
        #: invisible and five in a row is what it takes to go quiet.
        self._window: Deque[float] = deque(maxlen=MEDIAN_WINDOW)
        #: Spurious readings queued by :meth:`inject_echo_spike`, one per sample.
        self._spikes: Deque[float] = deque()
        self._fault_mode: Optional[str] = None
        self._last_raw_cm: Optional[float] = None
        #: Filtered readings, or ``None`` where the sensor had nothing to say.
        self._distance_cm: Optional[float] = None
        self._level_pct: Optional[float] = None

        # Set before boot() registers the tick timer.
        self.tick_period = resolve_tick_period(self)

    def _read_config(self) -> None:
        tank = getattr(self.world, "tank", None)

        load = self.config.get("pump_load")
        self.pump_load = None if load is None else str(load)
        if self.pump_load is not None:
            # Resolved eagerly: a contactor wired to a load that does not exist
            # is a config error, and finding it now beats finding it as a pump
            # that never starts three simulated days in.
            self.world.load(self.pump_load)

        self.tank_height_cm = float(
            self.config.get("tank_height_cm", getattr(tank, "height_cm", 100.0))
        )
        self.sensor_offset_cm = float(
            self.config.get("sensor_offset_cm", getattr(tank, "sensor_offset_cm", 30.0))
        )
        if self.tank_height_cm <= 0.0:
            raise ValueError(
                f"{self.name}: tank_height_cm must be positive, got "
                f"{self.tank_height_cm}"
            )
        self.full_pct = float(self.config.get("full_pct", getattr(tank, "full_pct", 98.0)))
        self.empty_pct = float(
            self.config.get("empty_pct", getattr(tank, "empty_pct", 5.0))
        )
        self.fault_distance_cm = float(
            self.config.get("fault_distance_cm", DEFAULT_FAULT_DISTANCE_CM)
        )

    def _build_contactor(self) -> None:
        """Wire the pump contactor, with its aux contact as the reported state.

        Built by hand rather than through :meth:`~sim.devices.base.VirtualDevice.add_channel`
        because that helper registers a *switch* entity for the channel, and
        this channel must not have one.  A switch is something the hub can
        write to; the aux contact is something only the contactor can write to.
        Giving the contactor its own commandable entity would hand the hub a
        second way to energise the pump -- one that goes round both interlocks.
        """
        self._contactor = RelayChannel(
            index=1,
            object_id="pump_contactor",
            name="Pump Contactor",
            load=self.pump_load,
            load_kind=LoadKind.PUMP,
            # A pump is in FAIL_OPEN_LOADS: coil contactor, comes up off, no
            # override.  Stated explicitly because it is a wiring fact worth
            # reading in this file rather than inferring from a default.
            relay_kind=RelayKind.NON_LATCHING,
            restore_mode=RestoreMode.ALWAYS_OFF,
        )
        self._contactor._device = self
        # The aux contact *is* this channel's reported state, so the binary
        # sensor is the channel's entity.  One publisher, one truth.
        self._contactor.entity = self.pump_running_entity
        self.channels[self._contactor.object_id] = self._contactor

    def _sensor(self, object_id: str, name: str, **kwargs: Any) -> Entity:
        return add_sensor(self.api, object_id, name, **kwargs)

    def _binary(
        self, object_id: str, name: str, device_class: Optional[str], **kwargs: Any
    ) -> Entity:
        return add_binary_sensor(self.api, object_id, name, device_class, **kwargs)

    # ------------------------------------------------------------------ readings

    @property
    def distance_cm(self) -> Optional[float]:
        """Last median-filtered distance, or ``None`` if it was untrustworthy."""
        return self._distance_cm

    @property
    def level_pct(self) -> Optional[float]:
        """Last level derived from a trustworthy distance, else ``None``."""
        return self._level_pct

    @property
    def pump_intent(self) -> bool:
        """What the ``pump`` switch has been commanded to."""
        return self._pump_intent

    @property
    def pump_running(self) -> bool:
        """What the contactor's aux contact says."""
        return self._contactor.physical_state

    @property
    def lockout(self) -> PumpLockout:
        return self._lockout

    @property
    def pump_runtime_today_s(self) -> float:
        return self._runtime_s

    # -------------------------------------------------------------- fault input

    def inject_sensor_fault(self, entity: str, mode: Optional[str]) -> None:
        """Break the ultrasonic the way a real one breaks.

        Args:
            entity: object_id of the faulted sensor.  Only ``tank_distance``
                has a transducer behind it; naming anything else is a scenario
                bug and raises rather than silently doing nothing.
            mode: ``"out_of_range"`` (no echo, module reports its timeout
                constant), ``"stuck"`` (the module keeps returning its last
                good sample -- a wedged UART, and the nastiest of the three
                because the number looks perfectly reasonable),
                ``"disconnect"`` (no reply at all), or ``None`` to clear.
        """
        if entity != "tank_distance":
            raise KeyError(
                f"{self.name}: no injectable sensor {entity!r}; "
                "the only transducer on this node is 'tank_distance'"
            )
        if mode is not None and mode not in SENSOR_FAULT_MODES:
            raise ValueError(
                f"{self.name}: unknown sensor fault mode {mode!r}; "
                f"have {list(SENSOR_FAULT_MODES)}"
            )
        self._fault_mode = mode
        self.log_event("sensor.fault", entity=entity, mode=mode or "cleared")

    def inject_echo_spike(self, distance_cm: float, *, count: int = 1) -> None:
        """Queue spurious raw readings, consumed one per sample.

        A splash from the inlet pipe or an echo off the tank wall returns a
        short, wrong distance for a sample or two and then stops.  This is the
        transient the median filter exists for, so it is worth being able to
        produce one deliberately rather than only ever seeing it by accident.
        """
        for _ in range(max(0, int(count))):
            self._spikes.append(float(distance_cm))

    # ---------------------------------------------------------------- ultrasonic

    def _read_raw_cm(self) -> Optional[float]:
        """One raw transducer reading, or ``None`` when the module is silent."""
        if self._spikes:
            return self._spikes.popleft()
        if self._fault_mode == "disconnect":
            return None
        if self._fault_mode == "out_of_range":
            return self.fault_distance_cm
        if self._fault_mode == "stuck":
            return self._last_raw_cm
        tank = getattr(self.world, "tank", None)
        if tank is None:  # pragma: no cover - a house with no tank
            return None
        value = float(tank.distance_cm)
        self._last_raw_cm = value
        return value

    def _sample_ultrasonic(self) -> None:
        """Take a sample, filter it, and publish what survives.

        A single dropout is *invisible* here, and that is not leniency -- it is
        what ``components/sensor/filter.cpp`` does.
        ``SortedWindowFilter::get_window_values_`` drops NaN samples out of the
        window rather than propagating them, and ``MedianFilter::compute_result``
        returns NAN only when every slot is NaN.  So on real hardware it takes
        five consecutive bad samples -- 25 s at the firmware's 5 s poll -- before
        ``tank_distance`` goes quiet.  An earlier version of this method cleared
        the window and went unavailable on the first missed echo, which would
        have had Phase 3 written against a staleness signal three seconds earlier
        than the one it will get.
        """
        raw = self._read_raw_cm()
        if raw is None:
            # No echo. The slot is kept and marked bad; the filter decides
            # whether that is enough to stop reporting.
            raw = math.nan

        self._window.append(raw)
        filtered = _esphome_median(self._window)
        if filtered is None:
            # Every slot in the window is a dropout.  Only now is there nothing
            # left to say.
            self._publish_unavailable()
            return

        if not JSN_SR04T_MIN_CM <= filtered <= JSN_SR04T_MAX_CM:
            # Outside the part's specified band the register holds a timeout or
            # a ringdown artefact.  Converting it to a level would produce a
            # perfectly formatted percentage of nothing.
            self._publish_unavailable()
            return

        self._distance_cm = filtered
        self._level_pct = _clamp(
            100.0
            * (self.sensor_offset_cm + self.tank_height_cm - filtered)
            / self.tank_height_cm,
            0.0,
            100.0,
        )
        self.distance_entity.publish(round(filtered, 1))
        self.level_entity.publish(round(self._level_pct, 1))
        self.tank_full_entity.publish(self._level_pct >= self.full_pct)
        self.tank_empty_entity.publish(self._level_pct <= self.empty_pct)

    def _publish_unavailable(self) -> None:
        """Say nothing, loudly, on every entity that reads the water.

        ``tank_full`` and ``tank_empty`` go with the level rather than holding
        their last value.  They are not independent float switches: they are
        thresholds applied to this one measurement, and a threshold cannot be
        more certain than the number it is applied to.
        """
        self._distance_cm = None
        self._level_pct = None
        self.distance_entity.publish(UNAVAILABLE)
        self.level_entity.publish(UNAVAILABLE)
        self.tank_full_entity.publish(UNAVAILABLE)
        self.tank_empty_entity.publish(UNAVAILABLE)

    # ----------------------------------------------------------------- the pump

    def _pump_command(self, command: Dict[str, Any]) -> None:
        if not self.powered or not self.booted:
            # A dead chip cannot hold a command, let alone act on one.
            return
        if "state" in command:
            self._set_pump_intent(bool(command["state"]))
        elif command.get("toggle"):
            self._set_pump_intent(not self._pump_intent)

    def _set_pump_intent(self, on: bool) -> None:
        """Record the command, publish it, then let the interlocks answer."""
        on = bool(on)
        if on != self._pump_intent:
            self._pump_intent = on
            self.log_event("pump.commanded", state="on" if on else "off")
        # Published before the interlocks run, and published whether or not the
        # contactor is going to follow.  ``pump`` is the command; it is not a
        # prediction about the motor.
        self.pump_entity.publish(on)
        self._apply_interlocks()

    def _float_raw_reading(self) -> bool:
        """The pin, before the debounce filter."""
        tank = getattr(self.world, "tank", None)
        return True if tank is None else bool(tank.source_available)

    def _sample_sump_float(self) -> bool:
        """Run the ``delayed_on_off: 1s`` filter and publish what it believes.

        Returns:
            Whether the debounced float says there is water to lift.
        """
        raw = self._float_raw_reading()
        now = self.clock.monotonic()
        if raw != self._float_raw:
            self._float_raw = raw
            self._float_raw_since = now
        if (
            self._float_state is None
            or (raw != self._float_state
                and now - self._float_raw_since >= SUMP_FLOAT_DEBOUNCE_S - 1e-9)
        ):
            self._float_state = raw
            self.sump_float_entity.publish(raw)
        return bool(self._float_state)

    def _source_available(self) -> bool:
        """What the *debounced* float switch says.

        The interlock reads the filtered entity, exactly as the firmware's
        interlock script reads ``id(sump_float).state`` -- which is the value
        after ``delayed_on_off``, not the pin.
        """
        if self._float_state is None:
            return self._float_raw_reading()
        return bool(self._float_state)

    def _apply_interlocks(self) -> None:
        """Decide whether the contactor may close, and drive it.

        The only decision logic permitted on this device, and it decides one
        thing: whether to *refuse*.  It never starts the pump on its own and it
        never keeps it running -- with both conditions clear it simply lets the
        command through.
        """
        if not self.powered or not self.booted:
            return

        lockout = PumpLockout.NONE
        close_contactor = self._pump_intent
        if close_contactor:
            if not self._source_available():
                # Checked first: a dry run wrecks the pump in minutes, while an
                # overflow wastes water.  With no water in the sump there is
                # also nothing that could reach the tank, so the overflow
                # question does not arise.
                lockout = PumpLockout.DRY_RUN
                close_contactor = False
            elif self._level_pct is not None and self._level_pct >= self.full_pct:
                # Deliberately conditioned on a *trustworthy* level.  With the
                # ultrasonic out of its range this node knows nothing about the
                # water, and refusing on a reading it does not have would be the
                # guess rule 3 forbids.  The unavailable level is on the API for
                # the hub to act on.
                lockout = PumpLockout.OVERFLOW
                close_contactor = False

        if lockout is not self._lockout:
            self._lockout = lockout
            self.lockout_entity.publish(lockout.value)
            if lockout is PumpLockout.DRY_RUN:
                self.log_event("pump.dry_run_blocked", load=self.pump_load)
            elif lockout is PumpLockout.OVERFLOW:
                self.log_event(
                    "pump.overflow_blocked",
                    load=self.pump_load,
                    level_pct=None if self._level_pct is None else round(self._level_pct, 1),
                )

        self._contactor.set(
            close_contactor, source="interlock" if lockout is not PumpLockout.NONE else "api"
        )

    # -------------------------------------------------------------------- ticks

    def on_boot(self) -> None:
        """Come up with the pump off and the sensors reporting immediately.

        The command is *not* restored.  ``ALWAYS_OFF`` on the contactor already
        guarantees the motor stays still, but a node that came back up still
        holding "on" would close the contactor the instant the interlocks
        cleared -- an unattended pump start hours later, which is the whole
        failure mode the fail-open channel exists to prevent.
        """
        self._pump_intent = False
        self._lockout = PumpLockout.NONE
        self._window.clear()
        self._runtime_day = self.clock.now.date()
        # No history to debounce against on a fresh boot: the first read of the
        # pin is adopted outright, and the filter starts from there.
        self._float_state = None
        self._float_raw = None
        self._sample_sump_float()

        self.pump_entity.publish(False)
        self.lockout_entity.publish(PumpLockout.NONE.value)
        self._publish_runtime(force=True)
        # A real node publishes its first readings within a second of coming up;
        # leaving them unavailable until the first tick would make a scenario
        # asserting on a fresh boot read a state the hardware never has.
        self._sample_ultrasonic()
        self._apply_interlocks()

    def on_tick(self, dt: float) -> None:
        # Accrued against the contact position that held for the interval just
        # ended, before this tick's interlocks get a chance to change it.
        if self._contactor.physical_state:
            self._runtime_s += dt
        self._roll_day()

        was_running = self._contactor.physical_state
        self._sample_sump_float()
        self._sample_ultrasonic()
        self._apply_interlocks()
        # duty_time publishes on every edge of the sensor it counts, plus once
        # per update_interval while that sensor is on.
        self._publish_runtime(force=self._contactor.physical_state != was_running)

    def _publish_runtime(self, *, force: bool = False) -> None:
        """Push the counter at the duty_time platform's cadence, not every tick.

        Args:
            force: an edge of ``pump_running`` happened, so publish now whatever
                the poll timer says.
        """
        now = self.clock.monotonic()
        if self._runtime_published_at is None:
            self._runtime_published_at = now
            self.runtime_entity.publish(round(self._runtime_s, 0))
            return
        if now - self._runtime_published_at >= RUNTIME_PUBLISH_S - 1e-9:
            # The platform's own poll, which runs off a timer started at setup
            # and is not restarted by an edge publish.
            self._runtime_published_at = now
            self.runtime_entity.publish(round(self._runtime_s, 0))
            return
        if force:
            # An edge of pump_running. Published out of turn without disturbing
            # the poll, exactly as duty_time's on_state trigger does.
            self.runtime_entity.publish(round(self._runtime_s, 0))

    def _roll_day(self) -> None:
        today = self.clock.now.date()
        if self._runtime_day is not None and today != self._runtime_day:
            self.log_event(
                "pump.runtime_day_rolled",
                day=self._runtime_day.isoformat(),
                runtime_s=round(self._runtime_s, 0),
            )
            self._runtime_s = 0.0
        self._runtime_day = today

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        level = "unavailable" if self._level_pct is None else f"{self._level_pct:.1f}%"
        return (
            f"<VirtualUtilityNode {self.name} level={level} "
            f"pump={'on' if self._pump_intent else 'off'} "
            f"running={self.pump_running} lockout={self._lockout.value}>"
        )


def _esphome_median(window: "Deque[float]") -> Optional[float]:
    """The median ESPHome's ``median:`` filter would compute over ``window``.

    Transcribed from ``components/sensor/filter.cpp`` rather than reached for in
    ``statistics``, because the two disagree in a way that matters.  NaN slots
    are dropped, not propagated; and with an even number of survivors ESPHome
    averages the two middle samples, handing back a distance the transducer
    never returned.  This simulator used ``statistics.median_low`` to avoid
    exactly that invention -- but the firmware is the source of truth, and a
    simulator that filtered *better* than the hardware would hide a real
    artefact instead of surfacing it.

    Args:
        window: the sample window, newest last, NaN where the module was silent.

    Returns:
        The filtered value, or ``None`` if every slot in the window is bad.
    """
    values = sorted(v for v in window if not math.isnan(v))
    if not values:
        return None
    middle = len(values) // 2
    if len(values) % 2:
        return values[middle]
    return (values[middle - 1] + values[middle]) / 2.0
