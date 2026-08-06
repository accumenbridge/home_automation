"""Tests for :class:`~sim.devices.db_module.VirtualDBModule`.

The DB module is the node that answers one question no other node can: *is this
house on mains or on battery right now?*  It answers it by disagreeing with
itself on purpose -- the two BL0940s keep reporting current while the mains-side
voltage sense reports zero volts -- and most of what follows is an attempt to
break that disagreement, either by making the zero look like an absence of a
reading or by making the absence look like a zero.

The rest is the safety half of the board: four coil contactors that must open
when the supply goes and must not close again on their own afterwards, however
the house file asks for it.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import pytest

from sim.clock import VirtualClock
from sim.devices.base import UnsafeChannelConfig
from sim.devices.db_module import VirtualDBModule
from sim.esphome_api import UNAVAILABLE, esphome_object_id
from sim.world import World

#: The entity set Phase 2 diffs against compiled ESPHome firmware.  A rename
#: here is a rename in firmware, so it is written out rather than derived.
FROZEN_DB_ENTITIES = {
    "relay1",
    "relay2",
    "relay3",
    "relay4",
    "meter_a_voltage",
    "meter_a_current",
    "meter_a_power",
    "meter_a_energy",
    "meter_b_voltage",
    "meter_b_current",
    "meter_b_power",
    "meter_b_energy",
    "grid_voltage",
    "grid_frequency",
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

#: A DB module wired the way ``default.yaml`` wires it: one geyser contactor,
#: an incomer CT on meter A and a geyser sub-circuit CT on meter B.
GEYSER_DB_CONFIG: Dict[str, Any] = {
    "type": "db_module",
    "room": "utility",
    "channels": [
        {
            "relay": 1,
            "load": "geyser",
            "load_kind": "geyser",
            "relay_kind": "non_latching",
            "restore_mode": "always_off",
        }
    ],
    "meter_a": "main",
    "meter_b": "geyser",
}


def build_world(**overrides: Any) -> World:
    merged: Dict[str, Any] = {"tick": 1.0}
    merged.update(overrides)
    clock = VirtualClock(max_step=1.0)
    world = World.from_house("default", clock, overrides=merged)
    world.start()
    return world


def build_module(
    world: World, name: str = "db", config: Optional[Dict[str, Any]] = None
) -> VirtualDBModule:
    module = VirtualDBModule(name, world, config=config or world.config["devices"][name])
    world.register_device(module)
    return module


def state(module: VirtualDBModule, object_id: str) -> Any:
    return module.api.entity(object_id).state


def on_inverter(world: World) -> None:
    """Take the mains away and let the inverter pick the house up."""
    world.power_outage()
    world.inverter_on()


# ===========================================================================
# The entity set
# ===========================================================================


def test_entity_set_is_the_frozen_one() -> None:
    """Exactly the contract's entities -- and no wall switches, no holds.

    A manual hold is a gesture made by somebody standing at a wall plate.
    There is no wall plate on a distribution board, so offering the entity
    would promise a gesture nobody can make.
    """
    world = build_world()
    module = build_module(world)

    object_ids = {e["object_id"] for e in module.entity_manifest()}
    assert object_ids == FROZEN_DB_ENTITIES | BASE_ENTITIES
    assert module.wall_switches == {}
    assert not any(
        oid.startswith("wall") or oid.startswith("hold") for oid in object_ids
    )
    assert module.device_type == "db_module"


def test_entity_names_derive_back_to_the_frozen_object_ids() -> None:
    """ESPHome sanitises the object_id out of the name; the two must agree.

    There is no ``object_id:`` key in real ESPHome, so a friendly rename moves
    the wire identity.  Checking the derivation here means the simulator fails
    before the firmware silently does.
    """
    world = build_world()
    module = build_module(world)

    for descriptor in module.entity_manifest():
        assert esphome_object_id(descriptor["name"]) == descriptor["object_id"]


def test_grid_sense_entities_carry_their_units() -> None:
    """A voltage in volts and a frequency in hertz, both measurements."""
    world = build_world()
    module = build_module(world)
    world.clock.advance(3.0)

    voltage = module.api.entity("grid_voltage")
    frequency = module.api.entity("grid_frequency")
    assert (voltage.unit_of_measurement, voltage.device_class) == ("V", "voltage")
    assert (frequency.unit_of_measurement, frequency.device_class) == ("Hz", "frequency")
    assert voltage.state_class == frequency.state_class == "measurement"


# ===========================================================================
# The grid sense -- the reason this board exists
# ===========================================================================


def test_grid_voltage_zero_during_outage_with_inverter_running() -> None:
    """Mains gone, house lit, ``grid_voltage`` reads 0.0 V while meters see load.

    This is the whole point of putting the sense *before* the changeover.  The
    inverter is carrying the house: the light is on, meter A is reading current
    through it, and the mains feed is dead.  If ``grid_voltage`` reported the
    inverter's output instead, an outage and a normal evening would be
    indistinguishable, and every KSEB-tariff figure and battery-runtime estimate
    downstream would be computed from the wrong supply.

    Note what is asserted about the zero: it is *available*.  Zero volts on a
    dead feed is a measurement taken by a working sense circuit, not an
    admission that the reading is unknown.
    """
    world = build_world()
    module = build_module(world)
    world.set_load("light_living", True)
    world.clock.advance(3.0)

    assert state(module, "grid_voltage") > 200.0  # mains, before the outage

    on_inverter(world)
    world.clock.advance(3.0)

    assert world.grid.supply_present is True
    assert world.grid.on_inverter is True

    grid_voltage = state(module, "grid_voltage")
    assert grid_voltage is not UNAVAILABLE
    assert grid_voltage == 0.0
    assert module.api.entity("grid_voltage").available is True

    # ...and the meters can still see the house drawing current, which is the
    # other half of the discrimination.  Without this the zero would be
    # indistinguishable from a whole-house shutdown.
    current = state(module, "meter_a_current")
    assert current is not UNAVAILABLE
    assert current > 0.0


def test_grid_voltage_zero_during_outage_with_no_inverter_either() -> None:
    """A dead feed reads zero whether or not anything is backing it up.

    The sense circuit is on the utility side.  What the house is running on
    makes no difference to what the utility side is doing, so the reading must
    not change when the inverter comes and goes.
    """
    world = build_world()
    module = build_module(world)
    world.power_outage()
    world.clock.advance(3.0)

    assert state(module, "grid_voltage") == 0.0

    world.inverter_on()
    world.clock.advance(3.0)
    assert state(module, "grid_voltage") == 0.0


def test_grid_voltage_returns_when_mains_returns() -> None:
    """The sense is a measurement, not a latch: it recovers on its own."""
    world = build_world()
    module = build_module(world)
    on_inverter(world)
    world.clock.advance(3.0)
    assert state(module, "grid_voltage") == 0.0

    world.power_restore()
    world.clock.advance(3.0)

    assert state(module, "grid_voltage") > 200.0
    assert state(module, "grid_frequency") == pytest.approx(50.0)


def test_grid_voltage_sags_under_house_load() -> None:
    """The mains sense reports the feed as it actually is, sag included.

    A 3 kW geyser on a long rural feeder really does pull the voltage down, and
    a sense that reported a flat 230 V would be reporting the nameplate rather
    than the supply.
    """
    world = build_world()
    module = build_module(world)
    world.clock.advance(3.0)
    idle = state(module, "grid_voltage")

    module.channel("relay1").set(True)
    world.clock.advance(3.0)
    loaded = state(module, "grid_voltage")

    assert loaded < idle
    assert 200.0 < loaded < 225.0


def test_grid_frequency_unavailable_without_mains() -> None:
    """No mains, no waveform, no frequency -- and no number either.

    ``Grid.mains_frequency`` answers 0.0 with the feed dead, and publishing
    that would be indistinguishable from a zero-cross detector with a cut
    track.  Frequency is a property of a waveform; with nothing on the utility
    side there is no waveform to have one, so the honest output is
    ``UNAVAILABLE``.

    This is the one place where ``grid_voltage`` and ``grid_frequency``
    deliberately answer differently about the same dead feed, and the test
    asserts both halves together so a future "make them consistent" tidy-up
    fails loudly.
    """
    world = build_world()
    module = build_module(world)
    world.clock.advance(3.0)
    assert state(module, "grid_frequency") == pytest.approx(50.0)

    on_inverter(world)
    world.clock.advance(3.0)

    assert state(module, "grid_frequency") is UNAVAILABLE
    assert module.api.entity("grid_frequency").available is False
    # Same instant, same feed, different answer -- on purpose.
    assert state(module, "grid_voltage") == 0.0


def test_grid_frequency_never_reports_the_inverter() -> None:
    """A modified-sine inverter has a frequency; this sense must not report it.

    The sense is before the changeover.  Reporting the inverter's 50 Hz would
    make the outage invisible on exactly the entity a hub would check to
    confirm the outage.
    """
    world = build_world()
    module = build_module(world)
    on_inverter(world)
    world.clock.advance(3.0)

    assert world.grid.inverter is not None
    assert world.grid.inverter.online is True
    assert state(module, "grid_frequency") is UNAVAILABLE


# ===========================================================================
# Metering on a waveform the chip cannot integrate
# ===========================================================================


def test_energy_marked_estimated_on_inverter() -> None:
    """Under modified sine the DEVICE publishes voltage and power UNAVAILABLE.

    A BL0940 samples and integrates assuming a sinusoid.  Fed the stepped
    output of a cheap inverter its voltage and power registers are wrong by a
    margin that varies with the load, so both go ``UNAVAILABLE`` while current
    -- which is unaffected -- keeps publishing.  Energy stops accruing: you
    cannot integrate a power you cannot measure, and the frozen lifetime total
    keeps publishing because "nothing was added" is true while "the lifetime
    figure is unknown" would not be.

    **Phase 3, not here:** actually *marking* the resulting energy figure as
    estimated -- back-filling the gap from the runtime and nameplate of the
    loads that ran, and flagging the reconciled kWh as an estimate on the
    customer's bill -- is hub work.  A device that invented a number to fill
    its own gap would be guessing, which rule 3 forbids.  What this test pins
    down is the raw material Phase 3 will need: an unambiguous, machine-
    readable "I could not measure this interval", available on the entity
    (``UNAVAILABLE``) and on the meter (``unmetered_s``).
    """
    world = build_world()
    module = build_module(world)
    world.set_load("light_living", True)
    world.clock.advance(3.0)

    assert state(module, "meter_a_voltage") > 200.0
    assert state(module, "meter_a_power") > 0.0

    on_inverter(world)
    world.clock.advance(3.0)

    assert world.grid.rms_voltage_valid is False
    assert state(module, "meter_a_voltage") is UNAVAILABLE
    assert state(module, "meter_a_power") is UNAVAILABLE
    assert state(module, "meter_b_voltage") is UNAVAILABLE
    assert state(module, "meter_b_power") is UNAVAILABLE

    # Current sensing survives a stepped waveform, so the meter must not go
    # silent altogether -- a node reporting nothing at all has a bug, and one
    # reporting a voltage has a worse one.
    assert state(module, "meter_a_current") > 0.0

    # The gap is measurable rather than merely absent, which is what Phase 3
    # needs in order to mark the interval estimated.
    frozen_kwh = module.meter_a.energy_kwh
    before_gap_s = module.meter_a.unmetered_s
    world.clock.advance(600.0)

    assert module.meter_a.energy_kwh == pytest.approx(frozen_kwh)
    assert module.meter_a.unmetered_s > before_gap_s
    energy = state(module, "meter_a_energy")
    assert energy is not UNAVAILABLE
    assert energy == pytest.approx(frozen_kwh)


def test_energy_resumes_accruing_when_mains_returns() -> None:
    """The gap closes by itself; nothing has to be told the outage ended."""
    world = build_world()
    module = build_module(world)
    world.set_load("light_living", True)
    on_inverter(world)
    world.clock.advance(120.0)
    frozen_kwh = module.meter_a.energy_kwh

    world.power_restore()
    world.clock.advance(600.0)

    assert module.meter_a.energy_kwh > frozen_kwh
    assert state(module, "meter_a_voltage") > 200.0
    assert state(module, "meter_a_power") > 0.0


# ===========================================================================
# Two CTs, two different circuits
# ===========================================================================


def test_meter_a_is_the_incomer_and_meter_b_is_the_sub_circuit() -> None:
    """``meter_a: main`` clamps the incomer; ``meter_b: geyser`` clamps one way.

    The double count is correct and deliberate: an incomer CT physically sees
    the geyser too.  Subtracting one from the other is arithmetic the hub does
    with two honest readings, not something the device should do for it.
    """
    world = build_world()
    module = build_module(world)

    assert set(module.meter_a.load_names) == set(world.loads)
    assert module.meter_b.load_names == ["geyser"]

    module.channel("relay1").set(True)
    world.set_load("light_living", True)
    world.clock.advance(3.0)

    geyser_w = state(module, "meter_b_power")
    house_w = state(module, "meter_a_power")
    assert geyser_w == pytest.approx(world.load("geyser").rated_w)
    # The incomer sees the geyser *and* the light, so it must read strictly
    # more than the sub-circuit CT.
    assert house_w > geyser_w


def test_meter_b_reads_zero_when_its_own_circuit_is_off() -> None:
    """Anti-creep: an idle sub-circuit reads exactly 0.0, not ADC noise.

    A meter that reported a third of a watt all night would invent 2.6 kWh a
    year of consumption, and every vampire-load figure built on it would be
    measuring the sensor.
    """
    world = build_world()
    module = build_module(world)
    world.set_load("light_living", True)
    world.clock.advance(3.0)

    assert state(module, "meter_b_power") == 0.0
    assert state(module, "meter_b_current") == 0.0
    # ...while the incomer, which sees the light, does not.
    assert state(module, "meter_a_power") > 0.0


def test_unfitted_second_ct_is_configurable() -> None:
    """A board installed with one CT measures one circuit and says so."""
    world = build_world()
    config = dict(GEYSER_DB_CONFIG, meter_b="none")
    module = build_module(world, config=config)
    module.channel("relay1").set(True)
    world.clock.advance(3.0)

    assert module.meter_b.load_names == []
    assert state(module, "meter_b_power") == 0.0
    assert state(module, "meter_a_power") > 0.0


def test_unknown_ct_load_fails_at_construction() -> None:
    """A CT around a load that does not exist is a config error, found now.

    Finding it three simulated days in, as a silently-zero reading, is the
    failure mode this eagerness exists to prevent.
    """
    world = build_world()
    config = dict(GEYSER_DB_CONFIG, meter_b="gyser")  # typo, on purpose
    with pytest.raises(KeyError, match="gyser"):
        build_module(world, config=config)


# ===========================================================================
# Contactors: fail-open by construction
# ===========================================================================


def test_db_geyser_channel_refuses_latching_config() -> None:
    """A geyser on a latching contactor is refused at construction time.

    A bistable contactor holds its position with no coil current, so it
    survives a KSEB cut in whatever state it was left in.  On a 3 kW immersion
    element in an empty house that means the element re-energises unattended
    when the power returns, hours later, with nobody there.  That is a wiring
    defect, and it fails when the house file is loaded rather than at review
    time.
    """
    world = build_world()
    config = dict(GEYSER_DB_CONFIG)
    config["channels"] = [
        {
            "relay": 1,
            "load": "geyser",
            "load_kind": "geyser",
            "relay_kind": "latching",
            "restore_mode": "always_off",
        }
    ]

    with pytest.raises(UnsafeChannelConfig) as raised:
        build_module(world, config=config)
    assert "geyser" in str(raised.value)
    assert "latching" in str(raised.value)


def test_db_geyser_channel_refuses_a_restore_mode_that_resumes() -> None:
    """There is no ``allow_restore_on_power`` escape hatch for a geyser.

    An AC that resumes after an outage costs money; a geyser that resumes can
    ignite.  The first is a defensible install choice with a stated reason, the
    second is not a choice at all.
    """
    world = build_world()
    config = dict(GEYSER_DB_CONFIG)
    config["channels"] = [
        {
            "relay": 1,
            "load": "geyser",
            "load_kind": "geyser",
            "relay_kind": "non_latching",
            "restore_mode": "restore_last",
            "allow_restore_on_power": "the customer likes a hot shower at six",
        }
    ]

    with pytest.raises(UnsafeChannelConfig) as raised:
        build_module(world, config=config)
    assert "ALWAYS_OFF" in str(raised.value)
    assert "no override" in str(raised.value)


def test_db_refuses_a_latching_contactor_on_any_load() -> None:
    """The board fits coil contactors, so no channel may ask to latch.

    Not a safety rule this time but a bill-of-materials one, and worth failing
    on anyway: a house file that believes relay 2 holds through an outage is
    describing hardware that was never fitted.
    """
    world = build_world()
    config = dict(GEYSER_DB_CONFIG)
    config["channels"] = [
        {
            "relay": 2,
            "load": "socket_living",
            "load_kind": "socket",
            "relay_kind": "latching",
        }
    ]

    with pytest.raises(UnsafeChannelConfig, match="contactor"):
        build_module(world, config=config)


def test_geyser_contactor_opens_on_power_loss_and_stays_open() -> None:
    """The two halves of fail-open: the coil drops out, and firmware agrees.

    The contact opening is physics -- no code runs.  Coming back up off is
    policy, and it is the half that could be got wrong, so it is asserted
    separately after the board has rebooted.
    """
    world = build_world()
    module = build_module(world)
    module.channel("relay1").set(True)
    world.clock.advance(3.0)
    assert world.load("geyser").on is True

    module.power_loss()
    assert module.channel("relay1").physical_state is False
    assert world.load("geyser").on is False

    module.power_restore()
    world.clock.advance(3.0)

    assert module.channel("relay1").physical_state is False
    assert state(module, "relay1") is False
    assert world.load("geyser").on is False


def test_unconfigured_contactors_exist_but_drive_nothing() -> None:
    """The output is on the PCB whether or not the installer used it."""
    world = build_world()
    module = build_module(world)

    for index in (2, 3, 4):
        channel = module.channel(f"relay{index}")
        assert channel.load is None
        channel.set(True)  # must not raise, must not touch any load
    world.clock.advance(3.0)

    assert state(module, "relay2") is True


def test_contactor_beyond_the_board_is_rejected() -> None:
    """A house file naming relay 5 on a four-way board is a config error."""
    world = build_world()
    config = dict(GEYSER_DB_CONFIG)
    config["channels"] = [{"relay": 5, "load": "geyser", "load_kind": "geyser"}]

    with pytest.raises(ValueError, match=r"outside relay1\.\.relay4"):
        build_module(world, config=config)


# ===========================================================================
# A dead board knows nothing
# ===========================================================================


def test_grid_sense_is_unavailable_when_the_board_itself_is_dead() -> None:
    """Unpowered is a different claim from zero volts, and must read that way.

    ``grid_voltage == 0.0`` says "I measured the feed and there is nothing on
    it".  A board with no supply of its own has measured nothing at all, and if
    it kept publishing 0.0 the hub would believe a dead node was still watching
    the mains -- and would never notice the outage ending.
    """
    world = build_world()
    module = build_module(world)
    world.clock.advance(3.0)
    assert state(module, "grid_voltage") > 200.0

    module.power_loss()

    assert state(module, "grid_voltage") is UNAVAILABLE
    assert state(module, "grid_frequency") is UNAVAILABLE
    assert state(module, "meter_a_current") is UNAVAILABLE

    world.clock.advance(60.0)
    assert state(module, "grid_voltage") is UNAVAILABLE

    module.power_restore()
    world.clock.advance(3.0)
    assert state(module, "grid_voltage") > 200.0


def test_lifetime_energy_survives_a_reboot() -> None:
    """A meter that reset its total on every KSEB blink could not be billed on."""
    world = build_world()
    module = build_module(world)
    module.channel("relay1").set(True)
    world.clock.advance(600.0)
    accrued = module.meter_b.energy_kwh
    assert accrued > 0.0

    module.reboot()
    world.clock.advance(3.0)

    assert module.meter_b.energy_kwh >= accrued
    assert state(module, "meter_b_energy") >= accrued


def test_board_keeps_metering_with_no_hub_connected() -> None:
    """No API client, no difference.  Nothing here depends on the hub."""
    world = build_world()
    module = build_module(world)
    module.channel("relay1").set(True)
    world.clock.advance(300.0)

    assert module.api.client_count == 0
    assert state(module, "meter_b_power") == pytest.approx(
        world.load("geyser").rated_w
    )
    assert module.meter_b.energy_kwh > 0.0
