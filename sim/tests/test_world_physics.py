"""Physics tests for the world model.

These are the tests the scenarios stand on.  If a scenario asserts that a
vacant house crosses 75 % RH, that assertion is only worth anything if the
humidity model would have got there on its own -- so the interesting tests here
measure the simulation rather than reading back the parameter that drove it.
"""

from __future__ import annotations

import math
from datetime import timedelta

import pytest

from sim.clock import IST, VirtualClock
from sim.world import (
    Grid,
    HouseConfigError,
    Inverter,
    Load,
    LoadProfile,
    Occupancy,
    PartitionKind,
    Person,
    Room,
    Tank,
    Waveform,
    World,
    deep_merge,
    heat_index,
    house_names,
    load_alias_map,
    load_house,
    validate_house,
)


def build(house: str = "default", *, tick: float = 1.0, seed: int = 0, **overrides) -> World:
    """A started world on a fresh clock."""
    overrides = dict(overrides)
    overrides["tick"] = tick
    clock = VirtualClock(max_step=max(60.0, tick))
    world = World.from_house(house, clock, seed=seed, overrides=overrides)
    world.start()
    return world


# ===========================================================================
# Thermal integration
# ===========================================================================


def test_room_integration_is_analytic_and_exact_at_any_dt() -> None:
    """A 300 s step and a 1 s step must describe the same room.

    This is the property that lets the eight-week fridge scenario run with a
    300 s tick: an explicit Euler step with a two-hour time constant would not
    merely be inaccurate here, it would drift somewhere else entirely.
    """
    fine = Room(name="r", temperature=20.0)
    coarse = Room(name="r", temperature=20.0)

    for _ in range(3 * 3600):
        fine.step(1.0, outdoor_c=34.0, outdoor_rh=80.0)
    for _ in range(36):
        coarse.step(300.0, outdoor_c=34.0, outdoor_rh=80.0)

    assert fine.temperature == pytest.approx(coarse.temperature, abs=1e-9)
    assert fine.humidity == pytest.approx(coarse.humidity, abs=1e-9)
    # ...and it is the true solution, not two identically wrong numbers.
    tau_steps = math.exp(-Room(name="r").k_gain * 3 * 3600)
    assert fine.temperature == pytest.approx(34.0 + (20.0 - 34.0) * tau_steps, abs=1e-9)


def test_room_integration_is_exact_with_the_compressor_running() -> None:
    fine = Room(name="r", temperature=30.0)
    coarse = Room(name="r", temperature=30.0)
    cooling = Room(name="r").k_cool

    for _ in range(1800):
        fine.step(1.0, outdoor_c=34.0, outdoor_rh=80.0, cooling=cooling)
    for _ in range(6):
        coarse.step(300.0, outdoor_c=34.0, outdoor_rh=80.0, cooling=cooling)

    assert fine.temperature == pytest.approx(coarse.temperature, abs=1e-9)
    assert fine.temperature < 30.0


def test_whole_house_agrees_between_a_1s_and_a_300s_tick() -> None:
    """The contract's headline: same scenario, two tick sizes, 0.1 degC."""
    fine = build(tick=1.0)
    coarse = build(tick=300.0)
    fine.clock.advance(6 * 3600)
    coarse.clock.advance(6 * 3600)

    for name in fine.rooms:
        assert fine.room(name).temperature == pytest.approx(
            coarse.room(name).temperature, abs=0.1
        ), f"room {name} diverged between tick sizes"
        assert fine.room(name).humidity == pytest.approx(
            coarse.room(name).humidity, abs=0.5
        )


def test_a_closed_room_drifts_towards_outdoor_temperature() -> None:
    world = build(tick=60.0, weather={"temperature": 36.0})
    start = world.room("bed1").temperature
    world.clock.advance(6 * 3600)
    settled = world.room("bed1").temperature
    assert start < settled < 36.0
    # Two-and-a-bit hour time constant: six hours gets most of the way there.
    assert settled == pytest.approx(36.0, abs=1.0)


def test_open_windows_speed_up_infiltration() -> None:
    closed = build(weather={"temperature": 36.0})
    opened = build(weather={"temperature": 36.0})
    opened.open_window("bed1_window")
    assert opened.room("bed1").windows_open

    closed.clock.advance(1800)
    opened.clock.advance(1800)
    assert opened.room("bed1").temperature > closed.room("bed1").temperature
    assert opened.events_of("window.open")


def test_heat_index_is_the_rothfusz_regression() -> None:
    # NWS reference: 32.2 C (90 F) at 70 % RH feels like about 41 C (106 F).
    assert heat_index(32.2, 70.0) == pytest.approx(41.0, abs=1.0)
    # Mild weather falls back to the simple average and stays near dry bulb.
    assert heat_index(22.0, 50.0) == pytest.approx(22.0, abs=1.5)
    # More moisture always feels worse.
    assert heat_index(34.0, 80.0) > heat_index(34.0, 40.0)


def test_room_illuminance_combines_daylight_and_lamps() -> None:
    world = build(tick=60.0)
    world.clock.advance_to("12:00")
    daylight = world.room("living").illuminance
    assert daylight > 300.0

    world.clock.advance_to("23:00")
    assert world.room("living").illuminance == pytest.approx(0.0)
    world.set_load("light_living", True)
    world.clock.advance(2)
    assert world.room("living").illuminance == pytest.approx(320.0)

    # A lamp on a dead grid lights nothing.
    world.power_outage()
    world.clock.advance(2)
    assert world.room("living").illuminance == pytest.approx(0.0)


# ===========================================================================
# Compressor duty -- measured, never read back
# ===========================================================================


@pytest.mark.parametrize(
    "ambient, expected",
    [(28.0, 0.35), (33.0, 0.45), (38.0, 0.55)],
)
def test_fridge_duty_is_measured_from_the_simulation(ambient: float, expected: float) -> None:
    """Duty comes out of the trailing-window measurement, not the parameter.

    The kitchen is pinned so the ambient is exactly the one under test; every
    other number here is observed from a day of simulated running.
    """
    world = build(tick=60.0)
    world.room("kitchen").pin_temperature(ambient)
    world.clock.advance(24 * 3600)

    fridge = world.load("fridge")
    measured = fridge.duty_cycle_window(12 * 3600)
    assert measured == pytest.approx(expected, abs=0.02)
    # And the runtime that produced it really did accumulate.
    assert fridge.runtime_s == pytest.approx(expected * 24 * 3600, rel=0.02)


def test_measured_duty_is_the_same_at_a_coarse_tick() -> None:
    """A 300 s tick must not quantise a 35 % duty into something else.

    Sampling the compressor state once per tick would report 50 % here, which
    is why the load integrates the exact overlap of the step with the duty
    window instead.
    """
    duties = []
    for tick in (1.0, 60.0, 300.0):
        world = build(tick=tick)
        world.room("kitchen").pin_temperature(28.0)
        world.clock.advance(12 * 3600)
        duties.append(world.load("fridge").duty_cycle_window(6 * 3600))
    assert max(duties) - min(duties) < 0.01
    assert duties[0] == pytest.approx(0.35, abs=0.02)


def test_a_degraded_door_seal_raises_the_measured_duty() -> None:
    """The eight-week vitals scenario in miniature."""
    world = build(tick=300.0)
    world.room("kitchen").pin_temperature(28.0)
    fridge = world.load("fridge")

    world.clock.advance(7 * 24 * 3600)
    baseline = fridge.duty_cycle_window(7 * 24 * 3600)

    fridge.degrade(0.75)
    world.clock.advance(7 * 24 * 3600)
    degraded = fridge.duty_cycle_window(7 * 24 * 3600)

    assert baseline == pytest.approx(0.35, abs=0.02)
    assert (degraded - baseline) / baseline >= 0.20


def test_duty_history_survives_an_eight_week_run_quickly() -> None:
    world = build(tick=300.0)
    world.room("kitchen").pin_temperature(30.0)
    world.clock.advance(56 * 24 * 3600)
    fridge = world.load("fridge")
    assert fridge.duty_cycle_window(7 * 24 * 3600) == pytest.approx(0.39, abs=0.02)
    # The very first week is still readable eight weeks later.
    assert fridge._run_at(0.0) == 0.0
    assert fridge.cycles_per_hour(24 * 3600) == pytest.approx(2.0, abs=0.1)


# ===========================================================================
# Loads
# ===========================================================================


def test_load_inrush_shows_up_then_settles() -> None:
    load = Load(
        name="fan",
        room="living",
        kind="fan",
        profile=LoadProfile.MOTOR,
        rated_w=60.0,
        power_factor=0.85,
        inrush_multiple=4.0,
        inrush_s=0.3,
    )
    load.mark_switched(True)
    assert load.power_w == pytest.approx(240.0)

    load.step_state(1.0, 28.0)
    load.step_energy(1.0)
    assert load.power_w == pytest.approx(60.0)
    assert load.current_a == pytest.approx(60.0 / (230.0 * 0.85))


def test_a_load_with_no_supply_draws_nothing() -> None:
    world = build()
    world.set_load("fan_living", True)
    world.clock.advance(5)
    assert world.load("fan_living").power_w == pytest.approx(60.0)

    world.power_outage()
    world.clock.advance(2)
    fan = world.load("fan_living")
    assert fan.on is True  # the relay is still closed
    assert fan.power_w == 0.0
    assert fan.current_a == 0.0
    assert world.total_power_w() == 0.0


def test_energy_accumulates_at_the_running_power() -> None:
    world = build()
    world.set_load("socket_living", True)
    world.clock.advance(3600)
    # 90 W for an hour, plus a fraction of a second of soft-start surge.
    assert world.load("socket_living").energy_wh == pytest.approx(90.0, rel=0.01)


# ===========================================================================
# Grid, inverter, waveform validity
# ===========================================================================


def test_grid_voltage_sags_under_load_and_dies_in_an_outage() -> None:
    world = build()
    idle = world.grid.voltage
    world.set_load("geyser", True)
    world.clock.advance(5)
    assert world.grid.voltage < idle - 10.0

    world.power_outage()
    assert world.grid.voltage == 0.0
    assert world.grid.mains_voltage == 0.0
    assert world.grid.mains_frequency == 0.0
    assert world.grid.supply_present is False


def test_modified_sine_invalidates_rms_voltage_but_not_current() -> None:
    """The crux of ``inverter_modified_sine``.

    A BL0940 integrating a stepped waveform cannot produce a trustworthy RMS
    voltage or power figure.  The grid says so here; the metering code turns
    that into ``UNAVAILABLE``.
    """
    world = build()
    assert world.grid.waveform is Waveform.SINE
    assert world.grid.rms_voltage_valid is True

    world.power_outage()
    world.inverter_on()
    world.clock.advance(2)

    assert world.grid.supply_present is True
    assert world.grid.waveform is Waveform.MODIFIED_SINE
    assert world.grid.rms_voltage_valid is False
    # Mains is genuinely at zero volts -- a true reading, not an unknown one.
    assert world.grid.mains_voltage == 0.0
    assert world.grid.voltage > 200.0

    world.power_restore()
    assert world.grid.inverter.online is False
    assert world.grid.waveform is Waveform.SINE
    assert world.grid.rms_voltage_valid is True


def test_inverter_runtime_falls_as_the_battery_drains() -> None:
    inverter = Inverter(battery_wh=1200.0, soc=1.0, max_output_w=800.0)
    inverter.turn_on()

    full = inverter.runtime_remaining_s(200.0)
    assert full == pytest.approx(1200.0 * 3600.0 * 0.85 / 200.0)

    inverter.step(3600.0, 200.0)
    half = inverter.runtime_remaining_s(200.0)
    assert half < full
    assert inverter.soc == pytest.approx(1.0 - (200.0 / 0.85) / 1200.0)
    # Nothing plugged in never runs out; reporting a finite number would lie.
    assert inverter.runtime_remaining_s(0.0) == math.inf


def test_inverter_drains_in_the_world_at_the_connected_load() -> None:
    world = build()
    world.power_outage()
    world.inverter_on()
    world.set_load("fan_living", True)
    world.clock.advance(10)

    inverter = world.grid.inverter
    before_soc = inverter.soc
    before = inverter.runtime_remaining_s(200.0)
    world.clock.advance(2 * 3600)
    assert inverter.soc < before_soc
    assert inverter.runtime_remaining_s(200.0) < before


def test_inverter_trips_on_a_sustained_overload_but_rides_out_inrush() -> None:
    inverter = Inverter(battery_wh=1200.0, max_output_w=800.0)
    inverter.turn_on()

    inverter.step(0.3, 1500.0)  # a compressor starting
    assert inverter.online is True

    for _ in range(10):
        inverter.step(1.0, 900.0)
    assert inverter.online is False
    assert inverter.overloaded is True


def test_inverter_stops_when_the_battery_is_empty() -> None:
    inverter = Inverter(battery_wh=10.0, max_output_w=800.0)
    inverter.turn_on()
    inverter.step(3600.0, 500.0)
    assert inverter.soc == 0.0
    assert inverter.online is False
    assert inverter.runtime_remaining_s(500.0) == 0.0

    grid = Grid(mains_present=False, inverter=inverter)
    assert grid.supply_present is False
    assert grid.voltage == 0.0


# ===========================================================================
# Water
# ===========================================================================


def test_tank_distance_is_what_the_ultrasonic_actually_sees() -> None:
    tank = Tank(capacity_l=1000.0, level_l=1000.0, height_cm=100.0, sensor_offset_cm=30.0)
    assert tank.distance_cm == pytest.approx(30.0)
    assert tank.is_full is True

    tank.set_level_pct(0.0)
    assert tank.distance_cm == pytest.approx(130.0)
    assert tank.is_empty is True

    tank.set_level_pct(50.0)
    assert tank.distance_cm == pytest.approx(80.0)
    assert not tank.is_full and not tank.is_empty


def test_the_pump_is_commandable_with_a_dry_source() -> None:
    """The interlock lives on the device.  The physics must not pre-empt it.

    A tank that refused to run a dry pump would make the dry-run scenario pass
    with the interlock deleted, which is the opposite of a test.
    """
    tank = Tank(level_l=200.0, inflow_lpm=30.0, source_available=False)
    tank.pump_running = True

    tank.step(600.0)

    assert tank.pump_running is True
    assert tank.level_l == pytest.approx(200.0)
    assert tank.pumping_dry is True
    assert tank.dry_runtime_s == pytest.approx(600.0)
    assert tank.pump_runtime_s == pytest.approx(600.0)


def test_the_pump_fills_when_the_source_is_wet() -> None:
    tank = Tank(capacity_l=1000.0, level_l=200.0, inflow_lpm=30.0)
    tank.pump_running = True
    tank.step(600.0)
    assert tank.level_l == pytest.approx(500.0)
    assert tank.level_pct == pytest.approx(50.0)


def test_a_tank_can_be_overfilled_and_says_so() -> None:
    tank = Tank(capacity_l=1000.0, level_l=990.0, inflow_lpm=60.0)
    tank.pump_running = True
    tank.step(600.0)
    assert tank.level_l == pytest.approx(1000.0)
    assert tank.overflow_l > 0.0
    assert tank.is_full is True


def test_energising_the_pump_motor_fills_the_tank() -> None:
    """The contactor and the motor cannot disagree.

    The utility node's interlocks decide whether the motor is energised; once
    it is, water moves.  Nothing here refuses a command -- an interlock can
    only be proven by a world that would otherwise have obeyed.
    """
    world = build()
    assert world.tank.pump_running is False

    world.set_load("pump", True)
    assert world.tank.pump_running is True
    world.clock.advance(600)
    assert world.tank.level_l == pytest.approx(800.0, abs=1.0)

    world.set_load("pump", False)
    assert world.tank.pump_running is False
    world.clock.advance(600)
    assert world.tank.level_l == pytest.approx(800.0, abs=1.0)


def test_a_pump_with_a_dry_sump_runs_and_delivers_nothing() -> None:
    world = build()
    world.tank.set_source(False)
    world.set_load("pump", True)
    world.clock.advance(900)

    assert world.tank.pump_running is True
    assert world.tank.pumping_dry is True
    assert world.tank.level_l == pytest.approx(500.0)
    assert world.load("pump").power_w == pytest.approx(750.0)


def test_the_pump_stops_when_the_supply_does() -> None:
    world = build()
    world.set_load("pump", True)
    world.clock.advance(60)
    world.power_outage()
    world.clock.advance(60)
    assert world.tank.pump_running is False


def test_household_draw_empties_the_tank() -> None:
    world = build()
    world.tank.draw_lpm = 5.0
    world.clock.advance(3600)
    assert world.tank.level_l == pytest.approx(500.0 - 5.0 * 60.0)
    assert world.resolve("tank.level_pct") == pytest.approx(world.tank.level_pct)


# ===========================================================================
# Occupancy, partitions and sensor visibility
# ===========================================================================


def test_pir_cannot_see_through_any_wall_but_open_plan_is_not_a_wall() -> None:
    world = build()
    bed1, living = world.room("bed1"), world.room("living")

    assert bed1.partition_to("bed2") is PartitionKind.THIN
    assert bed1.can_pir_see("bed2") is False  # thin is still a wall to infrared
    assert bed1.can_pir_see("living") is False
    assert living.can_pir_see("kitchen") is True  # open plan, no partition
    assert living.can_pir_see("bath1") is False


def test_radar_bleeds_through_a_thin_partition_only_when_configured() -> None:
    world = build()
    bed1 = world.room("bed1")

    assert bed1.can_radar_see("bed2") is False
    assert bed1.can_radar_see("bed2", through_thin=True) is True
    # Naming a room behind concrete buys nothing.
    assert bed1.can_radar_see("living", through_thin=True) is False

    world.person("achan").move_to("bed2", at=world.clock.now)
    occupancy = world.occupancy
    assert occupancy.radar_bodies("bed1") == 0
    assert occupancy.radar_bodies("bed1", bleed_rooms=["bed2"]) == 1
    # ...and infrared still sees nothing at all.
    assert occupancy.pir_bodies("bed1") == 0
    assert occupancy.pir_triggered("bed1") is False


def test_a_bleed_through_target_reads_as_a_distant_one() -> None:
    world = build()
    world.person("amma").move_to("bed1", at=world.clock.now)
    world.person("achan").move_to("bed2", at=world.clock.now)
    occupancy = world.occupancy

    near = occupancy.nearest_distance_cm("bed1")
    far = occupancy.nearest_distance_cm("bed2")
    assert near is not None and far is not None
    with_bleed = occupancy.nearest_distance_cm("bed1", bleed_rooms=["bed2"])
    assert with_bleed == pytest.approx(min(near, world.room("bed1").depth_cm + far))


def test_pir_fires_on_entering_and_on_leaving_then_goes_quiet() -> None:
    world = build()
    clock = world.clock
    occupancy = world.occupancy

    world.person("amma").move_to("bath1", at=clock.now)
    assert occupancy.moved_recently("bath1", 5.0) is True
    assert occupancy.moved_recently("living", 5.0) is True  # they left it

    clock.advance(30)
    assert occupancy.moved_recently("bath1", 5.0) is False
    assert occupancy.pir_triggered("bath1") is False
    assert occupancy.bodies_in("bath1") == 1  # still there, just still


def test_stationary_tracking_is_what_mmwave_holds_on_to() -> None:
    world = build()
    clock = world.clock
    world.person("amma").move_to("bed1", at=clock.now)

    clock.advance(20 * 60)
    assert world.occupancy.stationary_in("bed1", 19 * 60) is True
    assert world.occupancy.moved_recently("bed1", 5.0) is False

    world.person("amma").stir(at=clock.now)
    assert world.occupancy.stationary_in("bed1", 60.0) is False
    assert world.occupancy.moved_recently("bed1", 5.0) is True


def test_leaving_the_house_empties_it() -> None:
    world = build()
    clock = world.clock
    assert world.occupancy.total_bodies() == 2

    for name in ("amma", "achan"):
        world.person(name).move_to(None, at=clock.now)
    assert world.occupancy.total_bodies() == 0
    assert world.person("amma").inside is False
    assert world.occupancy.bodies_in("living") == 0


def test_body_placement_is_seeded_and_reproducible() -> None:
    def walk(seed: int) -> list[float]:
        world = build(seed=seed)
        positions = []
        for room in ("bed1", "bed2", "living", "kitchen"):
            world.person("amma").move_to(room, at=world.clock.now)
            positions.append(world.person("amma").distance_cm)
        return positions

    assert walk(0) == walk(0)
    assert walk(0) != walk(7)


def test_occupancy_without_rooms_still_answers() -> None:
    clock = VirtualClock()
    occupancy = Occupancy(clock)
    occupancy.add(Person(name="guest", room="hall"))
    assert occupancy.bodies_in("hall") == 1
    assert occupancy.radar_bodies("hall") == 1
    assert occupancy.nearest_distance_cm("hall") is not None


# ===========================================================================
# Air conditioning and the IR link
# ===========================================================================


def test_a_blocked_ir_command_changes_nothing_and_says_so() -> None:
    """The silent failure the hub's power-feedback retry loop exists to catch."""
    world = build()
    unit = world.ac("ac_bed1")
    unit.block_ir(True)

    before = (unit.power, unit.mode, unit.setpoint_c)
    assert unit.receive_ir({"power": True, "mode": "cool", "setpoint": 21.0}) is False
    assert (unit.power, unit.mode, unit.setpoint_c) == before
    assert unit.ir_commands_dropped == 1

    world.clock.advance(600)
    assert world.load("ac_bed1").power_w == 0.0

    unit.block_ir(False)
    assert unit.receive_ir({"power": True, "mode": "cool", "setpoint": 21.0}) is True
    assert unit.power is True
    assert unit.setpoint_c == 21.0


def test_the_compressor_cools_the_room_and_cycles_on_hysteresis() -> None:
    world = build(tick=5.0, weather={"temperature": 33.0})
    world.clock.advance(1800)
    unit = world.ac("ac_bed1")
    assert unit.receive_ir({"power": True, "mode": "cool", "setpoint": 24.0}) is True

    world.clock.advance(60)
    assert unit.compressor_on is True
    assert world.load("ac_bed1").power_w == pytest.approx(1150.0 + 75.0)

    world.clock.advance(3600)
    bed1 = world.room("bed1")
    assert 23.5 < bed1.temperature < 25.0
    # It got there by cycling, not by running flat out.
    assert world.load("ac_bed1").duty_cycle_window(1800) < 0.9
    assert world.load("ac_bed1").start_count > 1


def test_an_ac_with_no_supply_does_not_cool() -> None:
    world = build(weather={"temperature": 33.0})
    world.ac("ac_bed1").receive_ir({"power": True, "mode": "cool", "setpoint": 20.0})
    world.clock.advance(600)
    cooled = world.room("bed1").temperature

    world.power_outage()
    world.clock.advance(1800)
    assert world.ac("ac_bed1").cooling_active is False
    assert world.room("bed1").temperature > cooled


def test_dry_mode_pulls_humidity_down_harder_than_cool_mode() -> None:
    results = {}
    for mode in ("cool", "dry"):
        world = build(tick=30.0, weather={"temperature": 30.0, "humidity": 90.0})
        world.ac("ac_bed1").receive_ir({"power": True, "mode": mode, "setpoint": 26.0})
        world.clock.advance(4 * 3600)
        results[mode] = world.room("bed1").humidity

    assert results["dry"] < results["cool"]
    assert results["dry"] < 55.0


def test_fan_mode_moves_air_and_removes_nothing() -> None:
    world = build(weather={"temperature": 33.0})
    world.ac("ac_bed1").receive_ir({"power": True, "mode": "fan"})
    world.clock.advance(1800)
    unit = world.ac("ac_bed1")
    assert unit.compressor_on is False
    assert unit.cooling_active is False
    assert world.load("ac_bed1").power_w == pytest.approx(75.0)


# ===========================================================================
# The vacant house -- the Guardian precondition
# ===========================================================================


def test_a_closed_vacant_house_crosses_75_percent_rh_in_the_monsoon() -> None:
    """Physically reachable, not scripted.

    Nothing in ``vacant.yaml`` sets an indoor humidity target.  The house is
    shut, the outdoor air is monsoon-saturated, and infiltration does the rest.
    """
    world = build("vacant", tick=300.0)
    assert world.occupancy.total_bodies() == 0
    assert all(room.closed for room in world.rooms.values())

    living = world.room("living")
    assert living.humidity < 60.0

    crossed_after_h = None
    for hour in range(1, 3 * 24 + 1):
        world.clock.advance(3600)
        if crossed_after_h is None and living.humidity > 75.0:
            crossed_after_h = hour

    assert crossed_after_h is not None, "vacant house never reached 75 % RH"
    assert crossed_after_h <= 48
    assert living.humidity > 85.0
    # Every room, not just the one with the biggest window.
    assert all(room.humidity > 75.0 for room in world.rooms.values())


# ===========================================================================
# World plumbing
# ===========================================================================


def test_supply_and_voltage_are_live_not_sampled_once_per_tick() -> None:
    """A device ticking at 1 s must see an outage in a world ticking at 300 s.

    Loads read the supply through the grid rather than caching a copy at each
    physics tick, so there is no window in which a relay still looks live
    because the world has not caught up yet.
    """
    world = build(tick=300.0)
    world.set_load("fan_living", True)
    world.clock.advance(300)
    fan = world.load("fan_living")
    assert fan.power_w > 0.0

    world.power_outage()
    assert fan.supplied is False
    assert fan.power_w == 0.0
    assert fan.voltage == 0.0
    assert world.room("living").illuminance == pytest.approx(0.0)

    world.power_restore()
    assert fan.supplied is True
    assert fan.power_w > 0.0


def test_a_standalone_load_keeps_its_own_supply_flag() -> None:
    load = Load(name="lamp", room="living", kind="light", rated_w=10.0)
    load.mark_switched(True)
    assert load.power_w == pytest.approx(10.0)
    load.supplied = False
    assert load.power_w == 0.0
    load.voltage = 110.0
    load.supplied = True
    assert load.current_a == pytest.approx(10.0 / 110.0)


def test_load_kinds_resolve_consistently_across_the_house() -> None:
    """Every load reports the same kind type, whatever the import order was.

    ``Load.kind`` is resolved through the device layer lazily, and a half
    resolved house -- one load holding a plain string and the next holding the
    enum -- would make ``kind in HEATING_LOADS`` answer differently depending
    on which load asked.
    """
    world = build()
    kinds = {type(load.kind) for load in world.loads.values()}
    assert len(kinds) == 1

    assert world.load("geyser").kind == "geyser"
    assert world.load("ac_bed1").kind == "ac"
    assert world.load("light_living").kind.value == "light"


def test_set_load_drives_the_world_and_is_readable_back() -> None:
    world = build()
    assert world.load("light_living").on is False
    world.set_load("light_living", True)
    assert world.load("light_living").on is True
    world.clock.advance(2)
    assert world.total_power_w() > 12.0

    with pytest.raises(KeyError):
        world.set_load("no_such_load", True)


def test_events_are_timestamped_and_queryable() -> None:
    world = build()
    world.clock.advance(60)
    world.log_event("pump.dry_run_blocked", device="utility", level_pct=3.0)
    world.clock.advance(60)
    world.log_event("pump.dry_run_blocked", device="utility", level_pct=3.0)
    world.log_event("relay.changed", load="geyser")

    blocked = world.events_of("pump.dry_run_blocked")
    assert len(blocked) == 2
    assert blocked[0].at < blocked[1].at
    assert blocked[0].fields["level_pct"] == 3.0
    assert world.events_of("nothing.happened") == []
    assert len(world.recent_events(2)) == 2
    assert "pump.dry_run_blocked" in str(blocked[0])


def test_resolve_walks_dotted_paths() -> None:
    world = build()
    world.clock.advance(60)

    assert world.resolve("rooms.bed1.temperature") == world.room("bed1").temperature
    assert world.resolve("tank.level_pct") == world.tank.level_pct
    assert world.resolve("grid.voltage") == world.grid.voltage
    assert world.resolve("weather.humidity") == world.weather.humidity
    assert world.resolve("people.amma.room") == "living"
    assert world.resolve("total_power_w") == world.total_power_w()
    # A callable that needs an argument comes back unevaluated.
    assert world.resolve("loads.fridge.duty_cycle_window")(60.0) >= 0.0
    assert world.resolve("loads.fridge.energy_wh") == world.load("fridge").energy_wh

    with pytest.raises(KeyError):
        world.resolve("rooms.attic.temperature")


def test_register_device_and_lookup() -> None:
    world = build()

    class FakeDevice:
        name = "sw_test"

    device = world.register_device(FakeDevice())
    assert world.device("sw_test") is device
    with pytest.raises(KeyError):
        world.device("missing")


def test_the_physics_tick_is_a_single_timer() -> None:
    world = build()
    before = world.room("bed1").temperature
    world.clock.advance(600)
    after = world.room("bed1").temperature
    assert before != after

    world.stop()
    world.clock.advance(3600)
    assert world.room("bed1").temperature == after

    # ...and restarting picks up where it left off without a giant dt jump.
    world.start()
    world.clock.advance(60)
    assert abs(world.room("bed1").temperature - after) < 0.2


def test_integrate_now_catches_up_a_partial_interval() -> None:
    world = build(tick=300.0)
    world.clock.advance(150)
    stale = world.room("bed1").temperature
    world.integrate_now()
    assert world.room("bed1").temperature != stale


def test_a_world_needs_no_config_at_all() -> None:
    world = World.from_config({}, VirtualClock())
    world.start()
    world.clock.advance(60)
    assert world.rooms == {}
    assert world.total_power_w() == 0.0
    assert world.grid.supply_present is True
    assert world.tank.capacity_l == 1000.0


def test_two_worlds_with_the_same_seed_are_identical() -> None:
    def run(seed: int) -> dict:
        world = build(seed=seed, tick=60.0)
        world.person("amma").move_to("bed1", at=world.clock.now)
        world.set_load("fan_living", True)
        world.clock.advance(4 * 3600)
        return world.snapshot()

    assert run(0) == run(0)


# ===========================================================================
# House configuration
# ===========================================================================


@pytest.mark.parametrize("name", sorted(house_names()))
def test_every_shipped_house_is_internally_consistent(name: str) -> None:
    """Channels point at loads, loads point at rooms, adjacency is symmetric.

    A typo in a room name would otherwise surface as a scenario that silently
    asserts nothing, which is worse than a scenario that fails.
    """
    config = load_house(name)
    assert validate_house(config) == []

    rooms = config["rooms"]
    loads = config.get("loads") or {}

    for load_name, spec in loads.items():
        assert spec["room"] in rooms, f"{name}: load {load_name} has no room"

    for room_name, spec in rooms.items():
        for other, partition in (spec.get("adjacent") or {}).items():
            assert other in rooms
            back = rooms[other]["adjacent"]
            assert back[room_name] == partition, (
                f"{name}: {room_name}->{other} is {partition} but the reverse is "
                f"{back.get(room_name)}"
            )

    for device, spec in (config.get("devices") or {}).items():
        for channel in spec.get("channels") or []:
            assert channel["load"] in loads, f"{name}: {device} drives a ghost load"
        for key in ("load", "pump_load"):
            if spec.get(key):
                assert spec[key] in loads
        if spec.get("room"):
            assert spec["room"] in rooms


@pytest.mark.parametrize("name", sorted(house_names()))
def test_every_shipped_house_builds_and_runs(name: str) -> None:
    world = build(name, tick=60.0)
    world.clock.advance(2 * 3600)
    assert world.total_power_w() >= 0.0
    assert set(world.rooms) == set(load_house(name)["rooms"])


def test_default_house_has_the_rooms_and_loads_the_brief_names() -> None:
    config = load_house("default")
    assert set(config["rooms"]) == {
        "living",
        "kitchen",
        "bed1",
        "bed2",
        "bath1",
        "utility",
        "outdoor",
    }
    assert set(config["loads"]) == {
        "light_living",
        "light_bed1",
        "fan_living",
        "fan_bed1",
        "geyser",
        "pump",
        "ac_bed1",
        "fridge",
        "socket_living",
        "pooja_lamp",
        "light_outdoor",
    }
    assert config["rooms"]["bed1"]["adjacent"]["bed2"] == "thin"
    assert config["rooms"]["living"]["adjacent"]["kitchen"] == "open"
    assert config["rooms"]["living"]["adjacent"]["bed1"] == "solid"


def test_hazardous_loads_are_wired_fail_open_in_every_house() -> None:
    """Mirrors ``RelayChannel``'s own refusal, one layer earlier.

    A house file that would make ``RelayChannel`` raise should fail at load
    time with a readable message rather than deep inside device construction.
    """
    fail_open = {"geyser", "pump", "motor", "barrier"}
    default_off = fail_open | {"ac", "pooja_lamp"}

    for name in house_names():
        config = load_house(name)
        for device, spec in (config.get("devices") or {}).items():
            for channel in spec.get("channels") or []:
                kind = channel.get("load_kind")
                where = f"{name}/{device} relay {channel['relay']}"
                if kind in fail_open:
                    assert channel["relay_kind"] == "non_latching", (
                        f"{where} would hold contact through a power cut and "
                        "re-energise a load that can injure or ignite"
                    )
                    assert channel["restore_mode"] == "always_off", where
                    assert not channel.get("allow_restore_on_power"), where
                elif kind in default_off and channel["restore_mode"] != "always_off":
                    assert channel.get("allow_restore_on_power"), (
                        f"{where} resumes after a power event without saying why"
                    )


def test_a_resuming_default_off_channel_needs_a_stated_reason() -> None:
    config = load_house("default")
    channel = config["devices"]["sw_living"]["channels"][3]
    assert channel["load_kind"] == "pooja_lamp"
    assert channel["allow_restore_on_power"]

    del channel["allow_restore_on_power"]
    problems = validate_house(config)
    assert any("allow_restore_on_power" in p for p in problems)


def test_a_fail_open_channel_cannot_buy_its_way_out() -> None:
    config = load_house("default")
    config["devices"]["db"]["channels"][0]["allow_restore_on_power"] = "convenience"
    config["devices"]["db"]["channels"][0]["restore_mode"] = "restore_last"
    problems = validate_house(config)
    assert any("no override" in p for p in problems)
    assert any("may never set allow_restore_on_power" in p for p in problems)


def test_load_alias_map_points_a_scenario_at_the_right_entity() -> None:
    aliases = load_alias_map(load_house("default"))
    assert aliases["geyser"] == ("db", "relay1")
    assert aliases["light_living"] == ("sw_living", "relay1")
    assert aliases["pump"] == ("utility", "pump")
    # A fridge is on a plug; nothing switches it, so it has no alias.
    assert "fridge" not in aliases

    gate_aliases = load_alias_map(load_house("society_gate"))
    assert gate_aliases["barrier"] == ("gate1", "barrier_open")


def test_deep_merge_replaces_lists_and_merges_mappings() -> None:
    base = {"a": {"b": 1, "c": 2}, "list": [1, 2, 3], "x": 1}
    merged = deep_merge(base, {"a": {"c": 9, "d": 4}, "list": [], "y": 2})
    assert merged == {
        "a": {"b": 1, "c": 9, "d": 4},
        "list": [],
        "x": 1,
        "y": 2,
    }
    assert base["a"] == {"b": 1, "c": 2}, "deep_merge must not mutate its input"


def test_scenario_overrides_reach_the_world() -> None:
    world = build(weather={"temp_max": 38.0, "humidity_max": 99.0})
    assert world.weather.temp_max == 38.0
    assert world.weather.humidity_max == 99.0


def test_vacant_house_inherits_the_default_house() -> None:
    default = load_house("default")
    vacant = load_house("vacant")
    assert set(vacant["rooms"]) == set(default["rooms"])
    assert set(vacant["loads"]) == set(default["loads"])
    assert vacant["weather"]["humidity_min"] == 85.0
    assert all(spec["room"] is None for spec in vacant["people"].values())


def test_a_broken_house_is_rejected_with_a_readable_reason() -> None:
    config = load_house("default")

    config["loads"]["light_living"]["room"] = "ballroom"
    config["rooms"]["bed1"]["adjacent"]["bed2"] = "open"  # bed2 still says thin
    config["devices"]["sw_living"]["channels"][0]["load"] = "ghost_lamp"

    problems = validate_house(config)
    assert any("ballroom" in p for p in problems)
    assert any("bed2" in p and "thin" in p for p in problems)
    assert any("ghost_lamp" in p for p in problems)

    with pytest.raises(HouseConfigError) as excinfo:
        load_house("default", overrides={"loads": {"pump": {"room": "nowhere"}}})
    assert "nowhere" in str(excinfo.value)


def test_a_bleed_room_behind_concrete_is_rejected() -> None:
    config = load_house("default")
    config["devices"]["presence_bed1"]["bleed_rooms"] = ["living"]
    problems = validate_house(config)
    assert any("bleed room 'living'" in p for p in problems)


def test_clock_start_is_never_the_wall_clock() -> None:
    world = build()
    assert world.clock.now.tzinfo == IST
    assert world.clock.now.year == 2025
    assert world.clock.now - world.clock.start == timedelta(0)
