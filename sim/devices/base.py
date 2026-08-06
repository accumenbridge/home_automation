"""Base class for every virtual device.

A virtual device is not a mock.  It owns an :class:`~sim.esphome_api.APIServer`
with the same entity set the real ESPHome node will expose, it boots and
reboots, it loses its radio and gets it back, and its on-device reflexes keep
working while all of that happens.  Nothing here may consult a controller: the
whole point of Phase 1 is to prove the device stands on its own.

The two on-device behaviours the architecture actually permits live in this
file, because both are safety-critical and must be identical across every
device type:

* :class:`RelayChannel` -- latching vs fail-open relays and what each does when
  power comes back.  A latching relay holds a light through an outage, which is
  correct.  The same relay on a geyser would re-energise a 3 kW heating element
  in an empty house, which is why heating loads are refused a latching channel
  at construction time rather than at review time.
* :class:`WallSwitchInput` -- the wall-switch-to-relay reflex and the triple
  flip that raises a manual hold.  This is a direct port of the ESPHome lambda
  in ``firmware/packages/switch4.yaml``, ``millis()`` and all.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from enum import Enum
from typing import Any, Callable, Dict, List, Optional

from sim.clock import VirtualClock
from sim.esphome_api import (
    UNAVAILABLE,
    APIServer,
    DeviceInfo,
    Entity,
    EntityKind,
)

__all__ = [
    "RelayKind",
    "FAIL_OPEN_LOADS",
    "DEFAULT_OFF_LOADS",
    "RestoreMode",
    "LoadKind",
    "HEATING_LOADS",
    "RelayChannel",
    "WallSwitchInput",
    "VirtualDevice",
    "UnsafeChannelConfig",
    "ESPHOME_DEFAULT_REBOOT_TIMEOUT_S",
]

#: ESPHome default; also the Veyviz firmware version string under test.
ESPHOME_VERSION = "2025.5.0"
VEYVIZ_FIRMWARE_VERSION = "0.1.0"

#: How long a manual hold survives before releasing itself.
HOLD_DURATION_S = 2 * 60 * 60

#: Triple-flip detection window, matching the firmware lambda.
TRIPLE_FLIP_WINDOW_MS = 3000
TRIPLE_FLIP_COUNT = 3

#: GPIO debounce on wall switch inputs.
WALL_SWITCH_DEBOUNCE_S = 0.040

#: ESPHome's ``api: reboot_timeout:`` default. A stock node reboots itself when
#: no API client has connected for fifteen minutes -- which quietly contradicts
#: rule 2, since a hub outage longer than that would have every node in the
#: house rebooting on a loop. Veyviz firmware must set ``reboot_timeout: 0s``,
#: and the simulator defaults to disabled to match. Scenarios can set the stock
#: value to prove the config is load-bearing rather than decorative.
ESPHOME_DEFAULT_REBOOT_TIMEOUT_S = 15 * 60


class UnsafeChannelConfig(ValueError):
    """Raised when a channel is wired in a way that could hurt someone."""


class RelayKind(str, Enum):
    #: Bistable relay.  Holds its contact position with no coil current, so it
    #: survives a power cut in whatever state it was left in.
    LATCHING = "latching"
    #: Ordinary coil relay.  Loses power, opens.  Fail-open is the safe state
    #: for anything that heats or pumps.
    NON_LATCHING = "non_latching"


class RestoreMode(str, Enum):
    """What the channel does at boot -- ESPHome's ``restore_mode``."""

    #: Read the physical contact position and report it.  Only meaningful for a
    #: latching relay, which actually has a position to read.
    SENSE_ACTUAL = "sense_actual"
    #: Come up off, always, regardless of what happened before.
    ALWAYS_OFF = "always_off"
    #: Restore the last state the device recorded in flash.
    RESTORE_LAST = "restore_last"


class LoadKind(str, Enum):
    LIGHT = "light"
    FAN = "fan"
    SOCKET = "socket"
    GEYSER = "geyser"
    PUMP = "pump"
    AC = "ac"
    MOTOR = "motor"
    BARRIER = "barrier"
    POOJA_LAMP = "pooja_lamp"
    OTHER = "other"


#: Loads whose unattended start can injure someone or start a fire.  A latching
#: relay on any of these is a wiring defect, not a preference, and there is no
#: escape hatch: a geyser's hazard is a dry element in an empty tank, a pump's
#: is running dry, a motor's and a barrier's is a moving part with a hand near
#: it.  A gate barrier is on this list because it is the one load here that can
#: crush a person.
FAIL_OPEN_LOADS = frozenset(
    {LoadKind.GEYSER, LoadKind.PUMP, LoadKind.MOTOR, LoadKind.BARRIER}
)

#: Loads that should come up off after a power event, but where resuming is a
#: defensible choice an installer may make explicitly.  An AC restarting
#: unattended costs money; it does not start a fire, and its compressor has its
#: own restart lockout.  A server-closet or vaccine-room AC genuinely wants to
#: resume, and refusing to represent that install would push the installer into
#: bypassing the relay entirely -- which is worse.  Opting in requires stating a
#: reason via ``allow_restore_on_power``, so the choice is auditable.
DEFAULT_OFF_LOADS = FAIL_OPEN_LOADS | {LoadKind.AC, LoadKind.POOJA_LAMP}

#: Retained name for the fail-open set.
HEATING_LOADS = FAIL_OPEN_LOADS

# LoadKind.SOCKET is deliberately in neither set, and the reasoning is worth
# writing down because it looks like an oversight.  A general-purpose socket can
# have anything plugged into it, immersion rods included -- but a socket on a
# latching relay behaves exactly like a socket with no relay at all: live again
# when the power returns.  We would not be adding a hazard, we would be leaving
# the existing one alone.  Forcing sockets fail-open, by contrast, kills the
# fridge after every outage and spoils a freezer full of food, which is a new
# hazard we invented.  The protection sockets actually need is the rule that
# nothing may automate them -- enforced in the hub, and asserted by
# test_sockets_never_presence_driven.

#: Fields that change what a channel is allowed to do, and therefore have to be
#: re-checked when they are assigned rather than only at construction.
_SAFETY_FIELDS = frozenset(
    {"load_kind", "relay_kind", "restore_mode", "allow_restore_on_power"}
)


@dataclass
class RelayChannel:
    """One relay output and the load hanging off it.

    ``physical_state`` is the contact position -- the thing that actually
    decides whether current flows.  ``entity.state`` is what the device
    *reports*.  They are separate on purpose: a latching relay's contact
    survives a reboot while the firmware's memory of it does not, and the boot
    path has to reconcile the two by sensing rather than assuming.
    """

    index: int
    object_id: str
    name: str
    load_kind: LoadKind = LoadKind.OTHER
    relay_kind: RelayKind = RelayKind.NON_LATCHING
    #: ``None`` resolves per relay type in :meth:`__post_init__`.  Defaulting a
    #: latching channel to ALWAYS_OFF would have the firmware pulse the reset
    #: coil at boot and open a contact that survived the outage -- silently
    #: cancelling the entire reason for fitting a latching relay.
    restore_mode: Optional[RestoreMode] = None
    #: Name of the load in the world model, if this channel drives one.
    load: Optional[str] = None
    physical_state: bool = False
    #: Last state written to flash, for RESTORE_LAST channels.
    remembered_state: bool = False
    #: Why this channel is allowed to resume after a power event.  Required to
    #: opt a DEFAULT_OFF_LOADS channel out of ALWAYS_OFF; never accepted for a
    #: FAIL_OPEN_LOADS channel.
    allow_restore_on_power: Optional[str] = None
    entity: Optional[Entity] = None
    hold_entity: Optional[Entity] = None
    #: Virtual time at which a manual hold expires, persisted across reboots so
    #: a blink cannot silently discard the customer's "leave this alone".
    hold_until: Any = None
    _device: Optional["VirtualDevice"] = field(default=None, repr=False)
    _hold_handle: Any = field(default=None, repr=False)
    _initialised: bool = field(default=False, repr=False)

    def __post_init__(self) -> None:
        if self.restore_mode is None:
            self.restore_mode = (
                RestoreMode.SENSE_ACTUAL
                if self.relay_kind is RelayKind.LATCHING
                else RestoreMode.ALWAYS_OFF
            )
        self.validate()
        self._initialised = True

    def __setattr__(self, name: str, value: Any) -> None:
        """Re-validate whenever a safety-relevant field is reassigned.

        Construction-time validation alone is not a guarantee: relabelling a
        socket channel as a geyser after the fact would otherwise walk straight
        past every check in :meth:`validate`.
        """
        object.__setattr__(self, name, value)
        if name in _SAFETY_FIELDS and getattr(self, "_initialised", False):
            self.validate()

    def validate(self) -> None:
        """Refuse a wiring that could start a hazardous load unattended."""
        if self.load_kind in FAIL_OPEN_LOADS and self.relay_kind is RelayKind.LATCHING:
            raise UnsafeChannelConfig(
                f"channel {self.object_id!r} drives a {self.load_kind.value} on a "
                "latching relay: it would hold contact through a power cut and "
                "re-energise unattended. Loads that can injure or ignite must be "
                "fail-open (RelayKind.NON_LATCHING)."
            )
        if self.restore_mode is RestoreMode.ALWAYS_OFF:
            return
        if self.load_kind in FAIL_OPEN_LOADS:
            raise UnsafeChannelConfig(
                f"channel {self.object_id!r} drives a {self.load_kind.value} with "
                f"restore_mode={self.restore_mode.value}: it must come up OFF after "
                "any power event (RestoreMode.ALWAYS_OFF). This one has no override."
            )
        if self.load_kind in DEFAULT_OFF_LOADS and not self.allow_restore_on_power:
            raise UnsafeChannelConfig(
                f"channel {self.object_id!r} drives a {self.load_kind.value} with "
                f"restore_mode={self.restore_mode.value}. That is allowed, but not "
                "by accident: set allow_restore_on_power to the reason this install "
                "needs it (e.g. 'server closet AC must resume after an outage')."
            )

    # ------------------------------------------------------------------ state

    @property
    def state(self) -> bool:
        return self.physical_state

    def set(self, on: bool, *, source: str = "api") -> None:
        """Drive the contact and the load behind it."""
        if self._device is not None and not self._device.powered:
            # An unpowered coil driver cannot move a contact.  Silently doing so
            # would let a scenario "prove" a relay responded during a blackout.
            return
        on = bool(on)
        changed = on != self.physical_state
        self.physical_state = on
        self.remembered_state = on
        if self.entity is not None:
            self.entity.publish(on)
        if self._device is not None:
            self._device._drive_load(self, on)
            if changed:
                self._device.log_event(
                    "relay.changed",
                    channel=self.object_id,
                    state="on" if on else "off",
                    source=source,
                    load=self.load,
                )

    def toggle(self, *, source: str = "api") -> None:
        self.set(not self.physical_state, source=source)

    # ------------------------------------------------------------- power loss

    def on_power_loss(self) -> None:
        """Physics of losing the supply, before any firmware runs."""
        if self.relay_kind is RelayKind.NON_LATCHING:
            # The coil drops out.  Contact opens.  No code involved.
            self.physical_state = False
        # A latching relay keeps its contact position; nothing happens here.

    def on_boot(self) -> None:
        """Decide the reported state at boot.

        ``SENSE_ACTUAL`` reads the contact -- the only correct thing to do with
        a latching relay, because firmware has no idea what happened while it
        was unpowered.  ``ALWAYS_OFF`` forces the contact open, which for a
        fail-open channel is already true and for anything else is the
        conservative choice.
        """
        if self.restore_mode is RestoreMode.ALWAYS_OFF:
            self.physical_state = False
        elif self.restore_mode is RestoreMode.RESTORE_LAST:
            self.physical_state = self.remembered_state
        # SENSE_ACTUAL: physical_state already holds the true contact position.
        if self.entity is not None:
            self.entity.publish(self.physical_state)
        if self._device is not None:
            self._device._drive_load(self, self.physical_state)

    # -------------------------------------------------------------- hold flag

    @property
    def held(self) -> bool:
        return bool(self.hold_entity is not None and self.hold_entity.state is True)

    def set_hold(self, on: bool, *, remaining: Optional[float] = None) -> None:
        """Raise or clear the manual hold, auto-releasing after two hours."""
        if self.hold_entity is None:
            return
        device = self._device
        self.cancel_hold_timer()
        self.hold_entity.publish(bool(on))
        if on and device is not None:
            duration = HOLD_DURATION_S if remaining is None else remaining
            self.hold_until = device.clock.now + timedelta(seconds=duration)
            self._hold_handle = device.clock.after(
                duration,
                lambda: self.set_hold(False),
                name=f"hold-release:{self.object_id}",
            )
            if remaining is None:
                device.log_event("hold.set", channel=self.object_id)
        elif not on:
            self.hold_until = None
            if device is not None:
                device.log_event("hold.released", channel=self.object_id)

    def cancel_hold_timer(self) -> None:
        """Drop the auto-release timer without clearing the hold itself.

        Used when the chip stops: the timer lived in RAM and dies with it, but
        the customer's intent did not expire just because the power blinked.
        """
        if self._device is not None and self._hold_handle is not None:
            self._device.clock.cancel(self._hold_handle)
        self._hold_handle = None

    def republish_hold(self) -> None:
        """Restore the hold at boot, re-arming it for whatever time is left.

        A triple flip means "leave this channel alone". Letting a two-second
        outage discard that would teach the customer the gesture is unreliable,
        which is worse than not offering it.
        """
        if self.hold_entity is None or self._device is None:
            return
        now = self._device.clock.now
        if self.hold_until is not None and self.hold_until > now:
            self.set_hold(True, remaining=(self.hold_until - now).total_seconds())
        else:
            self.hold_until = None
            self.hold_entity.publish(False)


class WallSwitchInput:
    """A physical wall switch wired to a GPIO, and the reflex it drives.

    The reflex is deliberately dumb and deliberately local: GPIO edge -> toggle
    the relay on the same chip.  No network, no hub, no cloud.  It is the one
    piece of behaviour that has to survive everything else being dead.

    Both edges toggle.  That is correct for the ordinary latching wall switches
    in Indian houses: the moment anyone uses the app, the switch's physical
    position stops matching the load, so "up means on" is already false and
    edge-triggered toggling is the only behaviour that stays sane.
    """

    def __init__(
        self,
        device: "VirtualDevice",
        channel: RelayChannel,
        entity: Entity,
        *,
        debounce_s: float = WALL_SWITCH_DEBOUNCE_S,
    ) -> None:
        self.device = device
        self.channel = channel
        self.entity = entity
        self.debounce_s = debounce_s
        self.position = False
        # State for the triple-flip detector, mirroring the firmware lambda's
        # `static uint32_t last; static uint8_t n;`.
        self._last_ms = 0
        self._flip_count = 0
        self._pending = None

    def flip(self) -> None:
        """Somebody moved the switch."""
        self.set_position(not self.position)

    def set_position(self, up: bool) -> None:
        up = bool(up)
        if up == self.position:
            return
        self.position = up
        if self._pending is not None:
            self.device.clock.cancel(self._pending)
        self._pending = self.device.clock.after(
            self.debounce_s, self._settled, name=f"debounce:{self.entity.object_id}"
        )

    def _settled(self) -> None:
        self._pending = None
        if not self.device.powered:
            # No supply, no reflex.  A dead ESP32 cannot switch a relay, and
            # pretending otherwise would hide a real failure mode.
            return
        self.entity.publish(self.position)
        self.channel.toggle(source="wall")
        self._count_flip()

    def _count_flip(self) -> None:
        now_ms = self.device.clock.millis()
        if now_ms - self._last_ms > TRIPLE_FLIP_WINDOW_MS:
            self._flip_count = 0
        self._last_ms = now_ms
        self._flip_count += 1
        if self._flip_count >= TRIPLE_FLIP_COUNT:
            self.channel.set_hold(True)
            self._flip_count = 0

    def reset(self) -> None:
        """Clear the reflex's volatile state, exactly as a chip reset does.

        A GPIO edge waiting out its debounce lives in RAM.  A reset destroys it:
        real ESPHome re-reads the *pin level* at boot, it never replays a queued
        edge.  Dropping ``_pending`` here is what stops a switch flipped in the
        dark during an outage from toggling a relay milliseconds after the
        device reboots -- on the far side of the ALWAYS_OFF policy that had just
        run, and logged as a legitimate wall-switch toggle.
        """
        if self._pending is not None:
            self.device.clock.cancel(self._pending)
            self._pending = None
        self._last_ms = 0
        self._flip_count = 0

    def republish_position(self) -> None:
        """Publish the pin level at boot, the way ESPHome reads GPIO on start."""
        self.entity.publish(self.position)


class VirtualDevice:
    """Common behaviour for every simulated ESP32-C3 node.

    Subclasses build their entity set in :meth:`build_entities` and integrate
    their physics in :meth:`on_tick`.
    """

    #: Overridden by subclasses; used in the device manifest and docs.
    device_type: str = "generic"
    model: str = "ESP32-C3-MINI-1"
    #: Seconds between physics/telemetry ticks for this device.
    tick_period: float = 1.0

    def __init__(
        self,
        name: str,
        world: Any,
        *,
        clock: Optional[VirtualClock] = None,
        config: Optional[Dict[str, Any]] = None,
        encryption_key: str = "sim-noise-key",
        mac: Optional[str] = None,
    ) -> None:
        self.name = name
        self.world = world
        self.clock: VirtualClock = clock or world.clock
        self.config: Dict[str, Any] = dict(config or {})
        self.channels: Dict[str, RelayChannel] = {}
        self.wall_switches: Dict[str, WallSwitchInput] = {}

        self.api = APIServer(
            DeviceInfo(
                name=name,
                model=self.model,
                mac_address=mac or _fake_mac(name),
                esphome_version=ESPHOME_VERSION,
                friendly_name=self.config.get("friendly_name", name),
            ),
            encryption_key=encryption_key,
        )

        #: Supply present at the device's own power rail.
        self.powered = True
        self.booted = False
        self.boot_time = self.clock.now
        self.boot_count = 0
        #: ESPHome's ``status_led`` component -- no entity, just an LED.
        #: Real behaviour: dark when healthy, slow blink on a warning, fast
        #: blink on an error. "No API client connected" counts as a warning, so
        #: a real unit blinks for the whole time the hub is down -- worth
        #: knowing before a customer reports every node "flashing".
        self.status_led = "fast_blink"
        #: Seconds with no API client before the node reboots itself.
        #: 0 disables, which is what Veyviz firmware must configure.
        self.api_reboot_timeout = float(
            self.config.get("api_reboot_timeout", 0.0)
        )
        self._clientless_for = 0.0
        #: Radio state.  Independent of ``powered``: WiFi can drop while the
        #: chip runs perfectly well, which is exactly the case that matters.
        self.wifi_up = True
        self.wifi_rssi = -55.0
        self.ap_fallback_active = False
        self.factory_reset_count = 0

        self._tick_handle = None
        self._entities_built = False

        self.build_base_entities()
        self.build_entities()
        self._entities_built = True
        self.boot()

    # ------------------------------------------------------------- entity set

    def build_base_entities(self) -> None:
        """Entities every device gets from ``firmware/packages/base.yaml``."""
        api = self.api
        api.add(
            "veyviz_version",
            "Veyviz Version",
            EntityKind.TEXT_SENSOR,
            entity_category="diagnostic",
        )
        api.add(
            "device_type",
            "Device Type",
            EntityKind.TEXT_SENSOR,
            entity_category="diagnostic",
        )
        api.add(
            "uptime",
            "Uptime",
            EntityKind.SENSOR,
            unit_of_measurement="s",
            device_class="duration",
            accuracy_decimals=0,
            entity_category="diagnostic",
        )
        api.add(
            "wifi_signal",
            "WiFi Signal",
            EntityKind.SENSOR,
            unit_of_measurement="dBm",
            device_class="signal_strength",
            accuracy_decimals=0,
            entity_category="diagnostic",
        )
        api.add(
            "status",
            "Status",
            EntityKind.BINARY_SENSOR,
            device_class="connectivity",
            entity_category="diagnostic",
        )
        restart = api.add(
            "restart", "Restart", EntityKind.BUTTON, entity_category="config"
        )
        restart.command_handler = lambda _cmd: self.reboot(reason="restart_button")
        factory = api.add(
            "factory_reset",
            "Factory Reset",
            EntityKind.BUTTON,
            entity_category="config",
        )
        factory.command_handler = lambda _cmd: self.factory_reset()

    def build_entities(self) -> None:
        """Subclass hook: register the device-specific entity set."""

    # ----------------------------------------------------------- channel help

    def add_channel(self, channel: RelayChannel, *, with_hold: bool = False) -> RelayChannel:
        """Register a relay channel and its switch entity."""
        channel.validate()
        channel._device = self
        entity = self.api.add(
            channel.object_id,
            channel.name,
            EntityKind.SWITCH,
            icon=_icon_for(channel.load_kind),
            # A latching relay's reported state is a genuine reading of the
            # contact, so it is not an assumed state.  Nothing here is assumed.
            assumed_state=False,
        )
        entity.command_handler = _switch_command(channel)
        channel.entity = entity
        if with_hold:
            hold = self.api.add(
                f"hold{channel.index}",
                f"{channel.name} Manual Hold",
                EntityKind.SWITCH,
                icon="mdi:hand-back-right",
                entity_category="config",
            )
            hold.state = False
            hold.command_handler = lambda cmd, ch=channel: ch.set_hold(
                bool(cmd.get("state"))
            )
            channel.hold_entity = hold
        self.channels[channel.object_id] = channel
        return channel

    def add_wall_switch(
        self, index: int, channel: RelayChannel, *, object_id: Optional[str] = None
    ) -> WallSwitchInput:
        entity = self.api.add(
            object_id or f"wall{index}",
            f"Wall Switch {index}",
            EntityKind.BINARY_SENSOR,
            entity_category="diagnostic",
        )
        entity.state = False
        wall = WallSwitchInput(self, channel, entity)
        self.wall_switches[entity.object_id] = wall
        return wall

    def channel(self, object_id: str) -> RelayChannel:
        try:
            return self.channels[object_id]
        except KeyError:
            raise KeyError(
                f"{self.name}: no channel {object_id!r}; have {sorted(self.channels)}"
            ) from None

    # ------------------------------------------------------------- boot/power

    def boot(self) -> None:
        """Come up: reconcile relay state, publish identity, start ticking."""
        self.booted = True
        self.boot_count += 1
        self.boot_time = self.clock.now
        self.status_led = "slow_blink"

        for channel in self.channels.values():
            if channel.relay_kind is RelayKind.NON_LATCHING:
                # On an ESP32-C3 a software reset returns the driver pad to its
                # reset default -- input, no drive -- so a coil relay really does
                # release for the few hundred milliseconds of reset, bootloader
                # and init.  Emitting that transient matters: it is enough to
                # trip a compressor's restart lockout, and a simulator that
                # skipped it would hide the glitch until the bench unit arrives.
                self._drive_load(channel, False)
        for channel in self.channels.values():
            channel.on_boot()
            channel.republish_hold()
        for wall in self.wall_switches.values():
            wall.reset()
            wall.republish_position()

        self.api.entity("veyviz_version").publish(VEYVIZ_FIRMWARE_VERSION)
        self.api.entity("device_type").publish(self.device_type)
        self.api.entity("status").publish(True)
        self.api.entity("uptime").publish(0.0)

        if self.wifi_up:
            self.api.link_up = True
            self.status_led = "off" if self.api.client_count else "slow_blink"
            self.api.entity("wifi_signal").publish(self.wifi_rssi)
        else:
            self.api.link_up = False
            self.api.entity("wifi_signal").publish(UNAVAILABLE)

        if self._tick_handle is not None:
            self.clock.cancel(self._tick_handle)
        self._tick_handle = self.clock.every(
            self.tick_period, self._tick, name=f"tick:{self.name}"
        )
        self.on_boot()
        self.log_event("device.boot", device=self.name, boot_count=self.boot_count)

    def on_boot(self) -> None:
        """Subclass hook, called at the end of every boot."""

    def power_loss(self) -> None:
        """The supply went away.  Physics first, then the chip stops."""
        if not self.powered:
            return
        self.powered = False
        self.booted = False
        self.status_led = "unpowered"
        if self._tick_handle is not None:
            self.clock.cancel(self._tick_handle)
            self._tick_handle = None
        for wall in self.wall_switches.values():
            # An edge still inside its debounce window dies with the RAM it
            # lived in.  Without this, a switch flipped in the dark toggles the
            # relay milliseconds after the device reboots -- past the
            # ALWAYS_OFF policy that had just run, and logged as a legitimate
            # wall toggle.  Sub-40 ms interruptions are ordinary grid events.
            wall.reset()
        for channel in self.channels.values():
            channel.on_power_loss()
            channel.cancel_hold_timer()
            # No supply, no current, whatever the contact is doing.  The
            # contact position and the current flowing through it are different
            # facts: a latching contact survives the cut and re-energises its
            # load at boot, not here.
            self._drive_load(channel, False)
        # Every entity becomes unknown.  A dead device reports nothing, and the
        # hub must not carry stale values forward as if they were fresh.
        for entity in self.api.entities.values():
            entity.state = UNAVAILABLE
        self.api.link_up = False
        self.api.drop_all("power loss")
        self.on_power_loss()
        self.log_event("device.power_loss", device=self.name)

    def on_power_loss(self) -> None:
        """Subclass hook."""

    def power_restore(self) -> None:
        if self.powered:
            return
        self.powered = True
        self.boot()

    def reboot(self, *, reason: str = "requested") -> None:
        """Warm restart -- the chip resets while the supply stays up.

        Contrast with :meth:`power_loss`, where the rail itself goes away.  Here
        the supply never drops, but the relays are not untouched either: a
        software reset returns the driver pads to their reset default, so a coil
        relay releases for the duration of reset and init and then follows
        ``restore_mode``.  A latching contact genuinely does not move.
        """
        if not self.powered:
            # A dead chip cannot be restarted.  Without this guard the hub's
            # restart button resurrects an unpowered device, which then reports
            # itself connected and drives loads that have no supply.
            return
        self.log_event("device.reboot", device=self.name, reason=reason)
        self.api.drop_all("reboot")
        self.booted = False
        self.boot()

    def factory_reset(self) -> None:
        """Five-second BOOT-button hold.  Wipes credentials, opens the AP.

        ESPHome's factory reset erases preferences *and restarts the node*, and
        the restart is the part that matters here: without it every
        ``ALWAYS_OFF`` channel keeps conducting.  A node that has just lost its
        credentials is in AP fallback and unreachable by the hub, so leaving a
        geyser energised would leave the wall switch as the only way to stop it.
        """
        self.factory_reset_count += 1
        for channel in self.channels.values():
            channel.remembered_state = False
            channel.hold_until = None
        self.wifi_up = False
        self.ap_fallback_active = True
        self.api.link_up = False
        self.api.drop_all("factory reset")
        self.log_event("device.factory_reset", device=self.name)
        self.reboot(reason="factory_reset")

    # ------------------------------------------------------------------- wifi

    def wifi_down(self, reason: str = "ap lost") -> None:
        """Lose the radio while the chip keeps running.

        Everything local must carry on.  This is the failure mode that decides
        whether a customer can still turn on a light during an ISP outage.
        """
        if not self.wifi_up:
            return
        self.wifi_up = False
        self.api.link_up = False
        self.api.drop_all(reason)
        self.status_led = "slow_blink"
        if self.booted:
            self.api.entity("wifi_signal").publish(UNAVAILABLE)
        self.log_event("device.wifi_down", device=self.name, reason=reason)

    def wifi_restore(self, *, rssi: Optional[float] = None) -> None:
        if self.wifi_up:
            return
        self.wifi_up = True
        self.ap_fallback_active = False
        if rssi is not None:
            self.wifi_rssi = rssi
        self.api.link_up = True
        if self.booted:
            self.status_led = "off" if self.api.client_count else "slow_blink"
            self.api.entity("wifi_signal").publish(self.wifi_rssi)
        self.log_event("device.wifi_up", device=self.name)

    # ------------------------------------------------------------------ ticks

    def _tick(self) -> None:
        if not self.powered or not self.booted:
            return
        dt = self.tick_period
        self.api.entity("uptime").publish(
            round((self.clock.now - self.boot_time).total_seconds(), 0)
        )
        if self.api.client_count:
            self._clientless_for = 0.0
            self.status_led = "off" if self.wifi_up else "slow_blink"
        else:
            self._clientless_for += dt
            self.status_led = "slow_blink"
            if 0 < self.api_reboot_timeout <= self._clientless_for:
                self._clientless_for = 0.0
                self.log_event("device.api_reboot_timeout", device=self.name)
                self.reboot(reason="api_reboot_timeout")
                return
        self.on_tick(dt)

    def on_tick(self, dt: float) -> None:
        """Subclass hook: integrate sensors and publish readings."""

    # --------------------------------------------------------------- plumbing

    def _drive_load(self, channel: RelayChannel, on: bool) -> None:
        """Tell the world model that current is (or is not) flowing."""
        if channel.load and self.world is not None:
            setter = getattr(self.world, "set_load", None)
            if setter is not None:
                setter(channel.load, on)

    def log_event(self, kind: str, **fields: Any) -> None:
        logger = getattr(self.world, "log_event", None)
        if logger is not None:
            logger(kind, device=self.name, **{k: v for k, v in fields.items() if k != "device"})

    # ------------------------------------------------------------- introspect

    def entity_manifest(self) -> List[Dict[str, Any]]:
        return self.api.entity_manifest()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<{type(self).__name__} {self.name} powered={self.powered} wifi={self.wifi_up}>"


def _switch_command(channel: RelayChannel) -> Callable[[Dict[str, Any]], None]:
    def handler(command: Dict[str, Any]) -> None:
        if "state" in command:
            channel.set(bool(command["state"]), source="api")
        elif command.get("toggle"):
            channel.toggle(source="api")
    return handler


def _icon_for(kind: LoadKind) -> Optional[str]:
    return {
        LoadKind.LIGHT: "mdi:lightbulb",
        LoadKind.FAN: "mdi:fan",
        LoadKind.SOCKET: "mdi:power-socket",
        LoadKind.GEYSER: "mdi:water-boiler",
        LoadKind.PUMP: "mdi:water-pump",
        LoadKind.AC: "mdi:air-conditioner",
        LoadKind.BARRIER: "mdi:boom-gate",
        LoadKind.POOJA_LAMP: "mdi:candle",
    }.get(kind)


def _fake_mac(name: str) -> str:
    import hashlib

    digest = hashlib.sha1(name.encode()).digest()[:6]
    return ":".join(f"{b:02X}" for b in digest)
