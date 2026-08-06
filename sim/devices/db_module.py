"""The distribution-board module -- ``device_type = "db_module"``.

This is the node that lives inside the DB, behind the main switch, next to the
inverter changeover.  It does two jobs that no other node can do:

* It switches the loads that are too big or too dangerous for a wall plate --
  the geyser, the pump -- through coil contactors.  There are no wall switches
  on this board.  Nobody stands in front of a distribution board and flicks a
  3 kW element on by hand, and a contactor that could hold its contact through
  a power cut would re-energise that element in an empty house.  Every channel
  here is fail-open by construction, which is enforced twice: once by
  :class:`~sim.devices.base.RelayChannel` for the load kinds that can injure or
  ignite, and once by this class for the board as a whole.

* It carries the **grid-side voltage sense**, and the position of that sense is
  the single most load-bearing wiring decision in the product.  It sits
  *before* the inverter changeover contactor, on the utility side.  During a
  KSEB outage the inverter picks the house up, the lights stay on and both
  BL0940s keep seeing current -- and ``grid_voltage`` reads ``0.0 V``.  That
  disagreement between "the meters see load" and "the mains sense sees nothing"
  is the *only* observable that tells the hub the house is on inverter, and
  everything downstream (KSEB tariff accounting, the runtime estimate, the
  refusal to start a geyser on battery) is built on it.

Two consequences of that follow directly, and they point in opposite
directions:

* ``grid_voltage`` publishes ``0.0`` in an outage and is **never**
  ``UNAVAILABLE`` for that reason.  Zero volts on a dead mains feed is a
  measurement, not an absence of one: the sense circuit is powered, working,
  and correctly reporting that there is nothing there.
* ``grid_frequency`` publishes ``UNAVAILABLE`` in the same instant.  Frequency
  is a property of a waveform, and there is no waveform on the mains side to
  have one.  Publishing ``0.0 Hz`` would be a number nobody can distinguish
  from a broken zero-cross detector, and any "grid frequency dropped to zero"
  alarm built on it would be measuring our own fiction.

Nothing else on this board decides anything.  The contactors switch when told,
the meters measure what their CTs encircle, and the grid sense reports what is
on the utility side of the changeover.  Whether a geyser *should* run at 03:00
is the hub's problem, in Phase 3, where changing the answer does not require
reflashing a device sitting behind a main switch.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Sequence

from sim.devices.base import (
    RelayChannel,
    RelayKind,
    UnsafeChannelConfig,
    VirtualDevice,
)
from sim.devices.common import (
    add_sensor,
    build_relay_channel,
    channel_specs,
    resolve_tick_period,
)
from sim.devices.metering import BL0940
from sim.esphome_api import UNAVAILABLE, Entity

__all__ = ["VirtualDBModule", "DEFAULT_CONTACTOR_COUNT"]

#: Contactor outputs on the board.  Frozen: Phase 2 diffs this entity set
#: against the compiled ESPHome one, so an unused channel still exists as an
#: entity -- the output is on the PCB whether or not the installer wired it.
DEFAULT_CONTACTOR_COUNT = 4

#: ``meter_a: main`` in a house file means "the CT is around the incomer", i.e.
#: it encircles every load in the house.  Spelled as a token rather than as a
#: list because the whole point of an incomer CT is that it measures whatever
#: is downstream of it, including loads added after the house file was written.
_MAIN_TOKENS = frozenset({"main", "mains", "all", "house", "incomer"})

#: ``meter_b: none`` means the second CT was never fitted.  An unfitted CT is
#: not a CT reading zero -- see :meth:`VirtualDBModule._resolve_ct`.
_UNFITTED_TOKENS = frozenset({"none", "unfitted", "absent"})


class VirtualDBModule(VirtualDevice):
    """Four contactors, two BL0940s and a mains-side voltage sense.

    Entities: ``relay1``..``relay4`` (switch), ``meter_a_voltage`` /
    ``meter_a_current`` / ``meter_a_power`` / ``meter_a_energy`` and the
    matching ``meter_b_*`` (sensor), ``grid_voltage`` (sensor, V) and
    ``grid_frequency`` (sensor, Hz).

    There are deliberately no ``wall1``..``wall4`` and no ``hold1``..``hold4``
    entities.  A manual hold is a gesture made at a wall plate by somebody
    standing in the room, and there is no wall plate here.

    Config keys (from the house YAML ``devices:`` block):
        channels: list of ``{relay, load, load_kind, restore_mode,
            allow_restore_on_power}``.  ``relay_kind`` may be stated but may
            only ever be ``non_latching``; see :meth:`_build_channel`.
        contactor_count: board channel count; defaults to four.
        meter_a / meter_b: what each CT encircles.  Either the token ``main``
            (every load in the house -- the incomer CT), a single load name, a
            list of load names, or ``none`` for a CT that was not fitted.
            ``meter_a`` defaults to ``main`` and ``meter_b`` to this board's
            own switched loads.  ``meter_a_loads`` / ``meter_b_loads`` are
            accepted as explicit list-only spellings of the same thing.
        meter_a_calibration / meter_b_calibration: bench constants.
        meter_a_noise / meter_b_noise: ADC noise half-bands.
        tick_period: telemetry period; defaults to the world's physics tick so
            an eight-week run does not schedule five million callbacks.
    """

    device_type = "db_module"

    #: Set in :meth:`build_entities`, which runs before the first boot.
    contactor_count: int
    meter_a: BL0940
    meter_b: BL0940
    grid_voltage_entity: Entity
    grid_frequency_entity: Entity

    def build_entities(self) -> None:
        specs = channel_specs(self)
        self.contactor_count = int(
            self.config.get("contactor_count", DEFAULT_CONTACTOR_COUNT)
        )
        beyond = sorted(i for i in specs if not 1 <= i <= self.contactor_count)
        if beyond:
            # Dropping the channel silently would leave a configured geyser
            # with nothing driving it, which reads downstream as "the geyser
            # never came on" rather than "the house file names a contactor that
            # is not on the board".
            raise ValueError(
                f"{self.name}: channel(s) {beyond} are outside relay1.."
                f"relay{self.contactor_count} on a {self.device_type} board"
            )

        for index in range(1, self.contactor_count + 1):
            self.add_channel(self._build_channel(index, specs.get(index, {})))

        self.meter_a = self._build_meter("meter_a", specs, default="main")
        self.meter_b = self._build_meter(
            "meter_b", specs, default=self._switched_loads(specs)
        )
        self._build_grid_sense()

        # Set before boot() registers the tick timer.
        self.tick_period = resolve_tick_period(self)

    # ------------------------------------------------------------------ config

    def _build_channel(self, index: int, spec: Mapping[str, Any]) -> RelayChannel:
        """Build one contactor channel, refusing anything that could latch.

        The relay kind is not a preference on this board, it is a bill of
        materials: a DB module fits coil contactors, and a coil contactor drops
        out when its supply goes.  A stated ``relay_kind: latching`` is
        therefore always a config error here -- but the *reason* it is an error
        differs by load, so the channel is constructed first and lets
        :class:`~sim.devices.base.RelayChannel` speak for the load kinds whose
        hazard is specific (a geyser element, a pump running dry).  Only if it
        stays quiet does the board-level rule raise.
        """
        channel = build_relay_channel(
            self, index, spec, default_relay_kind=RelayKind.NON_LATCHING
        )
        if channel.relay_kind is RelayKind.LATCHING:
            raise UnsafeChannelConfig(
                f"{self.name}: channel relay{index} asks for a latching relay. A "
                "distribution board fits coil contactors, which open when the "
                "supply goes; every channel on this board is fail-open by "
                "construction. A load that wants to survive an outage in state "
                "belongs on a switch module, not behind the main switch."
            )
        return channel

    def _switched_loads(self, specs: Mapping[int, Mapping[str, Any]]) -> List[str]:
        """Loads this board's own contactors drive, in channel order."""
        names: Dict[str, None] = {}
        for _index, spec in sorted(specs.items()):
            load = spec.get("load")
            if load:
                names.setdefault(load, None)
        return list(names)

    # ------------------------------------------------------------------ meters

    def _build_meter(
        self,
        key: str,
        specs: Mapping[int, Mapping[str, Any]],
        *,
        default: Any,
    ) -> BL0940:
        value = self.config.get(f"{key}_loads")
        if value is None:
            value = self.config.get(key, default)
        meter = BL0940(
            self,
            self.world,
            prefix=f"{key}_",
            loads=self._resolve_ct(key, value),
            calibration=self.config.get(f"{key}_calibration"),
            noise=self.config.get(f"{key}_noise"),
        )
        meter.build_entities()
        return meter

    def _resolve_ct(self, key: str, value: Any) -> List[str]:
        """Turn a ``meter_a`` / ``meter_b`` config value into load names.

        An incomer CT and a sub-circuit CT are physically different
        installations, so they are spelled differently: ``main`` follows the
        house as loads are added to it, while an explicit list is exactly the
        circuit the clamp is around.  Summing one load more or one load less
        than the CT really encircles would make every energy figure downstream
        a fiction, which is why an unrecognised value raises here rather than
        quietly metering nothing.

        Args:
            key: ``"meter_a"`` or ``"meter_b"``, for the error message.
            value: the configured value: a token, a load name, or a list.

        Returns:
            Load names the CT encircles.  Empty means the CT was not fitted.
        """
        if value is None:
            return []
        if isinstance(value, str):
            token = value.strip().lower()
            if token in _MAIN_TOKENS:
                # The incomer sees everything downstream of it -- including the
                # sub-circuits the other CT also sees.  That double-count is
                # correct: it is what an incomer clamp physically measures, and
                # the hub subtracts rather than the device guessing.
                return list(self.world.loads)
            if token in _UNFITTED_TOKENS:
                return []
            return [value]
        if isinstance(value, Sequence):
            return [str(name) for name in value]
        raise ValueError(
            f"{self.name}: {key} must be a load name, a list of load names, "
            f"one of {sorted(_MAIN_TOKENS)}, or one of "
            f"{sorted(_UNFITTED_TOKENS)}; got {value!r}"
        )

    def meter(self, letter: str) -> BL0940:
        """The BL0940 on CT ``"a"`` or ``"b"``."""
        try:
            return {"a": self.meter_a, "b": self.meter_b}[letter.strip().lower()]
        except KeyError:
            raise KeyError(f"{self.name}: no meter {letter!r}; have 'a' and 'b'") from None

    # -------------------------------------------------------------- grid sense

    def _build_grid_sense(self) -> None:
        """Register the two utility-side sense entities.

        Both read the mains side of the changeover contactor.  Neither reads
        the inverter: an inverter's output is measured by the BL0940s, which is
        where a load actually is, and duplicating it here would destroy the one
        discrimination this sense exists to make.
        """
        self.grid_voltage_entity = add_sensor(
            self.api,
            "grid_voltage",
            "Grid Voltage",
            unit_of_measurement="V",
            device_class="voltage",
            accuracy_decimals=1,
        )
        self.grid_frequency_entity = add_sensor(
            self.api,
            "grid_frequency",
            "Grid Frequency",
            unit_of_measurement="Hz",
            device_class="frequency",
            accuracy_decimals=2,
        )

    def _publish_grid_sense(self) -> None:
        grid = self.world.grid
        # Straight through, no rounding: accuracy_decimals is how a reading is
        # displayed, not how precisely it was taken, and rounding at the source
        # would quietly change what an assertion compares against.
        self.grid_voltage_entity.publish(float(grid.mains_voltage))

        if grid.mains_present:
            self.grid_frequency_entity.publish(float(grid.frequency))
        else:
            # Deliberately not ``grid.mains_frequency``, which answers 0.0 with
            # no mains.  Zero volts is a real measurement of a dead feed; zero
            # hertz is not a measurement of anything, because frequency is a
            # property of a waveform and there is no waveform to have one. A
            # zero-cross detector with a cut track reports exactly 0.0 Hz too,
            # and the hub must not have to guess which one it is looking at.
            self.grid_frequency_entity.publish(UNAVAILABLE)

    # ------------------------------------------------------------------- ticks

    def on_tick(self, dt: float) -> None:
        self.meter_a.tick(dt)
        self.meter_b.tick(dt)
        self._publish_grid_sense()
