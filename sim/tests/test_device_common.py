"""The fragments every device shares, and the reason they are shared.

Four device modules were written in parallel and each grew its own copy of the
ESPHome object_id check, the tick-period resolution and the channel-config
parsing.  :mod:`sim.devices.common` is the single copy.  These tests pin the
behaviour that the four modules used to each pin separately -- and, more to the
point, pin it *once*, so that tightening it later cannot leave three stale
duplicates behind passing their own tests.
"""

from __future__ import annotations

import math

import pytest

from sim.clock import VirtualClock
from sim.devices.base import LoadKind, RelayKind, RestoreMode, UnsafeChannelConfig
from sim.devices.common import (
    add_binary_sensor,
    add_sensor,
    add_switch,
    add_text_sensor,
    build_relay_channel,
    channel_specs,
    frozen_name,
    load_kind_for,
    resolve_tick_period,
)
from sim.esphome_api import APIServer, DeviceInfo, EntityKind, EntityNamingError
from sim.util import clamp
from sim.world import World


@pytest.fixture()
def world() -> World:
    return World.from_house("default", VirtualClock())


@pytest.fixture()
def api() -> APIServer:
    return APIServer(
        DeviceInfo(
            name="unit",
            model="ESP32-C3",
            mac_address="AA:BB:CC:DD:EE:FF",
            esphome_version="2025.5.0",
        )
    )


class _FakeDevice:
    """The three attributes the helpers actually touch, and nothing else."""

    tick_period = 1.0

    def __init__(self, world: World, **config: object) -> None:
        self.name = "unit"
        self.world = world
        self.config = dict(config)


# ----------------------------------------------------------------------- clamp


@pytest.mark.parametrize(
    "value, expected", [(-1.0, 0.0), (0.0, 0.0), (0.5, 0.5), (1.0, 1.0), (9.0, 1.0)]
)
def test_clamp_constrains_to_the_interval(value: float, expected: float) -> None:
    assert clamp(value, 0.0, 1.0) == expected


def test_clamp_lets_a_nan_through_rather_than_hiding_it() -> None:
    """A NaN that silently became 0.0 would be a room temperature nobody queried.

    Both comparisons are false for NaN, so it falls through unchanged -- which
    is loud, and loud is what a NaN needs to be.
    """
    assert math.isnan(clamp(float("nan"), 0.0, 1.0))


# ------------------------------------------------------------ entity naming


def test_frozen_name_returns_the_name_when_the_derivation_agrees() -> None:
    assert frozen_name("meter_a_voltage", "Meter A Voltage") == "Meter A Voltage"


def test_frozen_name_refuses_a_name_that_would_move_the_entity() -> None:
    """ESPHome has no ``object_id:``; a rename moves the entity on the wire.

    Phase 2 diffs compiled firmware against the manifest, so this has to fail in
    the simulator first or the diff is what discovers it.
    """
    with pytest.raises(EntityNamingError) as excinfo:
        frozen_name("tank_level", "Tank Level Percent")
    assert "tank_level_percent" in str(excinfo.value)


def test_the_add_helpers_register_the_right_kinds(api: APIServer) -> None:
    add_sensor(api, "tank_level", "Tank Level", unit_of_measurement="%")
    add_binary_sensor(api, "tank_full", "Tank Full", "problem")
    add_text_sensor(api, "pump_lockout", "Pump Lockout")
    add_switch(api, "pump", "Pump")
    assert api.entity("tank_level").kind is EntityKind.SENSOR
    assert api.entity("tank_full").kind is EntityKind.BINARY_SENSOR
    assert api.entity("pump_lockout").kind is EntityKind.TEXT_SENSOR
    assert api.entity("pump").kind is EntityKind.SWITCH


def test_a_sensor_is_a_measurement_unless_it_says_otherwise(api: APIServer) -> None:
    add_sensor(api, "tank_level", "Tank Level")
    add_sensor(api, "pump_runtime_today", "Pump Runtime Today",
               state_class="total_increasing")
    assert api.entity("tank_level").state_class == "measurement"
    assert api.entity("pump_runtime_today").state_class == "total_increasing"


def test_a_switch_never_reports_an_assumed_state(api: APIServer) -> None:
    """Nothing in this product reports a state it did not read.

    A latching relay's position is sensed, a pump's commanded intent is held in
    RAM, and a barrier releases its own direction switch at the limit -- so an
    assumed state would be a claim none of them is entitled to make.
    """
    assert add_switch(api, "pump", "Pump").assumed_state is False


def test_the_add_helpers_check_the_frozen_object_id(api: APIServer) -> None:
    with pytest.raises(EntityNamingError):
        add_sensor(api, "illuminance", "Light Level")


# ------------------------------------------------------------- tick resolution


def test_tick_period_follows_the_worlds_physics_tick(world: World) -> None:
    world.tick_s = 300.0
    assert resolve_tick_period(_FakeDevice(world)) == 300.0


def test_an_explicit_tick_period_wins_over_the_world(world: World) -> None:
    world.tick_s = 300.0
    assert resolve_tick_period(_FakeDevice(world, tick_period=5.0)) == 5.0


def test_tick_period_falls_back_to_the_class_default(world: World) -> None:
    world.tick_s = 0.0
    assert resolve_tick_period(_FakeDevice(world)) == 1.0


# ------------------------------------------------------------- channel parsing


def test_channel_specs_key_by_relay_index(world: World) -> None:
    device = _FakeDevice(world, channels=[{"relay": 3, "load": "geyser"}])
    assert set(channel_specs(device)) == {3}


def test_channel_specs_number_unnumbered_entries_in_order(world: World) -> None:
    device = _FakeDevice(world, channels=[{"load": "geyser"}, {"load": "pump"}])
    assert sorted(channel_specs(device)) == [1, 2]


def test_a_relay_configured_twice_is_refused(world: World) -> None:
    """The second entry would silently win and the first load would go dark.

    Which reads downstream as "the geyser never came on" rather than as a
    duplicated line in a house file.
    """
    device = _FakeDevice(
        world, channels=[{"relay": 1, "load": "geyser"}, {"relay": 1, "load": "pump"}]
    )
    with pytest.raises(ValueError, match="configured twice"):
        channel_specs(device)


def test_load_kind_is_read_off_the_world_when_the_channel_omits_it(
    world: World,
) -> None:
    """Stating it twice is two places for the same safety fact to disagree."""
    device = _FakeDevice(world)
    assert load_kind_for(device, {}, "geyser") is LoadKind.GEYSER


def test_a_stated_load_kind_wins(world: World) -> None:
    device = _FakeDevice(world)
    assert load_kind_for(device, {"load_kind": "socket"}, "geyser") is LoadKind.SOCKET


def test_an_unknown_load_falls_back_to_other(world: World) -> None:
    device = _FakeDevice(world)
    assert load_kind_for(device, {}, "no_such_load") is LoadKind.OTHER
    assert load_kind_for(device, {}, None) is LoadKind.OTHER


def test_build_relay_channel_carries_the_house_file_through(world: World) -> None:
    channel = build_relay_channel(
        _FakeDevice(world),
        2,
        {"load": "light_living", "load_kind": "light", "relay_kind": "latching"},
        default_relay_kind=RelayKind.NON_LATCHING,
    )
    assert channel.object_id == "relay2"
    assert channel.name == "Relay2"
    assert channel.load == "light_living"
    assert channel.relay_kind is RelayKind.LATCHING
    # Unstated: resolved per relay type, which for a latching relay means
    # reading the contact rather than pulsing the reset coil at boot.
    assert channel.restore_mode is RestoreMode.SENSE_ACTUAL


def test_build_relay_channel_applies_the_boards_default_relay_kind(
    world: World,
) -> None:
    channel = build_relay_channel(
        _FakeDevice(world),
        1,
        {"load": "light_living"},
        default_relay_kind=RelayKind.LATCHING,
    )
    assert channel.relay_kind is RelayKind.LATCHING


def test_build_relay_channel_still_refuses_an_unsafe_wiring(world: World) -> None:
    """The safety check belongs to ``RelayChannel`` and stays there.

    Assembling the arguments in one place must not have moved the refusal into
    it, or a device building a channel by hand would skip the check entirely.
    """
    with pytest.raises(UnsafeChannelConfig):
        build_relay_channel(
            _FakeDevice(world),
            1,
            {"load": "geyser", "relay_kind": "latching"},
            default_relay_kind=RelayKind.NON_LATCHING,
        )
