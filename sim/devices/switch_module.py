"""The four-channel wall switch module -- ``device_type = "switch4"``.

This is the node that has to keep working when everything else has failed.  A
customer whose router is down, whose hub has crashed and whose internet is out
still expects the light to come on when they press the switch on the wall, and
the only way to promise that is to put the reflex on the same chip as the relay
and let it run with no network in sight.  :class:`~sim.devices.base.WallSwitchInput`
owns that reflex; this class wires four of them up and then stays out of the way.

What is deliberately *not* here: any decision about when a light should be on.
No lux threshold, no occupancy, no schedule.  The module publishes what its
relays and its meter can see and accepts commands; everything else is Phase 3's
job, running on the hub, where it can be changed without reflashing anything.

The relay fitted to each channel is a wiring fact, not a preference.  Lights and
fans get bistable (latching) relays so they survive a KSEB cut in the state the
customer left them; anything that heats, pumps or moves gets a coil relay that
opens when the supply goes, and :class:`~sim.devices.base.RelayChannel` refuses
to be configured any other way.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping

from sim.devices.base import (
    LoadKind,
    RelayChannel,
    RelayKind,
    VirtualDevice,
    WallSwitchInput,
)
from sim.devices.common import (
    build_relay_channel,
    channel_specs,
    load_kind_for,
    resolve_tick_period,
)
from sim.devices.metering import BL0940

__all__ = ["VirtualSwitchModule", "DEFAULT_RELAY_COUNT"]

#: Relay outputs and wall-switch inputs on the board.  Frozen: Phase 2 diffs
#: this entity set against the compiled ESPHome one, so a channel that is not
#: wired to anything still exists as an entity -- the GPIO is on the PCB
#: whether or not the installer used it.
DEFAULT_RELAY_COUNT = 4

#: Relay type assumed when a channel does not state one.  Only consulted for
#: load kinds the house validator leaves unconstrained: a light or a fan on this
#: product is on a bistable relay, which is the reason the product exists.
#: Everything else falls back to fail-open, which is also what
#: ``sim.world.house`` assumes when it validates a channel that omits the key.
_DEFAULT_RELAY_KIND = {
    LoadKind.LIGHT: RelayKind.LATCHING,
    LoadKind.FAN: RelayKind.LATCHING,
}


class VirtualSwitchModule(VirtualDevice):
    """Four relay channels, four wall-switch inputs, one BL0940.

    Entities: ``relay1``..``relay4`` (switch), ``wall1``..``wall4``
    (binary_sensor), ``hold1``..``hold4`` (switch), and ``meter_voltage`` /
    ``meter_current`` / ``meter_power`` / ``meter_energy`` (sensor).

    Config keys (from the house YAML ``devices:`` block):
        channels: list of ``{relay, load, load_kind, relay_kind, restore_mode,
            wall_switch, allow_restore_on_power}``.
        relay_count: board channel count; defaults to four.
        meter_loads: loads the CT encircles.  Defaults to this module's own
            channel loads, which is where the clamp physically sits.
        meter_calibration: bench constants for the BL0940.
        meter_noise: ADC noise half-bands, for anti-creep scenarios.
        tick_period: telemetry period; defaults to the world's physics tick so
            an eight-week run does not schedule five million callbacks.
    """

    device_type = "switch4"

    #: Set in :meth:`build_entities`, which runs before the first boot.
    relay_count: int
    wall_switch_wired: Dict[int, bool]
    meter: BL0940

    def build_entities(self) -> None:
        specs = channel_specs(self)
        self.relay_count = int(self.config.get("relay_count", DEFAULT_RELAY_COUNT))
        beyond = sorted(index for index in specs if not 1 <= index <= self.relay_count)
        if beyond:
            # Silently dropping the channel would leave a configured load with
            # nothing driving it, which reads downstream as "the light never
            # came on" rather than "the house file names a relay that is not
            # on the board".
            raise ValueError(
                f"{self.name}: channel(s) {beyond} are outside relay1.."
                f"relay{self.relay_count} on a {self.device_type} board"
            )
        #: Whether an actual switch is wired to each input.  The entity exists
        #: either way; this records what the installer did.
        self.wall_switch_wired: Dict[int, bool] = {}

        for index in range(1, self.relay_count + 1):
            spec = specs.get(index, {})
            channel = self.add_channel(self._build_channel(index, spec), with_hold=True)
            self.add_wall_switch(index, channel)
            self.wall_switch_wired[index] = bool(spec.get("wall_switch", False))

        self.meter = BL0940(
            self,
            self.world,
            prefix="meter_",
            loads=self._meter_loads(specs),
            calibration=self.config.get("meter_calibration"),
            noise=self.config.get("meter_noise"),
        )
        self.meter.build_entities()

        # Set before boot() registers the tick timer.
        self.tick_period = resolve_tick_period(self)

    # ------------------------------------------------------------------ config

    def _build_channel(self, index: int, spec: Mapping[str, Any]) -> RelayChannel:
        """Build one relay channel, defaulting lights and fans to a latching relay."""
        kind = load_kind_for(self, spec, spec.get("load"))
        return build_relay_channel(
            self,
            index,
            spec,
            default_relay_kind=_DEFAULT_RELAY_KIND.get(kind, RelayKind.NON_LATCHING),
        )

    def _meter_loads(self, specs: Mapping[int, Mapping[str, Any]]) -> List[str]:
        """Loads the CT encircles -- exactly this module's own channels.

        The clamp goes around the module's live feed, so it sees every channel
        on this board and nothing on any other.  Summing one load more or one
        load less would make every energy figure downstream a fiction, so the
        list is built from the channel config rather than guessed.
        """
        configured = self.config.get("meter_loads")
        names = (
            list(configured)
            if configured is not None
            else [
                spec["load"]
                for _index, spec in sorted(specs.items())
                if spec.get("load")
            ]
        )
        seen: Dict[str, None] = {}
        for name in names:
            seen.setdefault(name, None)
        return list(seen)

    # ------------------------------------------------------------------ access

    def wall(self, index: int) -> WallSwitchInput:
        """The wall-switch input on channel ``index``."""
        try:
            return self.wall_switches[f"wall{index}"]
        except KeyError:
            raise KeyError(
                f"{self.name}: no wall switch {index}; "
                f"have {sorted(self.wall_switches)}"
            ) from None

    def flip_wall(self, index: int, times: int = 1) -> None:
        """Move the wall switch ``times`` times.  Debounce still applies."""
        for _ in range(max(0, int(times))):
            self.wall(index).flip()

    # ------------------------------------------------------------------- ticks

    def on_tick(self, dt: float) -> None:
        self.meter.tick(dt)
