"""Tests for :class:`~sim.devices.gate_node.VirtualGateNode`.

Three properties, in descending order of how much damage getting them wrong
would do.

*The node does not authorise anybody.*  Most of the file is about the barrier,
but this is the assertion that matters most, because a whitelist on the node is
the kind of shortcut that gets added later "just as a fallback for when the hub
is down" -- and then a revoked fob keeps working at a gate nobody has looked at
in a year.  ``test_gate_node_does_not_authorise_tags`` asserts the *absence* of
behaviour, which is unusual and is the point.

*The photocell reflex is local and immediate.*  A boom barrier is the only load
in this product that can put a steel arm through a windscreen.  The abort is
asserted with no time advanced between the beam breaking and the reversal.

*Travel takes the time it takes.*  A barrier is mid-travel for six seconds out
of every cycle, and every interesting failure lives inside those six seconds.
Modelling the arm as an instant state change would delete all of them.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional

import pytest

from sim.clock import DEFAULT_START, IST, VirtualClock
from sim.devices.base import (
    LoadKind,
    RelayChannel,
    RelayKind,
    RestoreMode,
    UnsafeChannelConfig,
)
from sim.devices.gate_node import (
    BARRIER_PULSE_S,
    PHOTOCELL_CLEAR_S,
    BarrierState,
    VirtualGateNode,
)
from sim.esphome_api import UNAVAILABLE, esphome_object_id
from sim.world import World

#: The entity set Phase 2 diffs against compiled ESPHome firmware.  A rename
#: here is a rename in firmware, so it is written out rather than derived.
FROZEN_GATE_ENTITIES = {
    "barrier_open",
    "barrier_close",
    "loop_detector",
    "photocell",
    "last_tag",
    "barrier_state",
    "tag_reads_today",
}

#: Everything ``firmware/packages/base.yaml`` gives every node.
BASE_ENTITIES = {
    "veyviz_version",
    "device_type",
    "uptime",
    "wifi_signal",
    "status",
    "restart",
    "factory_reset",
}


def build_world(start: Optional[datetime] = None, **overrides: Any) -> World:
    merged: Dict[str, Any] = {"tick": 1.0}
    merged.update(overrides)
    clock = VirtualClock(start=start or DEFAULT_START, max_step=1.0)
    world = World.from_house("society_gate", clock, overrides=merged)
    world.start()
    return world


def build_node(
    world: World, name: str = "gate1", config: Optional[Dict[str, Any]] = None
) -> VirtualGateNode:
    node = VirtualGateNode(name, world, config=config or world.config["devices"][name])
    world.register_device(node)
    return node


def state(node: VirtualGateNode, object_id: str) -> Any:
    return node.api.entity(object_id).state


def open_fully(world: World, node: VirtualGateNode) -> None:
    node.api.send_command("barrier_open", state=True)
    world.clock.advance(node.travel_s + 1.0)
    assert state(node, "barrier_state") == BarrierState.OPEN.value


# ===========================================================================
# The entity set
# ===========================================================================


def test_entity_set_is_the_frozen_one() -> None:
    """Exactly the contract's entities, and no directly commandable motor.

    The hub commands a direction and the controller decides how long to
    energise the motor for.  An entity wired straight to the contactor would let
    the hub hold the motor on past the limit switch and stall it against the
    stop.
    """
    world = build_world()
    node = build_node(world)

    object_ids = {e["object_id"] for e in node.entity_manifest()}
    assert object_ids == FROZEN_GATE_ENTITIES | BASE_ENTITIES
    assert "barrier_motor" not in object_ids
    assert node.device_type == "gate"
    assert node.api.services == ["present_tag"]


def test_entity_names_derive_back_to_the_frozen_object_ids() -> None:
    """ESPHome sanitises the object_id out of the name; the two must agree."""
    world = build_world()
    node = build_node(world)

    for descriptor in node.entity_manifest():
        assert esphome_object_id(descriptor["name"]) == descriptor["object_id"]


def test_barrier_motor_is_fail_open_by_construction() -> None:
    """A latching contactor on a barrier is refused at construction time.

    A bistable contactor holds its position with no coil current, so an arm
    caught mid-travel by a power cut would resume its stroke unattended when the
    supply returned -- into whatever had driven under it in the meantime.
    """
    world = build_world()
    node = build_node(world)

    motor = node.channels["barrier_motor"]
    assert motor.relay_kind is RelayKind.NON_LATCHING
    assert motor.restore_mode is RestoreMode.ALWAYS_OFF
    assert motor.load == "barrier"

    with pytest.raises(UnsafeChannelConfig, match="barrier"):
        RelayChannel(
            index=1,
            object_id="barrier_motor",
            name="Barrier Motor",
            load="barrier",
            load_kind=LoadKind.BARRIER,
            relay_kind=RelayKind.LATCHING,
        )


# ===========================================================================
# Travel
# ===========================================================================


def test_barrier_travel_takes_configured_time() -> None:
    """The arm is in motion for exactly ``travel_s``, and visibly so.

    Asserted from both sides -- still ``opening`` just before the limit switch,
    ``open`` just after -- because a barrier that arrived early would pass a
    one-sided test while deleting every mid-travel failure mode the photocell
    reflex exists for.  The second half runs the same barrier at a different
    configured time so the number is genuinely read from the config rather than
    hard-coded to six.
    """
    world = build_world()
    node = build_node(world)
    assert node.travel_s == 6.0
    assert state(node, "barrier_state") == BarrierState.CLOSED.value

    node.api.send_command("barrier_open", state=True)
    world.clock.advance(node.travel_s - 0.1)

    assert state(node, "barrier_state") == BarrierState.OPENING.value
    # The contact has long since released: barrier_open is a 500 ms momentary
    # into the site controller's OPEN terminal, exactly as a wall button is, and
    # the arm keeps travelling after it opens. What the arm is doing is
    # barrier_state. A hub reading barrier_open to mean "still opening" would be
    # reading the button, not the gate.
    assert state(node, "barrier_open") is False
    assert world.load("barrier").on is True
    assert 0.9 < node.position < 1.0

    world.clock.advance(0.2)

    assert state(node, "barrier_state") == BarrierState.OPEN.value
    assert node.position == pytest.approx(1.0)
    # The motor stops itself at the limit switch and releases the command
    # contact; nothing external had to tell it to.
    assert world.load("barrier").on is False
    assert state(node, "barrier_open") is False

    slow = build_node(
        world, "gate_slow", config={"room": "gate", "travel_s": 15.0}
    )
    slow.api.send_command("barrier_open", state=True)
    world.clock.advance(6.5)
    assert state(slow, "barrier_state") == BarrierState.OPENING.value
    world.clock.advance(9.0)
    assert state(slow, "barrier_state") == BarrierState.OPEN.value


def test_closing_takes_the_same_time_and_ends_closed() -> None:
    """Down is the same stroke as up, and it finishes at the closed limit."""
    world = build_world()
    node = build_node(world)
    open_fully(world, node)

    node.api.send_command("barrier_close", state=True)
    world.clock.advance(node.travel_s - 0.1)
    assert state(node, "barrier_state") == BarrierState.CLOSING.value

    world.clock.advance(0.2)
    assert state(node, "barrier_state") == BarrierState.CLOSED.value
    assert node.position == pytest.approx(0.0)
    assert world.load("barrier").on is False


def test_power_cut_mid_travel_leaves_the_position_unknown() -> None:
    """Neither limit switch made and no motor running: the node says nothing.

    Guessing ``closed`` would tell the hub the gateway is secure while there is
    a gap under the arm; guessing ``open`` would tell it the gateway is clear
    while the arm is across it.  Both are worse than ``UNAVAILABLE``, and the
    arm really is where the cut left it -- that part is mechanical.
    """
    world = build_world()
    node = build_node(world)
    node.api.send_command("barrier_open", state=True)
    world.clock.advance(3.0)
    assert state(node, "barrier_state") == BarrierState.OPENING.value

    node.power_loss()
    world.clock.advance(60.0)
    assert world.load("barrier").on is False

    node.power_restore()
    world.clock.advance(5.0)

    # The word "unknown", not an unavailable state: an ESPHome TextSensor has
    # no missing-state path -- text_sensor.h offers publish_state(std::string)
    # and nothing else -- so a template text sensor has to spell out that it does
    # not know. Any hub rule reading this entity matches the string.
    assert state(node, "barrier_state") == BarrierState.UNKNOWN.value
    assert node.position == pytest.approx(0.5, abs=0.05)
    # It did not quietly finish its stroke while the supply was away.
    assert world.load("barrier").on is False

    # And it can still be driven from where it stopped -- the remaining travel
    # is what is left, not another full stroke.
    node.api.send_command("barrier_open", state=True)
    world.clock.advance(node.travel_s * 0.5 + 0.2)
    assert state(node, "barrier_state") == BarrierState.OPEN.value


# ===========================================================================
# The photocell -- the one reflex that lives on the chip
# ===========================================================================


def test_photocell_block_reopens_barrier() -> None:
    """A beam broken while closing stops the arm and sends it back up.

    Asserted with no time advanced between the beam breaking and the reversal:
    every millisecond of delay is travel the arm makes towards whatever broke
    the beam, so the reflex must not wait for a tick, a debounce or the hub.
    """
    world = build_world()
    node = build_node(world)
    open_fully(world, node)

    node.api.send_command("barrier_close", state=True)
    world.clock.advance(2.0)
    assert state(node, "barrier_state") == BarrierState.CLOSING.value
    caught_at = node.position
    assert 0.0 < caught_at < 1.0

    node.set_photocell(True)

    assert len(world.events_of("gate.photocell_abort")) == 1
    assert state(node, "barrier_state") == BarrierState.OPENING.value
    assert state(node, "barrier_close") is False
    assert state(node, "barrier_open") is True
    assert node.position == pytest.approx(caught_at, abs=1e-6)

    world.clock.advance(node.travel_s + 1.0)

    assert state(node, "barrier_state") == BarrierState.OPEN.value
    assert node.position == pytest.approx(1.0)
    assert world.load("barrier").on is False
    # It never reached the closed limit, which is the whole point.
    assert not [
        event
        for event in world.events_of("gate.arrived")
        if event.fields.get("state") == BarrierState.CLOSED.value
    ]


def test_photocell_blocks_when_a_body_stands_in_the_gateway() -> None:
    """The beam is broken by a person, not only by a scenario poking an entity.

    Wiring the photocell to the world's occupancy is what turns "the safety
    input works" into "the arm stops for someone standing under it".  The guard
    walks out of the cabin into the gateway while the arm is coming down.
    """
    world = build_world()
    node = build_node(world)
    open_fully(world, node)
    node.api.send_command("barrier_close", state=True)
    world.clock.advance(1.0)
    assert state(node, "barrier_state") == BarrierState.CLOSING.value
    assert state(node, "photocell") is False

    world.person("guard").move_to("gate", at=world.clock.now)
    world.clock.advance(node.tick_period)

    assert state(node, "photocell") is True
    assert state(node, "barrier_state") == BarrierState.OPENING.value
    assert len(world.events_of("gate.photocell_abort")) == 1


def test_close_command_is_accepted_but_refused_while_the_beam_is_broken() -> None:
    """The command lands; the motion does not.

    Same discipline as the pump interlocks: refusing the command outright would
    make the refusal indistinguishable from a dropped connection, so
    ``barrier_close`` is taken and the beam refuses the stroke instead.
    """
    world = build_world()
    node = build_node(world)
    open_fully(world, node)
    node.set_photocell(True)

    node.api.send_command("barrier_close", state=True)

    assert len(world.events_of("gate.close_commanded")) == 1
    assert len(world.events_of("gate.photocell_abort")) == 1
    assert state(node, "barrier_state") == BarrierState.OPEN.value
    assert world.load("barrier").on is False

    node.set_photocell(False)

    # Commanded in the same instant the beam cleared, the barrier still refuses:
    # the firmware's `delayed_off: 300ms` means a clear has to hold before it is
    # believed, so a flickering beam cannot hand the arm a momentary all-clear.
    node.api.send_command("barrier_close", state=True)
    assert len(world.events_of("gate.photocell_abort")) == 2
    assert state(node, "barrier_state") != BarrierState.CLOSING.value

    world.clock.advance(PHOTOCELL_CLEAR_S + 0.1)
    assert state(node, "photocell") is False

    node.api.send_command("barrier_close", state=True)
    world.clock.advance(node.travel_s + 1.0)

    assert state(node, "barrier_state") == BarrierState.CLOSED.value


# ===========================================================================
# The reader that decides nothing
# ===========================================================================


def test_barrier_contacts_are_momentary() -> None:
    """``barrier_open`` and ``barrier_close`` are the relays, not the arm.

    They close for ``BARRIER_PULSE_S`` and release, because that is what a dry
    contact into a barrier controller's OPEN/CLOSE terminal does -- the
    controller expects a momentary and owns the stroke from there. Holding the
    contact for the whole travel would be a different electrical instruction,
    and it would also give the hub a second, worse ``barrier_state`` to read.
    """
    world = build_world()
    node = build_node(world)

    node.api.send_command("barrier_open", state=True)
    assert state(node, "barrier_open") is True

    world.clock.advance(BARRIER_PULSE_S + 0.05)
    assert state(node, "barrier_open") is False
    # ...and the arm is still on its way up, which is the whole distinction.
    assert state(node, "barrier_state") == BarrierState.OPENING.value
    assert world.load("barrier").on is True


def test_gate_node_does_not_authorise_tags() -> None:
    """Presenting a tag publishes a UID.  It does not open anything.

    This asserts an absence, which is deliberate.  A whitelist on the node is
    the shortcut that gets added later as "a fallback for when the hub is down",
    and from that day on a revoked fob keeps working at a gate nobody has looked
    at in a year.  The barrier stays shut here no matter how many times, or how
    convincingly, a tag is presented.
    """
    world = build_world()
    node = build_node(world)
    assert state(node, "barrier_state") == BarrierState.CLOSED.value

    node.api.execute_service("present_tag", uid="04A2B3C4")

    assert state(node, "last_tag") == "04A2B3C4"
    assert state(node, "tag_reads_today") == 1.0
    assert len(world.events_of("gate.tag_read")) == 1

    # Nothing moved, nothing was commanded, no contactor changed state.
    assert state(node, "barrier_state") == BarrierState.CLOSED.value
    assert state(node, "barrier_open") is False
    assert world.load("barrier").on is False
    assert world.events_of("gate.open_commanded") == []
    assert world.events_of("relay.changed") == []

    world.clock.advance(120.0)
    for uid in ("04A2B3C4", "RESIDENT-1", "00000000"):
        node.api.execute_service("present_tag", uid=uid)
    world.clock.advance(120.0)

    assert state(node, "tag_reads_today") == 4.0
    assert state(node, "last_tag") == "00000000"
    assert state(node, "barrier_state") == BarrierState.CLOSED.value
    assert world.load("barrier").on is False

    # There is nowhere on this object for a list of permitted UIDs to live.
    names = " ".join(dir(node)).lower()
    for forbidden in ("whitelist", "allowlist", "authoris", "authoriz", "permitted"):
        assert forbidden not in names


def test_tag_uid_is_published_verbatim() -> None:
    """Case and separators are preserved: the hub compares what was read.

    A node that normalised the UID would make the hub's whitelist agree with the
    reader only by coincidence, and the coincidence would hold right up until
    somebody added a fob whose UID differed only in the part being normalised
    away.
    """
    world = build_world()
    node = build_node(world)

    node.api.execute_service("present_tag", uid="04:a2:B3:c4")

    assert state(node, "last_tag") == "04:a2:B3:c4"
    assert world.events_of("gate.tag_read")[-1].fields["uid"] == "04:a2:B3:c4"


def test_last_tag_is_not_republished_after_a_reset() -> None:
    """A UID lives in RAM and dies with it.

    Republishing at boot would hand the hub a credential that looks freshly
    read but was presented before the power cut -- which, at a gate, is exactly
    the confusion worth avoiding.
    """
    world = build_world()
    node = build_node(world)
    node.api.execute_service("present_tag", uid="04A2B3C4")
    assert state(node, "last_tag") == "04A2B3C4"

    node.reboot()
    world.clock.advance(5.0)

    assert state(node, "last_tag") is UNAVAILABLE


def test_tag_counter_resets_at_local_midnight() -> None:
    """"Today" means today in Asia/Kolkata, which is the clock's own zone."""
    world = build_world(start=datetime(2025, 6, 1, 23, 59, 30, tzinfo=IST))
    node = build_node(world)
    node.api.execute_service("present_tag", uid="04A2B3C4")
    assert state(node, "tag_reads_today") == 1.0

    world.clock.advance(60.0)  # over midnight

    assert world.clock.now.date().isoformat() == "2025-06-02"
    assert state(node, "tag_reads_today") == 0.0
    assert len(world.events_of("gate.tag_day_rolled")) == 1


# ===========================================================================
# The loop detector
# ===========================================================================


def test_loop_detector_is_published_raw_and_drives_nothing() -> None:
    """A vehicle over the loop is a fact, not an instruction.

    Auto-opening on the loop is a policy -- it is right at an exit and
    catastrophic at an entrance -- so it belongs in the hub with the rest of
    them.
    """
    world = build_world()
    node = build_node(world)
    assert state(node, "loop_detector") is False

    node.set_loop(True)
    world.clock.advance(30.0)

    assert state(node, "loop_detector") is True
    assert state(node, "barrier_state") == BarrierState.CLOSED.value
    assert world.load("barrier").on is False

    node.set_loop(False)
    world.clock.advance(node.tick_period)
    assert state(node, "loop_detector") is False


def test_node_keeps_the_safety_reflex_with_no_hub_connected() -> None:
    """No API client, no difference.  The reflex is on the chip."""
    world = build_world()
    node = build_node(world)
    open_fully(world, node)
    node.close_barrier()
    world.clock.advance(2.0)

    node.set_photocell(True)

    assert node.api.client_count == 0
    assert state(node, "barrier_state") == BarrierState.OPENING.value
