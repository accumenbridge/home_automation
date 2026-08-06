"""Tests for :class:`~sim.devices.utility_node.VirtualUtilityNode`.

Two things are under test here and they pull in opposite directions.

The first is the pump interlocks, and the shape of every one of these tests is
the same: *command the pump, then prove the contactor disagreed with the
command*.  That disagreement is the entire observable.  A node that refused the
command instead would make the interlock unfalsifiable -- delete the interlock
and the test still passes, because nothing ever reached it -- so several tests
below assert on ``pump`` and ``pump_running`` in the same breath and would fail
if the two were ever collapsed into one value.

The second is the ultrasonic, where the rule is that a sensor outside its
domain says nothing.  The world is what makes that testable: when
``tank_distance`` goes ``UNAVAILABLE`` the tank still has water in it, and the
tests assert both halves so that "the sensor cannot see" is never confused with
"the tank is empty".
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional

import pytest

from sim.clock import DEFAULT_START, IST, VirtualClock
from sim.devices.base import RelayKind, RestoreMode
from sim.devices.utility_node import (
    JSN_SR04T_MAX_CM,
    JSN_SR04T_MIN_CM,
    PumpLockout,
    VirtualUtilityNode,
)
from sim.esphome_api import UNAVAILABLE, esphome_object_id
from sim.world import World

#: The entity set Phase 2 diffs against compiled ESPHome firmware.  A rename
#: here is a rename in firmware, so it is written out rather than derived.
FROZEN_UTILITY_ENTITIES = {
    "tank_distance",
    "tank_level",
    "pump",
    "pump_running",
    "tank_full",
    "tank_empty",
    "pump_runtime_today",
    "pump_lockout",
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
    world = World.from_house("default", clock, overrides=merged)
    world.start()
    return world


def build_node(
    world: World, name: str = "utility", config: Optional[Dict[str, Any]] = None
) -> VirtualUtilityNode:
    node = VirtualUtilityNode(
        name, world, config=config or world.config["devices"][name]
    )
    world.register_device(node)
    return node


def state(node: VirtualUtilityNode, object_id: str) -> Any:
    return node.api.entity(object_id).state


def command_pump(node: VirtualUtilityNode, on: bool) -> None:
    """Send a switch command the way the hub would, over the API."""
    node.api.send_command("pump", state=on)


# ===========================================================================
# The entity set
# ===========================================================================


def test_entity_set_is_the_frozen_one() -> None:
    """Exactly the contract's entities, and no commandable contactor.

    The pump contactor is driven by the interlocks, so it deliberately has no
    switch entity of its own: one would be a second way to energise the motor,
    and it would go round both interlocks on its way.
    """
    world = build_world()
    node = build_node(world)

    object_ids = {e["object_id"] for e in node.entity_manifest()}
    assert object_ids == FROZEN_UTILITY_ENTITIES | BASE_ENTITIES
    assert "pump_contactor" not in object_ids
    assert node.device_type == "utility"
    assert node.wall_switches == {}


def test_entity_names_derive_back_to_the_frozen_object_ids() -> None:
    """ESPHome sanitises the object_id out of the name; the two must agree."""
    world = build_world()
    node = build_node(world)

    for descriptor in node.entity_manifest():
        assert esphome_object_id(descriptor["name"]) == descriptor["object_id"]


def test_pump_contactor_is_fail_open_by_construction() -> None:
    """A pump on a latching relay would restart itself, dry, in an empty house."""
    world = build_world()
    node = build_node(world)

    contactor = node.channels["pump_contactor"]
    assert contactor.relay_kind is RelayKind.NON_LATCHING
    assert contactor.restore_mode is RestoreMode.ALWAYS_OFF
    assert contactor.load == "pump"


# ===========================================================================
# The interlocks -- command accepted, motion refused
# ===========================================================================


def test_pump_refuses_to_run_dry() -> None:
    """Sump goes dry under a running pump: the contactor opens within one tick.

    Running on air wrecks the mechanical seal in a couple of minutes and the
    winding shortly after, silently, with nothing on the customer's dashboard to
    show for it.  The hub is not consulted, because the hub might be the thing
    that started the pump and might be the thing that has crashed.
    """
    world = build_world()
    node = build_node(world)
    command_pump(node, True)
    world.clock.advance(5.0)

    assert node.pump_running is True
    assert world.load("pump").on is True
    assert world.tank.pump_running is True

    world.tank.set_source(False)
    world.clock.advance(node.tick_period)

    assert state(node, "pump_running") is False
    assert node.pump_running is False
    assert world.load("pump").on is False
    assert world.tank.pumping_dry is False

    # The command is still standing -- the node refused the motion, not the
    # instruction, and the two entities say so separately.
    assert state(node, "pump") is True
    assert state(node, "pump_lockout") == "dry_run"
    assert len(world.events_of("pump.dry_run_blocked")) == 1


def test_pump_command_is_accepted_then_blocked_by_interlock() -> None:
    """A command into a dry sump is taken, recorded, and then refused.

    This is the test the whole design of the pump entity pair exists to make
    possible.  ``pump`` reads ``on`` because that is what the hub asked for;
    ``pump_running`` reads ``off`` because that is what the contactor did.  If
    the switch had rejected the command outright the two would agree, the
    disagreement would be unobservable, and deleting the interlock would not
    break a single assertion.
    """
    world = build_world()
    node = build_node(world)
    world.tank.set_source(False)
    world.clock.advance(2.0)
    assert state(node, "pump_lockout") == "none"

    command_pump(node, True)

    # Asserted before any time passes: the refusal is immediate, not a timeout.
    assert state(node, "pump") is True
    assert node.pump_intent is True
    assert state(node, "pump_running") is False
    assert node.lockout is PumpLockout.DRY_RUN
    assert state(node, "pump_lockout") == "dry_run"
    assert len(world.events_of("pump.dry_run_blocked")) == 1

    world.clock.advance(60.0)

    assert state(node, "pump") is True
    assert state(node, "pump_running") is False
    # The motor never turned at all, so the world never accrued a dry second.
    assert world.tank.dry_runtime_s == 0.0
    assert world.tank.pump_runtime_s == 0.0
    # One blocked attempt, one event.  A lockout that re-logged every tick
    # would make ``count: 1`` in a scenario impossible to state.
    assert len(world.events_of("pump.dry_run_blocked")) == 1

    # The interlock is a condition, not a latch: refill the sump and the
    # standing command takes effect with nobody having to re-send it.
    world.tank.set_source(True)
    world.clock.advance(node.tick_period)

    assert state(node, "pump_running") is True
    assert state(node, "pump_lockout") == "none"
    assert world.load("pump").on is True


def test_pump_stops_before_overflow() -> None:
    """The tank fills to its full mark and the contactor opens there.

    Nothing in the physics would have stopped it: :class:`~sim.world.water.Tank`
    will happily accept water past its capacity and count the excess, precisely
    so that an overflow test cannot pass with the interlock deleted.
    """
    world = build_world(tank={"level_l": 950.0})
    node = build_node(world)
    command_pump(node, True)
    world.clock.advance(5.0)
    assert node.pump_running is True

    world.clock.advance(300.0)

    assert state(node, "pump_running") is False
    assert state(node, "pump") is True  # the command stands; the motion stopped
    assert state(node, "pump_lockout") == "overflow"
    assert node.lockout is PumpLockout.OVERFLOW
    assert len(world.events_of("pump.overflow_blocked")) == 1

    # Not one litre down the outside of the building, and the tank stopped at
    # its full mark rather than at its brim.
    assert world.tank.overflow_l == 0.0
    assert 98.0 <= world.tank.level_pct < 98.5
    assert state(node, "tank_full") is True


def test_overflow_interlock_needs_a_level_it_can_trust() -> None:
    """With the transducer silent the node refuses to invent an overflow.

    This is rule 3 applied to a decision rather than to a reading, and it is a
    deliberate choice worth pinning down.  The node has no idea how full the
    tank is; stopping the pump *would* be safe, but it would be safe by
    accident, on a number nobody measured.  What the node does instead is say
    so on the API -- ``tank_level`` goes ``UNAVAILABLE`` -- and leave the
    decision to the hub, which can see the whole house.  The dry-run interlock
    is unaffected: it reads a float switch, not the ultrasonic.
    """
    world = build_world()
    node = build_node(world)
    node.inject_sensor_fault("tank_distance", "disconnect")
    command_pump(node, True)
    world.clock.advance(10.0)

    assert state(node, "tank_level") is UNAVAILABLE
    assert node.level_pct is None
    assert state(node, "pump_lockout") == "none"
    assert node.pump_running is True

    # ...and the float switch still works, which is the point of it being a
    # separate sensor rather than a threshold on the same measurement.
    world.tank.set_source(False)
    world.clock.advance(node.tick_period)
    assert state(node, "pump_lockout") == "dry_run"
    assert state(node, "pump_running") is False


def test_pump_comes_up_off_after_a_power_cut() -> None:
    """A pump that resumed on its own is a pump nobody is standing next to."""
    world = build_world()
    node = build_node(world)
    command_pump(node, True)
    world.clock.advance(30.0)
    assert node.pump_running is True

    node.power_loss()

    assert world.load("pump").on is False
    assert state(node, "pump_running") is UNAVAILABLE

    node.power_restore()
    world.clock.advance(30.0)

    assert state(node, "pump") is False
    assert state(node, "pump_running") is False
    assert node.pump_intent is False
    assert world.load("pump").on is False


# ===========================================================================
# The ultrasonic
# ===========================================================================


def test_tank_level_unavailable_when_ultrasonic_out_of_range() -> None:
    """Beyond 400 cm the module reports a timeout, not a distance.

    Both halves are asserted together on purpose: the sensor says nothing while
    the tank plainly has water in it.  A node that published a level here would
    be reporting the JSN-SR04T's no-echo constant as a water level, and it would
    look entirely plausible doing it.
    """
    world = build_world(tank={"height_cm": 500.0, "sensor_offset_cm": 30.0})
    node = build_node(world)
    world.clock.advance(10.0)

    # 50 % of a 5 m tank: 280 cm of air, comfortably inside the band.
    assert state(node, "tank_distance") == pytest.approx(280.0)
    assert state(node, "tank_level") == pytest.approx(50.0)

    world.tank.set_level_pct(2.0)
    world.clock.advance(10.0)

    assert world.tank.distance_cm > JSN_SR04T_MAX_CM
    assert state(node, "tank_distance") is UNAVAILABLE
    assert state(node, "tank_level") is UNAVAILABLE
    assert node.distance_cm is None and node.level_pct is None
    # The thresholds go with the measurement they are thresholds on.  Holding
    # ``tank_empty`` at its last value would be a claim the node cannot support.
    assert state(node, "tank_full") is UNAVAILABLE
    assert state(node, "tank_empty") is UNAVAILABLE

    # ...and the tank is not empty.  It has twenty litres in it.
    assert world.tank.level_pct == pytest.approx(2.0)


def test_tank_distance_unavailable_inside_the_transducer_blind_zone() -> None:
    """Closer than 20 cm the transmit burst is still ringing down.

    The other end of the same rule, and the one an installer actually hits: a
    sensor mounted too low reads a beautifully stable number that is not a
    measurement of anything.
    """
    world = build_world(tank={"sensor_offset_cm": 10.0, "level_l": 1000.0})
    node = build_node(world)
    world.clock.advance(10.0)

    assert world.tank.distance_cm < JSN_SR04T_MIN_CM
    assert state(node, "tank_distance") is UNAVAILABLE
    assert state(node, "tank_level") is UNAVAILABLE
    assert world.tank.level_pct == pytest.approx(100.0)


def test_median_filter_rejects_single_spike() -> None:
    """One splash off the inlet pipe changes nothing that gets published.

    The second half of the test matters as much as the first: three spikes in a
    row *do* move the reading.  Without that, a filter that simply discarded
    injected samples would pass.
    """
    world = build_world()
    node = build_node(world)
    world.clock.advance(10.0)

    settled = state(node, "tank_distance")
    assert settled == pytest.approx(80.0)  # 50 % of a 1 m tank, 30 cm offset

    node.inject_echo_spike(25.0)
    world.clock.advance(node.tick_period)

    assert state(node, "tank_distance") == pytest.approx(settled)
    assert state(node, "tank_level") == pytest.approx(50.0)
    assert state(node, "tank_full") is False

    # Three of five samples is a majority, and a majority is what a median
    # filter is: sustained nonsense gets through, which is correct -- the filter
    # rejects transients, it is not a plausibility check.
    node.inject_echo_spike(25.0, count=3)
    world.clock.advance(node.tick_period * 3)

    assert state(node, "tank_distance") == pytest.approx(25.0)
    assert state(node, "tank_level") == pytest.approx(100.0)


def test_stuck_transducer_keeps_reporting_a_plausible_number() -> None:
    """A wedged UART is the nastiest fault: the reading stays perfectly sane.

    Pinned down here because it is the one fault the node cannot detect on its
    own -- a frozen distance is indistinguishable from a tank nobody is drawing
    from -- and Phase 3's staleness check is what will catch it.  What matters
    now is that the node reports what the module said rather than papering over
    it.
    """
    world = build_world()
    node = build_node(world)
    world.clock.advance(10.0)
    node.inject_sensor_fault("tank_distance", "stuck")

    world.tank.set_level_pct(90.0)
    world.clock.advance(30.0)

    assert world.tank.level_pct == pytest.approx(90.0)
    assert state(node, "tank_level") == pytest.approx(50.0)

    node.inject_sensor_fault("tank_distance", None)
    world.clock.advance(10.0)
    assert state(node, "tank_level") == pytest.approx(90.0)


def test_unknown_injected_sensor_is_a_scenario_error() -> None:
    """There is one transducer on this board; naming another is a typo."""
    world = build_world()
    node = build_node(world)

    with pytest.raises(KeyError, match="tank_distance"):
        node.inject_sensor_fault("tank_level", "stuck")
    with pytest.raises(ValueError, match="fault mode"):
        node.inject_sensor_fault("tank_distance", "wobbly")


# ===========================================================================
# Runtime accounting
# ===========================================================================


def test_pump_runtime_counts_contactor_seconds_not_commanded_ones() -> None:
    """Runtime is what the motor did, so a blocked command adds nothing."""
    world = build_world()
    node = build_node(world)
    world.tank.set_source(False)
    command_pump(node, True)
    world.clock.advance(120.0)

    assert state(node, "pump_runtime_today") == 0.0

    world.tank.set_source(True)
    world.clock.advance(60.0)

    assert node.pump_runtime_today_s == pytest.approx(60.0, abs=2.0)
    assert state(node, "pump_runtime_today") == pytest.approx(60.0, abs=2.0)


def test_pump_runtime_resets_at_local_midnight() -> None:
    """"Today" means today in Asia/Kolkata, which is the clock's own zone."""
    world = build_world(start=datetime(2025, 6, 1, 23, 59, 0, tzinfo=IST))
    node = build_node(world)
    command_pump(node, True)
    world.clock.advance(50.0)
    assert node.pump_runtime_today_s == pytest.approx(50.0, abs=2.0)

    world.clock.advance(20.0)  # over midnight

    assert world.clock.now.date().isoformat() == "2025-06-02"
    assert node.pump_runtime_today_s == pytest.approx(10.0, abs=2.0)
    assert len(world.events_of("pump.runtime_day_rolled")) == 1
    # ...and the pump is still running.  The counter rolled, not the contactor.
    assert node.pump_running is True


def test_node_keeps_its_interlocks_with_no_hub_connected() -> None:
    """No API client, no difference.  Nothing here depends on the hub."""
    world = build_world()
    node = build_node(world)
    command_pump(node, True)
    world.clock.advance(5.0)
    world.tank.set_source(False)
    world.clock.advance(node.tick_period)

    assert node.api.client_count == 0
    assert node.pump_running is False
    assert node.lockout is PumpLockout.DRY_RUN
