"""Tests for :class:`~sim.devices.switch_module.VirtualSwitchModule`.

Every test here is a failure mode a real house produces on its own: the hub
crashes, the router dies, KSEB drops the feed for two hours, somebody flicks a
switch three times in the dark.  The module is only worth shipping if the
answer to all of those is boring.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

from sim.clock import VirtualClock
from sim.devices.base import (
    HOLD_DURATION_S,
    LoadKind,
    RelayKind,
    RestoreMode,
    UnsafeChannelConfig,
)
from sim.devices.switch_module import VirtualSwitchModule
from sim.esphome_api import UNAVAILABLE, APIClient
from sim.world import World

#: A geyser hung off a switch module rather than the DB module.  Same relay
#: board, same rules: a 3 kW element gets a coil relay that opens when the
#: supply goes, and comes up off afterwards.
GEYSER_CONFIG: Dict[str, Any] = {
    "type": "switch4",
    "room": "bath1",
    "channels": [
        {
            "relay": 1,
            "load": "geyser",
            "load_kind": "geyser",
            "relay_kind": "non_latching",
            "restore_mode": "always_off",
            "wall_switch": True,
        }
    ],
}


def build_world(**overrides: Any) -> World:
    merged: Dict[str, Any] = {"tick": 1.0}
    merged.update(overrides)
    clock = VirtualClock(max_step=1.0)
    world = World.from_house("default", clock, overrides=merged)
    world.start()
    return world


def build_module(
    world: World, name: str = "sw_living", config: Optional[Dict[str, Any]] = None
) -> VirtualSwitchModule:
    module = VirtualSwitchModule(
        name, world, config=config or world.config["devices"][name]
    )
    world.register_device(module)
    return module


def state(module: VirtualSwitchModule, object_id: str) -> Any:
    return module.api.entity(object_id).state


# ===========================================================================
# The reflex
# ===========================================================================


def test_wall_switch_works_with_hub_dead() -> None:
    """Hub gone, radio gone, switch still switches.

    This is the promise the whole architecture is built to keep.  The reflex
    lives on the same chip as the relay, so there is no path by which a dead
    hub or a dead router can reach it.
    """
    world = build_world()
    module = build_module(world)

    client = APIClient(module.api, clock=world.clock)
    client.connect()
    assert client.connected
    assert world.load("light_living").on is False

    transitions: List[str] = []
    client.on_connection_change(lambda new: transitions.append(new.value))

    module.api.drop_all("hub process died")
    module.wifi_down("router unplugged")
    assert transitions == ["disconnected"]
    assert client.connected is False
    assert module.wifi_up is False
    # The hub's cached view is now honestly empty rather than confidently stale.
    assert client.state_of("relay1") is UNAVAILABLE

    module.wall(1).flip()
    world.clock.advance(1.0)

    assert module.channel("relay1").state is True
    assert state(module, "relay1") is True
    assert state(module, "wall1") is True
    assert world.load("light_living").on is True

    module.wall(1).flip()
    world.clock.advance(1.0)
    assert module.channel("relay1").state is False
    assert world.load("light_living").on is False

    changed = world.events_of("relay.changed")
    assert [e.fields["source"] for e in changed] == ["wall", "wall"]
    assert module.api.client_count == 0


def test_both_switch_edges_toggle() -> None:
    """Up and down both toggle -- the only sane rule once the app exists.

    The moment anyone uses the app, the switch's physical position stops
    matching the load, so "up means on" is already a lie.
    """
    world = build_world()
    module = build_module(world)

    module.wall(2).set_position(True)
    world.clock.advance(1.0)
    assert module.channel("relay2").state is True

    module.wall(2).set_position(False)
    world.clock.advance(1.0)
    assert module.channel("relay2").state is False


def test_triple_flip_raises_hold_and_auto_releases_after_two_hours() -> None:
    """Three flips inside three seconds means "leave this one alone"."""
    world = build_world()
    module = build_module(world)

    assert state(module, "hold1") is False
    for _ in range(3):
        module.wall(1).flip()
        world.clock.advance(0.3)

    assert state(module, "hold1") is True
    assert module.channel("relay1").held is True
    # Three toggles from off leaves the light on; the gesture does not fight
    # the reflex, it rides on top of it.
    assert module.channel("relay1").state is True
    assert len(world.events_of("hold.set")) == 1

    world.clock.advance(HOLD_DURATION_S - 60.0)
    assert state(module, "hold1") is True, "released early"

    world.clock.advance(120.0)
    assert state(module, "hold1") is False
    assert module.channel("relay1").held is False
    assert module.channel("relay1").hold_until is None
    assert len(world.events_of("hold.released")) == 1
    # Releasing the hold does not touch the load.  It was a note about intent,
    # not a command.
    assert world.load("light_living").on is True


def test_three_slow_flips_do_not_raise_a_hold() -> None:
    """Two lazy visits to the switch are not a gesture."""
    world = build_world()
    module = build_module(world)

    for _ in range(3):
        module.wall(1).flip()
        world.clock.advance(5.0)

    assert state(module, "hold1") is False
    assert world.events_of("hold.set") == []


def test_hold_survives_a_reboot_with_its_remaining_time() -> None:
    """A two-second blink must not discard the customer's "leave this alone"."""
    world = build_world()
    module = build_module(world)

    for _ in range(3):
        module.wall(1).flip()
        world.clock.advance(0.3)
    assert state(module, "hold1") is True

    world.clock.advance(3600.0)
    module.power_loss()
    world.clock.advance(2.0)
    module.power_restore()
    world.clock.advance(1.0)

    assert state(module, "hold1") is True
    world.clock.advance(HOLD_DURATION_S - 3600.0)
    assert state(module, "hold1") is False


# ===========================================================================
# Relays through a power cut
# ===========================================================================


def test_latching_relay_holds_light_through_power_cut() -> None:
    """A bistable contact does not move when the coil loses its supply.

    The customer's light was on before the cut and is on after it, with no
    firmware involved in holding it there -- which is exactly why the reported
    state at boot has to be *sensed* rather than assumed.
    """
    world = build_world()
    module = build_module(world)
    channel = module.channel("relay1")
    assert channel.relay_kind is RelayKind.LATCHING
    assert channel.restore_mode is RestoreMode.SENSE_ACTUAL

    module.api.send_command("relay1", state=True)
    assert world.load("light_living").on is True

    module.power_loss()
    # Contact held; current did not flow, because there was none to flow.
    assert channel.physical_state is True
    assert world.load("light_living").on is False
    assert state(module, "relay1") is UNAVAILABLE

    world.clock.advance(7200.0)
    module.power_restore()
    world.clock.advance(1.0)

    assert channel.physical_state is True
    assert state(module, "relay1") is True
    assert world.load("light_living").on is True


def test_relay_commands_are_ignored_while_the_node_is_unpowered() -> None:
    """A dead coil driver cannot move a contact, whatever the hub sends."""
    world = build_world()
    module = build_module(world)

    module.power_loss()
    module.api.send_command("relay1", state=True)

    assert module.channel("relay1").physical_state is False
    assert world.load("light_living").on is False


def test_a_switch_edge_in_the_dark_does_not_survive_the_reboot() -> None:
    """An edge inside its debounce window dies with the RAM it lived in.

    Otherwise a switch flipped during an outage toggles the relay milliseconds
    after the node reboots -- on the far side of the restore policy that had
    just run, and logged as a legitimate wall toggle.
    """
    world = build_world()
    module = build_module(world)
    assert module.channel("relay1").state is False

    module.power_loss()
    module.wall(1).flip()
    world.clock.advance(0.01)  # still inside the 40 ms debounce
    module.power_restore()
    world.clock.advance(5.0)

    assert module.channel("relay1").state is False
    assert world.load("light_living").on is False
    assert world.events_of("relay.changed") == []


# ===========================================================================
# Fail-open loads
# ===========================================================================


def test_geyser_never_self_starts_after_outage() -> None:
    """A 3 kW element left switched on must come back off, every time.

    The hazard is a dry element in an emptied tank in a house nobody is in.
    There is no configuration that permits otherwise, so this is a property of
    the channel rather than of the install.
    """
    world = build_world()
    module = build_module(world, "sw_bath", config=GEYSER_CONFIG)
    channel = module.channel("relay1")
    assert channel.load_kind is LoadKind.GEYSER
    assert channel.relay_kind is RelayKind.NON_LATCHING
    assert channel.restore_mode is RestoreMode.ALWAYS_OFF

    module.api.send_command("relay1", state=True)
    world.clock.advance(60.0)
    assert world.load("geyser").on is True
    assert world.load("geyser").power_w == pytest.approx(3000.0)

    before_outage = len(world.events)
    module.power_loss()
    assert channel.physical_state is False  # the coil dropped out, no code ran
    assert world.load("geyser").on is False

    world.clock.advance(7200.0)
    module.power_restore()
    world.clock.advance(60.0)

    assert channel.physical_state is False
    assert state(module, "relay1") is False
    assert world.load("geyser").on is False
    assert world.load("geyser").power_w == 0.0
    # Not one relay event turned it back on at any point after the cut.
    assert [
        event
        for event in world.events[before_outage:]
        if event.kind == "relay.changed" and event.fields["state"] == "on"
    ] == []


def test_a_geyser_on_a_latching_relay_is_refused_at_construction() -> None:
    """Wiring that could re-energise an element unattended is a build error."""
    world = build_world()
    config = {
        "type": "switch4",
        "room": "bath1",
        "channels": [
            {
                "relay": 1,
                "load": "geyser",
                "load_kind": "geyser",
                "relay_kind": "latching",
                "restore_mode": "sense_actual",
            }
        ],
    }
    with pytest.raises(UnsafeChannelConfig, match="fail-open"):
        VirtualSwitchModule("sw_bath", world, config=config)


def test_a_geyser_that_asks_to_restore_is_still_refused() -> None:
    """``allow_restore_on_power`` is not an escape hatch for a heating load."""
    world = build_world()
    config = {
        "type": "switch4",
        "room": "bath1",
        "channels": [
            {
                "relay": 1,
                "load": "geyser",
                "load_kind": "geyser",
                "relay_kind": "non_latching",
                "restore_mode": "restore_last",
                "allow_restore_on_power": "the customer likes a hot shower",
            }
        ],
    }
    with pytest.raises(UnsafeChannelConfig, match="come up OFF"):
        VirtualSwitchModule("sw_bath", world, config=config)


def test_the_pooja_lamp_keeps_its_contact_because_the_install_said_why() -> None:
    """A five-watt shrine lamp may resume -- with the reason on the record."""
    world = build_world()
    module = build_module(world)
    channel = module.channel("relay4")

    assert channel.load_kind is LoadKind.POOJA_LAMP
    assert "pooja lamp" in (channel.allow_restore_on_power or "")

    module.api.send_command("relay4", state=True)
    module.power_loss()
    module.power_restore()
    world.clock.advance(1.0)

    assert world.load("pooja_lamp").on is True


# ===========================================================================
# Entity set and config
# ===========================================================================


def test_entity_set_is_the_frozen_one() -> None:
    """Phase 2 diffs this against compiled firmware; a rename here is a rename
    in the field, so the whole set is asserted rather than sampled."""
    world = build_world()
    module = build_module(world)
    ids = {e["object_id"] for e in module.entity_manifest()}

    assert {f"relay{i}" for i in range(1, 5)} <= ids
    assert {f"wall{i}" for i in range(1, 5)} <= ids
    assert {f"hold{i}" for i in range(1, 5)} <= ids
    assert {
        "meter_voltage",
        "meter_current",
        "meter_power",
        "meter_energy",
    } <= ids
    assert module.device_type == "switch4"
    assert state(module, "device_type") == "switch4"


def test_unconfigured_channels_still_exist_and_drive_nothing() -> None:
    """The GPIO is on the PCB whether or not the installer used it."""
    world = build_world()
    module = build_module(world, "sw_bed1")  # three channels configured of four

    spare = module.channel("relay4")
    assert spare.load is None
    assert spare.load_kind is LoadKind.OTHER
    assert module.wall_switch_wired == {1: True, 2: True, 3: True, 4: False}

    module.api.send_command("relay4", state=True)
    world.clock.advance(1.0)
    assert spare.state is True
    assert state(module, "meter_power") == 0.0  # nothing hangs off it


def test_load_kind_defaults_to_the_worlds_load() -> None:
    """A channel that omits ``load_kind`` reads it off the load it drives."""
    world = build_world()
    module = build_module(
        world,
        "sw_living",
        config={
            "type": "switch4",
            "room": "living",
            "channels": [{"relay": 1, "load": "fan_living"}],
        },
    )
    channel = module.channel("relay1")

    assert channel.load_kind is LoadKind.FAN
    # A fan on this product is on a bistable relay, so it survives a cut.
    assert channel.relay_kind is RelayKind.LATCHING
    assert channel.restore_mode is RestoreMode.SENSE_ACTUAL


def test_a_channel_beyond_the_board_is_a_config_error() -> None:
    world = build_world()
    config = {
        "type": "switch4",
        "room": "living",
        "channels": [{"relay": 7, "load": "light_living", "load_kind": "light"}],
    }
    with pytest.raises(ValueError, match="outside relay1"):
        VirtualSwitchModule("sw_odd", world, config=config)


def test_the_device_ticks_at_the_worlds_physics_rate() -> None:
    """A one-second telemetry tick inside a 300 s world would buy nothing.

    It would re-read identical physics 300 times over, and an eight-week
    scenario would schedule five million callbacks to do it.
    """
    clock = VirtualClock(max_step=300.0)
    world = World.from_house("default", clock, overrides={"tick": 300.0})
    world.start()
    module = build_module(world)

    assert module.tick_period == 300.0
    module.api.send_command("relay1", state=True)
    clock.advance(3600.0)
    assert module.meter.energy_wh == pytest.approx(12.0, abs=1e-9)
