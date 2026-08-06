"""Split AC units, and the IR link that is the only way to talk to them.

The interesting thing about an IR-controlled appliance is that the control path
is *open loop*.  Send a command with a hand in front of the blaster and nothing
happens -- and nothing tells you nothing happened.  :meth:`ACUnit.receive_ir`
models that exactly: blocked line of sight means the command is dropped and the
unit's state is left completely untouched.  The hub's power-feedback retry loop
in Phase 3 exists to notice that, and it can only be tested against a simulator
that reproduces the silence faithfully.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional, Tuple

from sim.world.electrical import Load

__all__ = ["ACUnit", "AC_MODES"]

#: Modes the virtual unit understands.  Anything else is ignored.
AC_MODES = ("cool", "dry", "fan")


@dataclass
class ACUnit:
    """One split AC and its compressor.

    Args:
        name: unit identifier used by scenarios.
        room: room whose air it conditions.
        load: the electrical load it drives.
        power: on/off as last commanded over IR.
        mode: ``cool`` | ``dry`` | ``fan``.
        setpoint_c: target air temperature in cool mode.
        fan: fan speed label; recorded, not simulated.
        ir_blocked: line of sight to the blaster is obstructed.
        protocol: IR protocol name, recorded for the device to echo back.
    """

    name: str
    room: str
    load: Load
    power: bool = False
    mode: str = "cool"
    setpoint_c: float = 24.0
    fan: str = "auto"
    ir_blocked: bool = False
    protocol: str = "coolix"
    #: Compressor restarts once the room is this far above the setpoint.
    hysteresis_c: float = 0.5
    #: Dry mode runs the compressor at a low fixed duty on this cycle.
    dry_duty: float = 0.35
    dry_period_s: float = 600.0
    #: Moisture removal constants, 1/s, and the RH each mode drives towards.
    dehumidify_cool: float = 2.0e-4
    dehumidify_dry: float = 1.2e-3
    dehumidify_floor_cool: float = 48.0
    dehumidify_floor_dry: float = 40.0

    compressor_on: bool = False
    last_command: Optional[Dict[str, Any]] = None
    ir_commands_received: int = 0
    ir_commands_dropped: int = 0
    _dry_phase: float = field(default=0.0, repr=False)
    _log: Optional[Callable[..., None]] = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.load.external_compressor = True
        self.load.mark_switched(self.power)

    # --------------------------------------------------------------- control

    def receive_ir(self, command: Dict[str, Any]) -> bool:
        """Apply an IR command.

        Returns:
            ``True`` if the frame was received and applied.  ``False`` when
            ``ir_blocked`` -- and in that case **nothing changes**.  That
            silent failure is precisely what the hub's power-feedback retry
            loop exists to catch, so it must not be softened into a partial
            application or an exception.
        """
        if self.ir_blocked:
            self.ir_commands_dropped += 1
            if self._log:
                self._log("ac.ir_dropped", ac=self.name, command=dict(command))
            return False

        applied: Dict[str, Any] = {}
        if "power" in command:
            self.power = bool(command["power"])
            applied["power"] = self.power
        mode = command.get("mode")
        if mode is not None and str(mode) in AC_MODES:
            self.mode = str(mode)
            applied["mode"] = self.mode
        setpoint = command.get("setpoint", command.get("setpoint_c"))
        if setpoint is not None:
            self.setpoint_c = float(setpoint)
            applied["setpoint_c"] = self.setpoint_c
        if command.get("fan") is not None:
            self.fan = str(command["fan"])
            applied["fan"] = self.fan

        self.last_command = dict(command)
        self.ir_commands_received += 1
        if not self.power:
            self.compressor_on = False
        self.load.mark_switched(self.power)
        self.load.set_compressor(self.compressor_on)
        if self._log:
            self._log("ac.ir_received", ac=self.name, applied=applied)
        return True

    def block_ir(self, blocked: bool = True) -> None:
        self.ir_blocked = bool(blocked)

    # ------------------------------------------------------------ integration

    def step(self, dt: float, room_temp: float) -> None:
        """Run the thermostat for ``dt`` seconds against ``room_temp``."""
        if not self.power:
            self.compressor_on = False
            self.load.set_compressor(False)
            self.load.mark_switched(False)
            return

        self.load.mark_switched(True)
        if self.mode == "cool":
            if self.compressor_on:
                # Cut out at the setpoint, cut back in a hysteresis band above
                # it, so a room at target does not chatter the contactor.
                if room_temp <= self.setpoint_c:
                    self.compressor_on = False
            elif room_temp > self.setpoint_c + self.hysteresis_c:
                self.compressor_on = True
        elif self.mode == "dry":
            span = dt / max(self.dry_period_s, 1e-9)
            self._dry_phase = math.fmod(self._dry_phase + span, 1.0)
            self.compressor_on = self._dry_phase < self.dry_duty
        else:  # fan only -- air moves, nothing is removed from it
            self.compressor_on = False

        self.load.set_compressor(self.compressor_on)
        # A compressor with no supply is not a running compressor, whatever the
        # thermostat wanted; the load is the authority on that.
        self.compressor_on = self.load.compressor_on

    # ----------------------------------------------- what the room model needs

    @property
    def cooling_active(self) -> bool:
        return bool(self.power and self.load.active)

    def dehumidification(self) -> Tuple[float, float]:
        """``(removal constant 1/s, RH floor)`` for the room model."""
        if not self.power or not self.load.active:
            return (0.0, 100.0)
        if self.mode == "dry":
            return (self.dehumidify_dry, self.dehumidify_floor_dry)
        if self.mode == "cool":
            return (self.dehumidify_cool, self.dehumidify_floor_cool)
        return (0.0, 100.0)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<ACUnit {self.name} {'on' if self.power else 'off'} {self.mode} "
            f"{self.setpoint_c:.1f}C compressor={'on' if self.compressor_on else 'off'}>"
        )
