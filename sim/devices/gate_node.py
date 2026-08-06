"""The society gate node -- ``device_type = "gate"``.

One ESP32-C3 in the gate controller cabinet: two contactor outputs into the
boom barrier's OPEN and CLOSE inputs, an inductive loop buried in the road, a
safety photocell across the gateway, and an RFID reader on a post.

**This node does not decide who gets in.**  It reads a tag and publishes the
UID.  There is no whitelist here, no cached list of residents, no "allow if the
hub is unreachable" fallback -- and the absence is the design, not an omission.
An access decision taken on the node is an access decision that cannot be
revoked: the day a resident moves out, or a fob is cloned, the correction has to
reach every gate, and a node that can decide on its own is a node that keeps
granting access while it is offline.  The whitelist lives in the hub, in Phase
3, where revoking a UID is one edit.  What the gate loses by this is real and
accepted: with the hub down, nobody gets in on a tag and the guard opens the
barrier by hand, which is a failure everyone can see rather than one nobody can.

The one reflex that *is* on the chip is the photocell abort, and it is here for
the same reason the pump interlocks are on the utility node: a boom barrier is
the one load in this product that can put a steel arm through a windscreen or
across a child, and the refusal to do that must not depend on a network. A beam
broken while the barrier is coming down stops the motor and sends it back up,
immediately, whatever the hub believes.

Barrier travel is real time on the virtual clock, not an instant state change.
A barrier is mid-travel for six seconds out of every cycle, and every
interesting failure -- a reversal, a power cut with the arm at forty-five
degrees, a tag presented while the arm is still moving -- lives inside those six
seconds.
"""

from __future__ import annotations

from datetime import date
from enum import Enum
from typing import Any, Dict, Optional

from sim.clock import TimerHandle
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
    "VirtualGateNode",
    "BarrierState",
    "DEFAULT_TRAVEL_S",
    "BARRIER_PULSE_S",
    "PHOTOCELL_CLEAR_S",
    "LOOP_DEBOUNCE_S",
]

#: Seconds the arm takes to travel end to end.  Six is a typical 3 m boom.
DEFAULT_TRAVEL_S = 6.0

#: How long the dry contact into the barrier controller is held closed.  The
#: relay is a momentary, exactly as a wall button is: long enough for the
#: controller's own input debounce, short enough that a stuck action cannot look
#: like a held button.  ``barrier_open`` and ``barrier_close`` ARE those
#: contacts, so they are on for the pulse and off for the rest of the stroke --
#: what the arm is doing is ``barrier_state``, which is built from limits.
BARRIER_PULSE_S = 0.5

#: ``delayed_off: 300ms`` on the photocell, from the firmware.  Asymmetric on
#: purpose: blocked is published on the edge with no delay, because the arm is
#: moving, while clear has to hold for 300 ms before it is believed.  A
#: flickering beam must not hand the barrier a momentary all-clear to start
#: closing on.
PHOTOCELL_CLEAR_S = 0.3

#: ``delayed_on_off: 50ms`` on the loop detector.  A buried loop's output is a
#: relay contact and it bounces.
LOOP_DEBOUNCE_S = 0.05

#: Position tolerance at which a limit switch is considered made.  A real
#: barrier has a microswitch with a few degrees of travel behind it; this is the
#: simulated equivalent, and it exists so floating-point residue after a
#: reversal cannot leave the arm "almost closed" forever.
LIMIT_EPSILON = 1e-6


class BarrierState(str, Enum):
    """What the arm is doing, as the controller reports it."""

    CLOSED = "closed"
    OPENING = "opening"
    OPEN = "open"
    CLOSING = "closing"
    #: Neither limit made and nothing moving.  A literal string and not an
    #: unavailable state, because ESPHome's ``TextSensor`` has no missing-state
    #: path -- ``text_sensor.h`` exposes ``publish_state(std::string)`` and
    #: nothing else -- so a template text sensor cannot say "I do not know" the
    #: way a numeric sensor can.  The firmware publishes this word; a hub rule
    #: matching on it is matching on what the wire carries.
    UNKNOWN = "unknown"


class VirtualGateNode(VirtualDevice):
    """A boom barrier, its safety inputs and an RFID reader that decides nothing.

    Entities: ``barrier_open`` and ``barrier_close`` (switch); ``loop_detector``
    and ``photocell`` (binary_sensor); ``last_tag`` and ``barrier_state``
    (text_sensor); ``tag_reads_today`` (sensor).

    :meth:`present_tag` is registered as a service so a scenario has some way to
    put a fob against the reader, and it is a **test injection point rather than
    a modelled API surface**.  The firmware deliberately exposes no equivalent
    ``api: actions:`` entry: an action that accepted a UID would let anything
    which can reach the node forge a credential, which is the on-node-whitelist
    objection pointed the other way.  Services are not part of
    :meth:`entity_manifest`, so this costs the Phase 2 diff nothing.

    Config keys (from the house YAML ``devices:`` block):
        room: the gateway itself -- the space the arm sweeps through.  A body
            standing in it breaks the photocell, which is what makes the safety
            reflex testable against the world rather than only against a
            scenario poking the entity.
        load: name of the world load the barrier motor is.
        travel_s: end-to-end travel time; defaults to six seconds.
        start_open: whether the arm is already up when the run begins.
        tick_period: sampling period; defaults to the world's physics tick.
    """

    device_type = "gate"

    #: All set in :meth:`build_entities`, which runs before the first boot.
    room_name: Optional[str]
    load_name: Optional[str]
    travel_s: float

    # -------------------------------------------------------------- entity set

    def build_entities(self) -> None:
        self._read_config()

        self.open_entity = self._switch("barrier_open", "Barrier Open", "mdi:boom-gate-up")
        self.open_entity.command_handler = self._open_command
        self.close_entity = self._switch(
            "barrier_close", "Barrier Close", "mdi:boom-gate-down"
        )
        self.close_entity.command_handler = self._close_command

        self.loop_entity = self._binary("loop_detector", "Loop Detector", "occupancy")
        # ``safety`` is the device class for a beam whose *asserted* state means
        # "something is in the way", which is how this one is wired: the
        # photocell's normally-closed contact opens when the beam breaks, so a
        # cut cable presents as an obstruction rather than as a clear gateway.
        self.photocell_entity = self._binary("photocell", "Photocell", "safety")

        self.last_tag_entity = add_text_sensor(
            self.api, "last_tag", "Last Tag", icon="mdi:nfc-variant"
        )
        self.barrier_state_entity = add_text_sensor(
            self.api, "barrier_state", "Barrier State", icon="mdi:boom-gate"
        )
        self.tag_reads_entity = add_sensor(
            self.api,
            "tag_reads_today",
            "Tag Reads Today",
            # Resets to zero at local midnight, which is exactly what
            # ``total_increasing`` describes.
            state_class="total_increasing",
            accuracy_decimals=0,
            icon="mdi:counter",
        )

        self.api.register_service("present_tag", self.present_tag)

        self._build_motor()

        #: 0.0 fully closed, 1.0 fully open.  A boom arm is a mechanical thing:
        #: this survives a power cut because the arm does.
        self._position = 1.0 if bool(self.config.get("start_open", False)) else 0.0
        #: +1 opening, -1 closing, 0 stationary.
        self._direction = 0
        self._travel_from = self._position
        self._travel_started_s = 0.0
        self._travel_handle: Optional[TimerHandle] = None

        #: Raw loop input, and the debounced value the entity carries.
        self._loop_occupied = False
        self._loop_state = False
        self._loop_handle: Optional[TimerHandle] = None
        #: ``None`` means "read the gateway"; a bool pins the beam for a
        #: scenario that has no body to put in the way.
        self._photocell_forced: Optional[bool] = None
        #: The beam after ``delayed_off: 300ms``.  This is what the interlock
        #: reads, because it is what the firmware's interlock reads.
        self._photocell_state = False
        self._photocell_handle: Optional[TimerHandle] = None
        #: Timers releasing the two dry contacts at the end of their pulse.
        self._pulse_handles: Dict[str, TimerHandle] = {}
        self._tag_reads = 0
        self._tag_day: Optional[date] = None

        # Set before boot() registers the tick timer.
        self.tick_period = resolve_tick_period(self)

    def _read_config(self) -> None:
        room = self.config.get("room")
        self.room_name = None if room is None else str(room)
        if self.room_name is not None:
            # Resolved eagerly: a gate node mounted in a room that does not
            # exist is a config error, and finding it now beats finding it as a
            # photocell that never sees anything.
            self.world.room(self.room_name)

        load = self.config.get("load")
        self.load_name = None if load is None else str(load)
        if self.load_name is not None:
            self.world.load(self.load_name)

        self.travel_s = float(self.config.get("travel_s", DEFAULT_TRAVEL_S))
        if self.travel_s <= 0.0:
            raise ValueError(
                f"{self.name}: travel_s must be positive, got {self.travel_s}. "
                "A barrier that reaches the other end instantly has no travel "
                "for a photocell to interrupt, which is the one thing this node "
                "exists to get right."
            )

    def _build_motor(self) -> None:
        """Wire the barrier motor contactor.

        Built by hand rather than through
        :meth:`~sim.devices.base.VirtualDevice.add_channel` because that helper
        registers a switch entity per channel, and the motor must not have one.
        The hub commands a *direction* -- ``barrier_open`` or ``barrier_close``
        -- and the controller decides how long to energise the motor for.  An
        entity that energised the motor directly would let the hub hold it on
        past the limit switch and stall it against the stop.
        """
        self._motor = RelayChannel(
            index=1,
            object_id="barrier_motor",
            name="Barrier Motor",
            load=self.load_name,
            load_kind=LoadKind.BARRIER,
            # A barrier is in FAIL_OPEN_LOADS -- it is the one load here that
            # can crush a person -- so the contactor drops out with the supply
            # and comes back up open, with no override available.
            relay_kind=RelayKind.NON_LATCHING,
            restore_mode=RestoreMode.ALWAYS_OFF,
        )
        self._motor._device = self
        self.channels[self._motor.object_id] = self._motor

    def _switch(self, object_id: str, name: str, icon: str) -> Entity:
        # The controller releases these itself when the arm reaches its limit,
        # so their state is something it knows rather than assumes.
        return add_switch(self.api, object_id, name, icon=icon)

    def _binary(self, object_id: str, name: str, device_class: str) -> Entity:
        return add_binary_sensor(self.api, object_id, name, device_class)

    # ---------------------------------------------------------------- position

    @property
    def position(self) -> float:
        """Where the arm is right now, 0.0 closed to 1.0 open."""
        if self._direction == 0:
            return self._position
        elapsed = self.clock.monotonic() - self._travel_started_s
        moved = self._direction * elapsed / self.travel_s
        return _clamp(self._travel_from + moved, 0.0, 1.0)

    @property
    def barrier_state(self) -> str:
        """The controller's view of the arm.

        Mid-travel with the motor stopped -- a power cut caught the arm at
        forty-five degrees -- neither limit switch is made and the controller
        genuinely does not know which end it is nearer.  Guessing "closed"
        there would tell the hub the gateway is secure when there is a gap under
        the arm; guessing "open" would tell it the gateway is clear when the arm
        is across it.  Both are worse than admitting it.

        It admits it with the word ``"unknown"`` rather than with an unavailable
        state, and that is forced by the hardware: an ESPHome ``TextSensor`` can
        only ``publish_state(std::string)``.  There is no missing-state path on
        a template text sensor, so "I do not know" has to be spelled out.  A hub
        rule reading this entity must match the string.
        """
        if self._direction > 0:
            return BarrierState.OPENING.value
        if self._direction < 0:
            return BarrierState.CLOSING.value
        if self._position >= 1.0 - LIMIT_EPSILON:
            return BarrierState.OPEN.value
        if self._position <= LIMIT_EPSILON:
            return BarrierState.CLOSED.value
        return BarrierState.UNKNOWN.value

    # ------------------------------------------------------------------ inputs

    def set_loop(self, occupied: bool) -> None:
        """A vehicle is (or is not) over the inductive loop.

        Driven by a scenario rather than by the world model: the house has
        people in it, not cars, and inventing a vehicle model to move one
        rectangle over another would add physics nothing else reads.

        The published value lags by the firmware's ``delayed_on_off: 50ms``.
        A buried loop's output is a relay contact and it bounces; 50 ms is
        bounce, not policy.
        """
        self._loop_occupied = bool(occupied)
        self.log_event("gate.loop", occupied=self._loop_occupied)
        if not (self.powered and self.booted):
            return
        if self._loop_handle is not None:
            self.clock.cancel(self._loop_handle)
            self._loop_handle = None
        if self._loop_occupied == self._loop_state:
            return
        self._loop_handle = self.clock.after(
            LOOP_DEBOUNCE_S, self._settle_loop, name=f"gate-loop:{self.name}"
        )

    def _settle_loop(self) -> None:
        """The loop input has held its new value for the debounce window."""
        self._loop_handle = None
        if not (self.powered and self.booted):
            return
        self._loop_state = self._loop_occupied
        self.loop_entity.publish(self._loop_state)

    def set_photocell(self, blocked: Optional[bool]) -> None:
        """Force the safety beam, or hand it back to the gateway.

        Args:
            blocked: ``True`` beam interrupted, ``False`` beam clear, ``None``
                to stop forcing it and read the gateway again.
        """
        self._photocell_forced = None if blocked is None else bool(blocked)
        self._refresh_photocell()

    def photocell_blocked(self) -> bool:
        """Is anything standing in the beam, before the filter?

        A forced value wins; otherwise any body in the gateway breaks it.  That
        second path is what makes the safety reflex testable against the world
        rather than only against a scenario poking an entity: a person walks
        into the room the arm sweeps, and the arm must stop.
        """
        if self._photocell_forced is not None:
            return self._photocell_forced
        occupancy = getattr(self.world, "occupancy", None)
        if occupancy is None or self.room_name is None:
            return False
        return occupancy.bodies_in(self.room_name) > 0

    @property
    def photocell_state(self) -> bool:
        """The beam after ``delayed_off: 300ms`` -- what the interlock reads."""
        return self._photocell_state

    def _refresh_photocell(self) -> None:
        """Run the beam through its filter and the safety reflex against it.

        Asymmetric, and the asymmetry is the whole safety argument.  BLOCKED is
        published on the edge with nothing in the way of it, because the arm is
        moving and every millisecond is travel towards whatever broke the beam.
        CLEAR has to hold for 300 ms before it is believed, so a flickering beam
        -- rain on the lens, a vehicle's grille, a failing emitter -- cannot hand
        the barrier a momentary all-clear to start closing on.
        """
        if not self.powered or not self.booted:
            return
        raw = self.photocell_blocked()
        if raw:
            if self._photocell_handle is not None:
                self.clock.cancel(self._photocell_handle)
                self._photocell_handle = None
            if not self._photocell_state:
                self._photocell_state = True
                self.photocell_entity.publish(True)
            if self._direction < 0:
                self._abort_close()
            return
        if not self._photocell_state or self._photocell_handle is not None:
            return
        self._photocell_handle = self.clock.after(
            PHOTOCELL_CLEAR_S, self._settle_photocell, name=f"gate-beam:{self.name}"
        )

    def _settle_photocell(self) -> None:
        """The beam has been clear for the whole delayed_off window."""
        self._photocell_handle = None
        if not (self.powered and self.booted):
            return
        if self.photocell_blocked():
            return
        self._photocell_state = False
        self.photocell_entity.publish(False)

    # ---------------------------------------------------------------- commands

    def _open_command(self, command: Dict[str, Any]) -> None:
        if not self.powered or not self.booted:
            return
        if "state" in command and not bool(command["state"]):
            self.open_entity.publish(False)
            self._stop_motor()
            self._publish_state()
            return
        if "state" in command or command.get("toggle"):
            self.open_barrier(source="api")

    def _close_command(self, command: Dict[str, Any]) -> None:
        if not self.powered or not self.booted:
            return
        if "state" in command and not bool(command["state"]):
            self.close_entity.publish(False)
            self._stop_motor()
            self._publish_state()
            return
        if "state" in command or command.get("toggle"):
            self.close_barrier(source="api")

    def open_barrier(self, *, source: str = "local") -> None:
        """Send the arm up.  Always allowed -- up is the safe direction."""
        self._release_pulse("barrier_close")
        self.close_entity.publish(False)
        self._pulse("barrier_open")
        self.log_event("gate.open_commanded", source=source)
        self._start_travel(+1)

    def close_barrier(self, *, source: str = "local") -> None:
        """Send the arm down, unless the beam says something is underneath.

        The command is accepted either way -- ``barrier_close`` publishes
        ``True`` before the safety check runs -- because a hub that was told
        "refused" and a hub that was told nothing look identical from the far
        side of a dropped connection.  What the beam refuses is the *motion*,
        and the refusal is visible as ``barrier_state`` failing to become
        ``closing``.
        """
        self._release_pulse("barrier_open")
        self.open_entity.publish(False)
        self._pulse("barrier_close")
        self.log_event("gate.close_commanded", source=source)
        if self.photocell_state:
            self._abort_close()
            return
        self._start_travel(-1)

    def _pulse(self, object_id: str) -> None:
        """Close a dry contact for ``BARRIER_PULSE_S`` and then release it.

        The entity IS the relay, so it follows the relay: on for the pulse, off
        for the rest of the stroke.  Holding it true for the whole travel -- which
        an earlier version of this file did -- would describe a contact the
        barrier controller expects as a momentary being held closed for six
        seconds, and would leave the hub reading the contact when it meant to
        read the arm.  The arm is ``barrier_state``.
        """
        entity = self.api.entity(object_id)
        entity.publish(True)
        handle = self._pulse_handles.pop(object_id, None)
        if handle is not None:
            self.clock.cancel(handle)
        self._pulse_handles[object_id] = self.clock.after(
            BARRIER_PULSE_S,
            lambda: self._release_pulse(object_id),
            name=f"gate-pulse:{self.name}:{object_id}",
        )

    def _release_pulse(self, object_id: str) -> None:
        handle = self._pulse_handles.pop(object_id, None)
        if handle is not None:
            self.clock.cancel(handle)
        if self.powered and self.booted:
            self.api.entity(object_id).publish(False)

    # ------------------------------------------------------------------ travel

    def _start_travel(self, direction: int) -> None:
        """Energise the motor and time the remaining travel."""
        target = 1.0 if direction > 0 else 0.0
        here = self.position

        self._cancel_travel()
        self._position = here
        remaining = abs(target - here) * self.travel_s
        if remaining <= 0.0:
            # Already at that end.  The contactor never closes: energising a
            # motor that is already against its stop is how a barrier burns out
            # its capacitor.
            self._direction = 0
            self._finish_travel()
            return

        self._direction = direction
        self._travel_from = here
        self._travel_started_s = self.clock.monotonic()
        self._motor.set(True, source="gate")
        self._publish_state()
        self._travel_handle = self.clock.after(
            remaining, self._finish_travel, name=f"gate-travel:{self.name}"
        )

    def _finish_travel(self) -> None:
        """The limit switch made: stop the motor and report the end position."""
        self._travel_handle = None
        if self._direction > 0:
            self._position = 1.0
        elif self._direction < 0:
            self._position = 0.0
        self._direction = 0
        self._motor.set(False, source="gate")
        self._publish_state()
        self.log_event(
            "gate.arrived",
            state=self.barrier_state if isinstance(self.barrier_state, str) else "unknown",
        )

    def _abort_close(self) -> None:
        """Beam broken while coming down: stop, reverse, and say why.

        No delay, no debounce, no confirmation from anywhere.  Every millisecond
        between the beam breaking and the motor reversing is travel the arm
        makes towards whatever broke it.
        """
        self.log_event("gate.photocell_abort", position=round(self.position, 3))
        self._release_pulse("barrier_close")
        self.open_barrier(source="photocell")

    def _stop_motor(self) -> None:
        """Halt mid-travel, leaving the arm wherever it is."""
        if self._direction == 0:
            return
        self._position = self.position
        self._cancel_travel()
        self._direction = 0
        self._motor.set(False, source="gate")

    def _cancel_travel(self) -> None:
        if self._travel_handle is not None:
            self.clock.cancel(self._travel_handle)
            self._travel_handle = None

    # -------------------------------------------------------------------- RFID

    def present_tag(self, uid: str) -> None:
        """A fob was held against the reader.  Publish the UID; do nothing else.

        Not a typo and not an unfinished method: this node has no opinion about
        the UID.  It does not open the barrier, it does not compare the UID
        against anything, and it does not keep a list to compare against.  The
        hub reads ``last_tag``, decides, and commands ``barrier_open`` if it
        decides yes.

        Args:
            uid: the tag's UID, published verbatim.  Verbatim matters -- a node
                that normalised case or stripped separators would make the
                hub's whitelist agree with the reader only by coincidence.
        """
        if not self.powered or not self.booted:
            return
        self._roll_day()
        self._tag_reads += 1
        self.last_tag_entity.publish(str(uid))
        self.tag_reads_entity.publish(float(self._tag_reads))
        self.log_event("gate.tag_read", uid=str(uid))

    # ------------------------------------------------------------------- ticks

    def on_boot(self) -> None:
        """Come up with the motor off and the arm wherever it was left.

        The arm's position is mechanical and survives everything; the
        controller's memory of what it was doing does not.  A barrier caught
        mid-travel by a power cut therefore comes back with neither limit switch
        made, and :attr:`barrier_state` says so rather than picking an end.
        """
        self._cancel_travel()
        self._direction = 0
        for object_id in ("barrier_open", "barrier_close"):
            self._pulse_handles.pop(object_id, None)
        self.open_entity.publish(False)
        self.close_entity.publish(False)
        # RAM, and only RAM.  The state is cleared rather than published:
        # firmware never publishes last_tag at boot at all, so the entity simply
        # has no state and the API reports missing_state.  Republishing a UID
        # read before the reset would hand the hub a stale credential that looks
        # exactly like a fresh one, and publishing "unavailable" would be a
        # message the real node does not send.
        self.last_tag_entity.state = UNAVAILABLE
        self._tag_day = self.clock.now.date()
        self.tag_reads_entity.publish(float(self._tag_reads))
        self._loop_state = self._loop_occupied
        self.loop_entity.publish(self._loop_state)
        self._photocell_state = self.photocell_blocked()
        self.photocell_entity.publish(self._photocell_state)
        self._publish_state()

    def on_power_loss(self) -> None:
        """The supply went: the motor stops dead and the arm stays put."""
        self._position = self.position
        self._cancel_travel()
        self._direction = 0

    def on_tick(self, dt: float) -> None:
        self._roll_day()
        self._refresh_photocell()
        # Republished every tick, but Entity.publish is edge-triggered, so the
        # API sees a message only when the word changes -- which is the
        # firmware's behaviour, where publish_barrier_state runs on boot, on
        # each command, on each limit-switch transition and on the photocell
        # abort, and nowhere else.
        self._publish_state()

    def _publish_state(self) -> None:
        self.barrier_state_entity.publish(self.barrier_state)

    def _roll_day(self) -> None:
        today = self.clock.now.date()
        if self._tag_day is not None and today != self._tag_day:
            self.log_event(
                "gate.tag_day_rolled",
                day=self._tag_day.isoformat(),
                reads=self._tag_reads,
            )
            self._tag_reads = 0
            self.tag_reads_entity.publish(0.0)
        self._tag_day = today

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<VirtualGateNode {self.name} state={self.barrier_state!r} "
            f"position={self.position:.2f} tags_today={self._tag_reads}>"
        )
