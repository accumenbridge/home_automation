"""Tests for the simulated BL0940.

The meter is the one device component whose output ends up on a customer's
bill, so the tests here are about honesty rather than plausibility: what it
publishes when it cannot measure, what it refuses to invent when there is
nothing to measure, and whether the loads it sums are the loads its CT is
actually around.

``docs/calibration.md`` §1.5 and §1.9 are the specification these mirror.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import pytest

from sim.clock import VirtualClock
from sim.devices.metering import BL0940, Calibration
from sim.devices.switch_module import VirtualSwitchModule
from sim.esphome_api import UNAVAILABLE, EntityNamingError
from sim.world import Waveform, World


def build_world(**overrides: Any) -> World:
    """A started world on the reference house, ticking once a second."""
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
# Anti-creep
# ===========================================================================


def test_anti_creep_suppresses_standby_noise() -> None:
    """A half-watt phantom load under ADC noise must publish exactly 0.0.

    Not "about zero".  0.3 W of published noise is 2.6 kWh a year of
    consumption the house never used, and every standby-load figure computed
    downstream from it would be measuring the sensor rather than the house.
    """
    world = build_world(
        loads={
            "trickle": {
                "room": "living",
                "kind": "socket",
                "profile": "electronic",
                "rated_w": 0.5,
                "power_factor": 0.5,
            }
        },
        devices={
            "sw_trickle": {
                "type": "switch4",
                "room": "living",
                "channels": [
                    {
                        "relay": 1,
                        "load": "trickle",
                        "load_kind": "socket",
                        "relay_kind": "latching",
                        "restore_mode": "sense_actual",
                    }
                ],
                # Noise on every channel, so "exactly 0.0" is a real claim
                # about the anti-creep logic and not an artefact of a silent
                # simulation.
                "meter_noise": {"voltage": 0.4, "current": 0.004, "power": 0.25},
            }
        },
    )
    module = build_module(world, "sw_trickle")

    module.api.send_command("relay1", state=True)
    world.clock.advance(30.0)

    assert world.load("trickle").on is True
    assert world.load("trickle").power_w == pytest.approx(0.5)
    # The load really is drawing; the meter really cannot resolve it.
    assert state(module, "meter_power") == 0.0
    assert state(module, "meter_current") == 0.0
    # Voltage has no creep threshold -- there is nothing to suppress, the
    # divider is across a live supply and reads one.
    assert state(module, "meter_voltage") > 200.0
    # Nothing was published, so nothing was integrated.  The bill and the
    # display cannot be allowed to disagree.
    assert state(module, "meter_energy") == 0.0
    assert module.meter.energy_wh == 0.0


def test_anti_creep_does_not_swallow_a_five_watt_lamp() -> None:
    """The counter-test: bench point P0b, a single LED lamp, must show up.

    A threshold set high enough to be comfortable is a threshold that hides
    real loads, which is why ``docs/calibration.md`` §1.5 checks both ends.
    """
    world = build_world()
    module = build_module(world)  # relay4 is the 5 W pooja lamp

    module.api.send_command("relay4", state=True)
    world.clock.advance(5.0)

    assert world.load("pooja_lamp").power_w == pytest.approx(5.0)
    assert state(module, "meter_power") == pytest.approx(5.0)
    assert state(module, "meter_current") > BL0940.ANTI_CREEP_A


# ===========================================================================
# Modified sine
# ===========================================================================


def test_meter_unavailable_on_modified_sine() -> None:
    """On an inverter, voltage and power go silent and current does not.

    Both halves matter.  A meter that went fully silent would lose the one
    reading that survives a stepped waveform; a meter that kept publishing
    voltage would be handing the hub a number that is wrong by an amount
    nobody can bound.
    """
    world = build_world()
    module = build_module(world)

    module.api.send_command("relay1", state=True)  # 12 W LED
    module.api.send_command("relay2", state=True)  # 60 W fan
    world.clock.advance(60.0)
    metered_before = module.meter.energy_wh
    assert metered_before > 0.0

    world.power_outage()
    world.inverter_on()
    world.clock.advance(10.0)

    assert world.grid.supply_present is True
    assert world.grid.waveform is Waveform.MODIFIED_SINE
    assert state(module, "meter_voltage") is UNAVAILABLE
    assert state(module, "meter_power") is UNAVAILABLE
    current = state(module, "meter_current")
    assert current is not UNAVAILABLE
    assert current > 0.2  # the fan is still turning and the CT still sees it

    # Energy stops accruing: there is no trustworthy power to integrate.  The
    # total itself stays published -- what was measured before is still true.
    world.clock.advance(600.0)
    assert module.meter.energy_wh == pytest.approx(metered_before)
    assert state(module, "meter_energy") == pytest.approx(metered_before / 1000.0)
    assert module.meter.unmetered_s == pytest.approx(610.0)
    assert len(world.events_of("meter.energy_gap_start")) == 1

    # Mains back, changeover drops the inverter, and measurement resumes.
    world.power_restore()
    world.clock.advance(60.0)
    assert world.grid.waveform is Waveform.SINE
    assert state(module, "meter_voltage") > 200.0
    assert state(module, "meter_power") == pytest.approx(72.0)
    assert module.meter.energy_wh > metered_before
    gap = world.events_of("meter.energy_gap_end")
    assert len(gap) == 1
    assert gap[0].fields["duration_s"] == pytest.approx(610.0, abs=1.0)


# ===========================================================================
# Energy
# ===========================================================================


def test_energy_integrates_published_power_over_an_hour() -> None:
    world = build_world()
    module = build_module(world)

    module.api.send_command("relay1", state=True)
    world.clock.advance(3600.0)

    # 12 W for one hour, and the meter agrees with the world it is measuring.
    assert module.meter.energy_wh == pytest.approx(12.0, abs=1e-9)
    assert state(module, "meter_energy") == pytest.approx(0.012, abs=1e-9)
    assert module.meter.energy_wh == pytest.approx(world.load("light_living").energy_wh)


def test_energy_survives_a_power_cut() -> None:
    """A lifetime total that resets on every KSEB blink cannot be billed."""
    world = build_world()
    module = build_module(world)

    module.api.send_command("relay1", state=True)
    world.clock.advance(1800.0)
    before = module.meter.energy_wh
    assert before > 0.0

    module.power_loss()
    assert state(module, "meter_energy") is UNAVAILABLE  # a dead node says nothing
    module.power_restore()
    world.clock.advance(1.0)

    assert module.meter.energy_wh >= before
    assert state(module, "meter_energy") == pytest.approx(module.meter.energy_kwh)


# ===========================================================================
# What the CT is actually around
# ===========================================================================


def test_meter_sums_exactly_the_loads_on_its_ct() -> None:
    """One clamp, one circuit.  A load on another board is not on this CT."""
    world = build_world()
    living = build_module(world, "sw_living")
    bed1 = build_module(world, "sw_bed1")

    assert living.meter.load_names == [
        "light_living",
        "fan_living",
        "socket_living",
        "pooja_lamp",
    ]
    assert bed1.meter.load_names == ["light_bed1", "fan_bed1", "light_outdoor"]

    bed1.api.send_command("relay1", state=True)  # 9 W bedroom light
    world.clock.advance(30.0)

    assert state(bed1, "meter_power") == pytest.approx(9.0)
    # The living-room clamp is around a different conductor and says so.
    assert state(living, "meter_power") == 0.0
    assert living.meter.energy_wh == 0.0
    # ...and the fridge, which is on neither board, is on neither meter.
    assert world.load("fridge").energy_wh > 0.0


def test_meter_loads_can_be_stated_explicitly() -> None:
    """A DB module's CT sits around one circuit, not the whole board."""
    world = build_world()
    module = build_module(
        world,
        "sw_living",
        config={
            "type": "switch4",
            "room": "living",
            "channels": [
                {
                    "relay": 1,
                    "load": "light_living",
                    "load_kind": "light",
                    "relay_kind": "latching",
                    "restore_mode": "sense_actual",
                },
                {
                    "relay": 2,
                    "load": "fan_living",
                    "load_kind": "fan",
                    "relay_kind": "latching",
                    "restore_mode": "sense_actual",
                },
            ],
            "meter_loads": ["fan_living"],
        },
    )

    module.api.send_command("relay1", state=True)
    module.api.send_command("relay2", state=True)
    world.clock.advance(30.0)

    assert module.meter.load_names == ["fan_living"]
    assert state(module, "meter_power") == pytest.approx(60.0)


def test_a_ct_around_a_load_that_does_not_exist_is_a_config_error() -> None:
    world = build_world()
    with pytest.raises(KeyError):
        BL0940(
            build_module(world), world, prefix="meter_x_", loads=["no_such_load"]
        )


# ===========================================================================
# Calibration
# ===========================================================================


def test_calibration_constants_are_substitutable() -> None:
    """The four bench constants apply exactly as ``calibrate_linear`` would."""
    calibration = {"gain_v": 0.98, "gain_i": 1.02, "offset_i": 0.001, "gain_p": 0.97}
    world = build_world()
    config = dict(world.config["devices"]["sw_living"])
    config["meter_calibration"] = calibration
    module = build_module(world, "sw_living", config=config)

    module.api.send_command("relay3", state=True)  # 90 W socket
    world.clock.advance(30.0)

    truth_w = world.load("socket_living").power_w
    truth_a = world.load("socket_living").current_a
    assert state(module, "meter_power") == pytest.approx(truth_w * 0.97)
    assert state(module, "meter_current") == pytest.approx(truth_a * 1.02 + 0.001)
    assert state(module, "meter_voltage") == pytest.approx(world.grid.voltage * 0.98)
    assert module.meter.calibration.as_dict() == calibration


def test_a_misspelt_calibration_constant_is_refused() -> None:
    """A typo that was silently ignored would ship as an uncalibrated unit."""
    with pytest.raises(ValueError, match="unknown calibration constant"):
        Calibration.from_spec({"gain_volts": 0.98})


def test_default_calibration_is_the_identity() -> None:
    identity = Calibration()
    assert identity.voltage(230.0) == 230.0
    assert identity.current(1.5) == 1.5
    assert identity.power(300.0) == 300.0


# ===========================================================================
# No supply
# ===========================================================================


def test_dead_supply_reads_zero_volts_and_not_unavailable() -> None:
    """Zero volts is a measurement.  ``unavailable`` would claim a sensor fault.

    Whether the node still has a rail of its own is the harness's business --
    on a DB module the metered circuit and the node's supply are genuinely
    different questions.  This pins the meter's half of the contract.
    """
    world = build_world()
    module = build_module(world)

    module.api.send_command("relay1", state=True)
    world.clock.advance(30.0)
    world.power_outage()  # no inverter: nothing is carrying the house
    world.clock.advance(5.0)

    assert world.grid.supply_present is False
    assert state(module, "meter_voltage") == 0.0
    assert state(module, "meter_current") == 0.0
    assert state(module, "meter_power") == 0.0
    assert state(module, "meter_energy") is not UNAVAILABLE


# ===========================================================================
# Entity identity
# ===========================================================================


def test_entity_names_derive_back_to_the_frozen_object_ids() -> None:
    """ESPHome sanitises the object_id out of the name; the two must agree."""
    world = build_world()
    module = build_module(world)
    ids = {e["object_id"] for e in module.entity_manifest()}
    assert {"meter_voltage", "meter_current", "meter_power", "meter_energy"} <= ids

    meter = module.meter
    assert meter.name_prefix == "Meter"
    assert module.api.entity("meter_voltage").name == "Meter Voltage"
    assert module.api.entity("meter_energy").unit_of_measurement == "kWh"
    assert module.api.entity("meter_energy").state_class == "total_increasing"


def test_a_name_prefix_that_would_rename_the_entity_is_refused() -> None:
    world = build_world()
    module = build_module(world)
    meter = BL0940(
        module,
        world,
        prefix="meter_b_",
        loads=["light_living"],
        # Reads fine to a human and sanitises to 'meterb_voltage', which is a
        # different entity from the frozen 'meter_b_voltage'.
        name_prefix="MeterB",
    )
    with pytest.raises(EntityNamingError):
        meter.build_entities()


def test_meter_a_and_meter_b_prefixes_name_themselves() -> None:
    world = build_world()
    module = build_module(world)
    meter = BL0940(module, world, prefix="meter_b_", loads=["light_living"])
    assert meter.name_prefix == "Meter B"
    meter.build_entities()
    assert module.api.entity("meter_b_power").name == "Meter B Power"
