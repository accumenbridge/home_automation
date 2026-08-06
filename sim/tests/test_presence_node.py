"""Tests for :class:`~sim.devices.presence_node.VirtualPresenceNode`.

Two things are being pinned down here, and they pull in opposite directions.

The first is *physical fidelity*: a PIR that cannot see through a wall, a radar
that can, a person sitting perfectly still going invisible to one sensor and
staying visible to the other, and an IR command that vanishes without a trace
when something is standing in front of the blaster.  Every one of those is a
real complaint from a real presence install, and a simulator that smoothed any
of them over would let Phase 3 ship logic that only works in the simulator.

The second is *restraint*: this node must not decide anything.  There is no
occupancy entity here, no dwell timer, no lux threshold.  If one ever appears,
:func:`test_presence_node_publishes_no_derived_state` fails -- because the
moment the node has an opinion about whether the room is occupied, the hub has
to reconcile its opinion against the node's, and the two will disagree the
first time either is updated without the other.
"""

from __future__ import annotations

import copy
from datetime import datetime
from typing import Any, Dict, List, Optional

import pytest

from sim.clock import IST, VirtualClock
from sim.devices.presence_node import (
    BH1750_MAX_LX,
    LD2410_MAX_RANGE_CM,
    LD2410_NO_TARGET_CM,
    VirtualPresenceNode,
    coolix_command,
    coolix_payload,
    coolix_words,
    decode_ir_code,
    encode_ir_code,
)
from sim.esphome_api import UNAVAILABLE, EntityKind
from sim.world import World

#: Entities this device is contractually required to expose, beyond the base
#: set every node carries.  Frozen: Phase 2 diffs this against the entity list
#: produced by compiling the real ESPHome YAML, so a rename here is a rename in
#: firmware and a breaking change for every dashboard downstream.
PRESENCE_ENTITIES = {
    "mmwave_presence",
    "mmwave_moving",
    "mmwave_still",
    "pir",
    "mmwave_moving_distance",
    "mmwave_still_distance",
    "mmwave_detection_distance",
    "mmwave_moving_energy",
    "mmwave_still_energy",
    "illuminance",
    "temperature",
    "humidity",
    "ir_last_received",
}

BASE_ENTITIES = {
    "veyviz_version",
    "device_type",
    "uptime",
    "wifi_signal",
    "status",
    "restart",
    "factory_reset",
}

#: Words that only ever appear in the name of an entity that has made a
#: judgement.  A node that publishes any of these has stopped measuring and
#: started deciding, and there is now a second source of truth in the house.
DERIVED_STATE_WORDS = (
    "occupan",
    "occupied",
    "dwell",
    "threshold",
    "vacant",
    "empty",
    "away",
    "arrive",
    "depart",
    "timeout",
    "delay",
    "night",
    "auto",
    "scene",
    "should",
)


def build_world(
    *,
    at: Optional[datetime] = None,
    **overrides: Any,
) -> World:
    """A default house wound to ``at``, with its physics running."""
    merged: Dict[str, Any] = {"tick": 1.0}
    merged.update(overrides)
    start = at or datetime(2025, 6, 1, 21, 0, tzinfo=IST)
    clock = VirtualClock(start=start, max_step=1.0)
    world = World.from_house("default", clock, overrides=merged)
    world.start()
    return world


def build_node(
    world: World,
    name: str = "presence_bed1",
    config: Optional[Dict[str, Any]] = None,
) -> VirtualPresenceNode:
    node = VirtualPresenceNode(
        name, world, config=config or world.config["devices"][name]
    )
    world.register_device(node)
    return node


def node_config(world: World, name: str, **changes: Any) -> Dict[str, Any]:
    """A copy of a house device block with some keys replaced."""
    config = copy.deepcopy(world.config["devices"][name])
    config.update(changes)
    return config


def state(node: VirtualPresenceNode, object_id: str) -> Any:
    return node.api.entity(object_id).state


def put_person(
    world: World, who: str, room: str, *, distance_cm: float
) -> Any:
    """Move somebody into a room and pin how far they are from the node.

    Placement is normally drawn from the world's seeded RNG, which is
    reproducible but not *legible*.  Pinning it keeps a range assertion about
    the sensor rather than about the random stream.
    """
    person = world.person(who)
    person.move_to(room, at=world.clock.now)
    person.distance_cm = float(distance_cm)
    return person


# ===========================================================================
# Restraint: the node measures, it does not decide
# ===========================================================================


def test_presence_node_publishes_no_derived_state() -> None:
    """No occupancy state machine, no dwell timer, no lux threshold.

    Everything this node exposes is a reading.  ``mmwave_presence`` is not an
    exception: it is the LD2410's own gate-threshold flag, arriving over UART
    already decided by the module, and its raw energies go out beside it so the
    hub can reach a different conclusion.  What the room *means* -- occupied,
    vacant, somebody wandering at 3 a.m. -- is a hub question answered with
    several sensors at once, and it is not answered here.
    """
    world = build_world()
    node = build_node(world)

    object_ids = set(node.api.entities)
    assert object_ids == BASE_ENTITIES | PRESENCE_ENTITIES

    # Checked against object_ids *and* names, because ESPHome derives the wire
    # identity from the name -- a derived-state entity would give itself away in
    # either.  ``device_class`` is deliberately not checked: it is a dashboard
    # rendering hint, not a claim, and it carries no logic.
    for entity in node.api.entities.values():
        haystack = f"{entity.object_id} {entity.name}".lower()
        for word in DERIVED_STATE_WORDS:
            assert word not in haystack, (
                f"entity {entity.object_id!r} looks like derived state "
                f"(matched {word!r}); that belongs in the hub"
            )

    # The only service is the IR blaster.  Nothing configures a threshold, a
    # timer or a mode over the API, because there is nothing here to configure.
    assert node.api.services == ["send_ir_coolix"]

    # And no relay: a presence node that could switch a light would be able to
    # act on its own readings, which is precisely what must not be possible.
    assert node.channels == {}
    assert not [
        e for e in node.api.entities.values() if e.kind is EntityKind.SWITCH
    ]


def test_entity_kinds_match_the_contract() -> None:
    """The frozen entity set, domain by domain."""
    world = build_world()
    node = build_node(world)
    kinds = {oid: e.kind for oid, e in node.api.entities.items()}

    for oid in ("mmwave_presence", "mmwave_moving", "mmwave_still", "pir"):
        assert kinds[oid] is EntityKind.BINARY_SENSOR
    for oid in (
        "mmwave_moving_distance",
        "mmwave_still_distance",
        "mmwave_detection_distance",
        "mmwave_moving_energy",
        "mmwave_still_energy",
        "illuminance",
        "temperature",
        "humidity",
    ):
        assert kinds[oid] is EntityKind.SENSOR
    assert kinds["ir_last_received"] is EntityKind.TEXT_SENSOR

    manifest = {row["object_id"]: row for row in node.entity_manifest()}
    assert manifest["illuminance"]["unit_of_measurement"] == "lx"
    assert manifest["mmwave_still_energy"]["unit_of_measurement"] == "%"

    # The three ranges, field for field against the ld2410 sensor schema:
    # centimetres, device_class distance, whole numbers (the module's range
    # fields are uint16 counts of cm), state_class measurement so the hub can
    # graph them, and ICON_SIGNAL.
    for oid in (
        "mmwave_moving_distance",
        "mmwave_still_distance",
        "mmwave_detection_distance",
    ):
        assert manifest[oid]["unit_of_measurement"] == "cm"
        assert manifest[oid]["device_class"] == "distance"
        assert manifest[oid]["accuracy_decimals"] == 0
        assert manifest[oid]["state_class"] == "measurement"
        assert manifest[oid]["icon"] == "mdi:signal-distance-variant"

    # The sht3xd platform ships one decimal; two would be precision the part is
    # not sold with.
    assert manifest["temperature"]["accuracy_decimals"] == 1


# ===========================================================================
# The PIR: infrared does not pass walls, and does not see stillness
# ===========================================================================


def test_pir_cannot_see_through_wall() -> None:
    """Somebody moving in bed2 must not trip the PIR in bed1.

    bed1 and bed2 share a thin plasterboard partition.  Thin is thin for radar;
    for a 10 micron infrared wavelength it is a wall like any other.  This is
    the failure the radar is on the board to cover, and if the PIR ever
    "helpfully" saw through it the two sensors would stop disagreeing -- and the
    hub's ability to tell a body apart from a warm wall would go with it.
    """
    world = build_world()
    node = build_node(world, "presence_bed1")

    person = put_person(world, "amma", "bed2", distance_cm=100.0)
    world.clock.advance(1.0)
    person.stir(at=world.clock.now)
    person.distance_cm = 100.0
    world.clock.advance(1.0)

    # The motion is genuinely happening, one room over.
    assert world.occupancy.pir_triggered("bed2") is True
    assert state(node, "pir") is False

    # ...and the radar in the same box does see her, which is the whole point
    # of fitting both.
    assert state(node, "mmwave_presence") is True


def test_pir_silent_for_still_person() -> None:
    """A person who sits perfectly still leaves the PIR off.

    This is the single most common complaint about PIR-only presence: the
    lights go out on somebody reading in a chair.  The part is a motion
    detector with a retriggerable hold, not a presence detector, and after the
    hold expires it has nothing to say.
    """
    world = build_world()
    node = build_node(world, "presence_bed1")

    put_person(world, "amma", "bed1", distance_cm=200.0)

    # Walking in trips it.
    world.clock.advance(1.0)
    assert state(node, "pir") is True

    # Sitting down does not keep it tripped.
    world.clock.advance(node.pir_hold_s + 2.0)
    assert state(node, "pir") is False

    # She has not gone anywhere.
    world.clock.advance(20 * 60)
    assert state(node, "pir") is False
    assert world.occupancy.bodies_in("bed1") == 1


def test_pir_retriggers_on_fresh_motion() -> None:
    """The hold is a hardware monostable, and it re-arms on every edge."""
    world = build_world()
    node = build_node(world, "presence_bed1")
    person = put_person(world, "amma", "bed1", distance_cm=200.0)

    world.clock.advance(node.pir_hold_s + 2.0)
    assert state(node, "pir") is False

    person.stir(at=world.clock.now)
    world.clock.advance(1.0)
    assert state(node, "pir") is True


# ===========================================================================
# The radar: holds stillness, and bleeds through thin walls
# ===========================================================================


def test_mmwave_holds_still_person() -> None:
    """Twenty minutes of not moving, and the radar still has her.

    Held by the stationary gates, which is what a 24 GHz module measures that a
    PIR cannot: chest movement is a range-bin phase change, not a heat edge.
    The moving gates go quiet, and the two energies being published separately
    is what lets the hub tell "somebody is reading" from "somebody walked past".
    """
    world = build_world()
    node = build_node(world, "presence_bed1")

    put_person(world, "amma", "bed1", distance_cm=200.0)
    world.clock.advance(20 * 60)

    assert state(node, "mmwave_presence") is True
    assert state(node, "mmwave_still") is True
    assert state(node, "mmwave_moving") is False
    # One body, stationary, two metres out. The still range has her; the moving
    # range reads the module's no-target zero because there is no moving
    # component to measure; the detection range -- the module's own resolved
    # target -- agrees with the still range because there is one body to
    # resolve. The LD2410 has no target *count*: that is an LD2450 quantity,
    # and "how many people" is not a question this part answers.
    assert state(node, "mmwave_still_distance") == pytest.approx(200.0)
    assert state(node, "mmwave_moving_distance") == LD2410_NO_TARGET_CM
    assert state(node, "mmwave_detection_distance") == pytest.approx(200.0)

    still = state(node, "mmwave_still_energy")
    moving = state(node, "mmwave_moving_energy")
    assert still > node.still_threshold
    assert moving <= node.moving_threshold
    assert still > moving

    # The PIR next to it has had nothing to report for nineteen of those
    # twenty minutes.  Both readings are correct; they are answering different
    # questions.
    assert state(node, "pir") is False


def test_moving_person_reads_as_moving() -> None:
    """Walking lights the moving gates and leaves the still gates quiet."""
    world = build_world()
    node = build_node(world, "presence_bed1")

    put_person(world, "amma", "bed1", distance_cm=200.0)
    world.clock.advance(1.0)
    assert state(node, "mmwave_moving") is True
    assert state(node, "mmwave_presence") is True
    assert state(node, "mmwave_moving_energy") > state(node, "mmwave_still_energy")

    world.clock.advance(10.0)
    assert state(node, "mmwave_moving") is False
    assert state(node, "mmwave_still") is True
    assert state(node, "mmwave_still_energy") > state(node, "mmwave_moving_energy")


def test_mmwave_bleeds_through_thin_partition() -> None:
    """The node in bed1 reports the neighbour in bed2, every single run.

    The house wires bed1's node for 6 m of reach inside a 4.2 m room, so its
    last range gates sit past the plasterboard.  That is a commissioning fault
    with a fixed cause and a fixed fix -- not an intermittent one -- so the
    simulator reproduces it deterministically.  A flaky version of this would be
    worse than no version: Phase 3 would learn to ignore it.
    """
    world = build_world()
    node = build_node(world, "presence_bed1")
    assert node.bleed_rooms == ["bed2"]

    put_person(world, "amma", "bed2", distance_cm=100.0)
    world.clock.advance(10.0)

    assert state(node, "mmwave_presence") is True
    assert state(node, "mmwave_still") is True

    # bed1 is 4.2 m deep, so a body 1 m into bed2 is 5.2 m from the sensor.
    # Bleed-through always looks like a distant *stationary* target, and that
    # pair of facts -- still, and further away than the room is deep -- is the
    # only clue in the raw data. It is why the still range is published
    # separately from the detection range rather than collapsed into one
    # number: a single "distance" could not say which kind of return it was.
    assert state(node, "mmwave_still_distance") == pytest.approx(520.0)
    assert state(node, "mmwave_detection_distance") == pytest.approx(520.0)
    assert state(node, "mmwave_moving_distance") == LD2410_NO_TARGET_CM

    target = node.radar_targets()[0]
    assert target.room == "bed2"
    assert target.through_partition is True

    # Nobody is actually in bed1, and the PIR says so.
    assert world.occupancy.bodies_in("bed1") == 0
    assert state(node, "pir") is False


def test_bleed_through_needs_the_configured_range() -> None:
    """Same wall, same neighbour, a range setting that stops short: nothing.

    Bleed-through takes two facts at once -- a thin partition *and* gates that
    reach past it.  Turning the range down is the actual field fix, so a
    simulator that bled through regardless of range would be modelling a
    problem nobody could solve.
    """
    world = build_world()
    node = build_node(
        world,
        "presence_bed1",
        config=node_config(world, "presence_bed1", mmwave_max_distance_cm=400),
    )

    put_person(world, "amma", "bed2", distance_cm=100.0)
    world.clock.advance(10.0)

    assert node.radar_targets() == []
    assert state(node, "mmwave_presence") is False
    for oid in (
        "mmwave_moving_distance",
        "mmwave_still_distance",
        "mmwave_detection_distance",
    ):
        assert state(node, oid) == LD2410_NO_TARGET_CM


def test_bleed_through_is_reproducible() -> None:
    """Two identically seeded runs bleed identically.

    Nothing about the bleed comes from a random draw, and the body placement
    that does come from one is drawn from the world's seeded generator.  Run it
    twice, get the same numbers -- otherwise a scenario asserting on this could
    only ever be flaky.
    """
    readings: List[Dict[str, Any]] = []
    for _ in range(2):
        world = build_world()
        node = build_node(world, "presence_bed1")
        # Deliberately *not* pinned: the placement comes from world.rng, and
        # that stream is part of what has to be reproducible.
        world.person("amma").move_to("bed2", at=world.clock.now)
        world.clock.advance(10.0)
        readings.append(
            {
                oid: state(node, oid)
                for oid in (
                    "mmwave_presence",
                    "mmwave_still",
                    "mmwave_moving",
                    "mmwave_moving_distance",
                    "mmwave_still_distance",
                    "mmwave_detection_distance",
                    "mmwave_still_energy",
                    "mmwave_moving_energy",
                )
            }
        )
    assert readings[0] == readings[1]


def test_solid_walls_block_the_radar_too() -> None:
    """Thin is a special case; concrete stops 24 GHz dead.

    The living-room node is configured with no bleed rooms and every boundary
    around it except the kitchen is solid, so a body in bed1 is invisible to it.
    """
    world = build_world()
    node = build_node(world, "presence_living", config=None)
    # Clear the room the node is in so only the far-side body could register.
    world.person("amma").move_to("bed1", at=world.clock.now)
    world.person("achan").move_to("bed1", at=world.clock.now)
    world.clock.advance(10.0)

    assert node.bleed_rooms == []
    assert node.radar_targets() == []
    assert state(node, "mmwave_presence") is False
    assert state(node, "pir") is False


def test_distance_reads_the_no_target_zero_in_an_empty_room() -> None:
    """An empty room puts a uint16 zero in all three range fields.

    This is the one place the simulator publishes a number it would rather not.
    0 cm is not a measurement -- it is inside the module's own blind zone, where
    no return can exist -- and rule 5 would have it be ``UNAVAILABLE``.  But the
    LD2410 puts all three ranges in every 10 Hz frame and
    ``components/ld2410/ld2410.cpp`` publishes them verbatim through
    ``SAFE_PUBLISH_SENSOR``, which has no NaN path and no missing-state path.
    Modelling silence here would be modelling a wire message that never happens,
    and Phase 3 would then be written against a state the hardware never sends.
    The honest split is: the simulator carries the zero, and the *hub* is where
    "0 cm means no target" is known -- once, in one place.
    """
    world = build_world()
    node = build_node(world, "presence_bed1")
    world.clock.advance(5.0)

    assert world.occupancy.bodies_in("bed1") == 0
    for oid in (
        "mmwave_moving_distance",
        "mmwave_still_distance",
        "mmwave_detection_distance",
    ):
        assert state(node, oid) == LD2410_NO_TARGET_CM
    assert state(node, "mmwave_presence") is False
    # Zero gate energy, on the other hand, is a true measurement.
    assert state(node, "mmwave_still_energy") == 0.0
    assert state(node, "mmwave_moving_energy") == 0.0


def test_blind_zone_swallows_a_target_on_the_sensor() -> None:
    """Inside the module's blind zone the transmit leakage wins."""
    world = build_world()
    node = build_node(world, "presence_bed1")
    put_person(world, "amma", "bed1", distance_cm=5.0)
    world.clock.advance(10.0)

    assert node.radar_targets() == []
    assert state(node, "mmwave_presence") is False


def test_unrepresentable_range_is_refused() -> None:
    """A house file asking for 9 m of reach is describing hardware that is not
    on the board.  Clamping silently would let a scenario 'prove' it works."""
    world = build_world()
    with pytest.raises(ValueError, match="mmwave_max_distance_cm"):
        build_node(
            world,
            "presence_bed1",
            config=node_config(
                world, "presence_bed1", mmwave_max_distance_cm=LD2410_MAX_RANGE_CM + 300
            ),
        )


# ===========================================================================
# Light and air
# ===========================================================================


def test_illuminance_tracks_daylight() -> None:
    """Daylight through the window, and darkness when there is none."""
    night = build_world(at=datetime(2025, 6, 1, 0, 0, tzinfo=IST))
    night_node = build_node(night, "presence_living")
    night.clock.advance(2.0)
    assert night.weather.outdoor_lux == 0.0
    assert state(night_node, "illuminance") == 0.0

    noon = build_world(at=datetime(2025, 6, 1, 12, 0, tzinfo=IST))
    noon_node = build_node(noon, "presence_living")
    noon.clock.advance(2.0)

    outdoor = noon.weather.outdoor_lux
    living = noon.room("living")
    assert outdoor > 10_000.0
    # Daylight, attenuated by the window, and nothing else -- no light is on.
    assert state(noon_node, "illuminance") == pytest.approx(
        outdoor * living.window_factor, rel=1e-3
    )
    # Comfortably past the 300 lx the hub will later use as its daylight test,
    # which is what makes `daylight_no_lights` a meaningful scenario.
    assert state(noon_node, "illuminance") > 300.0


def test_illuminance_includes_a_light_that_is_actually_on() -> None:
    """A lit lamp raises the reading; a lamp with no supply does not.

    The room model reads the load's *electrical* state, so a latching relay
    holding its contact through an outage contributes no light -- because no
    current is flowing through the lamp.
    """
    world = build_world(at=datetime(2025, 6, 1, 0, 0, tzinfo=IST))
    node = build_node(world, "presence_living")
    world.clock.advance(2.0)
    assert state(node, "illuminance") == 0.0

    world.set_load("light_living", True)
    world.clock.advance(2.0)
    assert state(node, "illuminance") == pytest.approx(
        world.load("light_living").lux, rel=1e-6
    )

    world.power_outage()
    world.clock.advance(2.0)
    assert state(node, "illuminance") == 0.0


def test_illuminance_unavailable_when_saturated() -> None:
    """A saturated BH1750 is at the top of its scale, not measuring the room."""
    world = build_world(
        at=datetime(2025, 6, 1, 12, 0, tzinfo=IST),
        rooms={"living": {"window_factor": 1.0}},
        weather={"cloud_cover": 0.0},
    )
    node = build_node(world, "presence_living")
    world.clock.advance(2.0)

    assert world.room("living").illuminance > BH1750_MAX_LX
    assert state(node, "illuminance") is UNAVAILABLE


def test_temperature_and_humidity_report_the_room() -> None:
    world = build_world()
    node = build_node(world, "presence_bed1")
    world.clock.advance(2.0)
    room = world.room("bed1")

    assert state(node, "temperature") == pytest.approx(room.temperature, abs=0.01)
    assert state(node, "humidity") == pytest.approx(room.humidity, abs=0.1)


def test_readings_go_unavailable_with_no_supply() -> None:
    """A node with no power reports nothing at all, not its last reading."""
    world = build_world()
    node = build_node(world, "presence_bed1")
    put_person(world, "amma", "bed1", distance_cm=200.0)
    world.clock.advance(10.0)
    assert state(node, "mmwave_presence") is True

    node.power_loss()
    world.clock.advance(10.0)
    for object_id in PRESENCE_ENTITIES:
        assert state(node, object_id) is UNAVAILABLE, object_id

    # And it comes back by itself when the supply does.
    node.power_restore()
    world.clock.advance(2.0)
    assert state(node, "mmwave_presence") is True


# ===========================================================================
# IR: an open-loop link that fails silently
# ===========================================================================


def test_blocked_ir_changes_nothing() -> None:
    """A blocked blaster changes nothing and reports no error.

    That silence is the specification.  An IR blaster gets no acknowledgement
    from an air conditioner -- ever -- so a device that raised, or returned
    ``False``, would be handing the hub a signal the real hardware cannot
    produce.  Phase 3's power-feedback retry loop exists precisely because this
    is the only failure signature available: the AC's wattage did not change.
    """
    world = build_world()
    node = build_node(world, "presence_bed1")
    unit = world.ac("ac_bed1")
    unit.block_ir(True)

    before = (unit.power, unit.mode, unit.setpoint_c, unit.fan)
    first, second = coolix_words(power=True, mode="cool", setpoint=23)

    # No exception, and nothing handed back that could be mistaken for an ack.
    assert (
        node.api.execute_service(
            "send_ir_coolix", code_first=first, code_second=second
        )
        is None
    )

    assert (unit.power, unit.mode, unit.setpoint_c, unit.fan) == before
    assert unit.ir_commands_received == 0
    assert unit.ir_commands_dropped == 1
    assert unit.last_command is None
    # The only observable a hub gets: the AC is still drawing nothing.
    assert world.load("ac_bed1").power_w == 0.0
    # Receiving is a different direction; the node did not receive anything.
    assert state(node, "ir_last_received") is UNAVAILABLE

    # The node did transmit, and says so on the event log -- which is how a
    # failing scenario gets read back as a story rather than a silence.
    sent = world.events_of("ir.sent")
    assert len(sent) == 1
    assert sent[0].fields["ac"] == "ac_bed1"
    assert len(world.events_of("ac.ir_dropped")) == 1
    assert world.events_of("ac.ir_received") == []


def test_ir_reaches_the_ac_with_a_clear_line_of_sight() -> None:
    """The same command, unobstructed, lands -- and the AC's power says so."""
    world = build_world()
    node = build_node(world, "presence_bed1")
    unit = world.ac("ac_bed1")
    world.room("bed1").pin_temperature(30.0)

    node.send_ir_coolix(*coolix_words(power=True, mode="cool", setpoint=23))

    assert unit.power is True
    assert unit.mode == "cool"
    assert unit.setpoint_c == pytest.approx(23.0)
    assert unit.ir_commands_received == 1
    assert unit.ir_commands_dropped == 0

    world.clock.advance(5.0)
    assert world.load("ac_bed1").power_w > 0.0

    node.send_ir_coolix(*coolix_words(power=False))
    world.clock.advance(5.0)
    assert unit.power is False
    assert world.load("ac_bed1").power_w == 0.0


def test_send_ir_is_silent_with_no_ac_in_the_room() -> None:
    """A blaster does not know whether anything is listening."""
    world = build_world()
    node = build_node(world, "presence_living")
    assert world.ac_in("living") is None

    assert node.send_ir_coolix(*coolix_words(power=True)) is None
    sent = world.events_of("ir.sent")
    assert len(sent) == 1
    assert sent[0].fields["ac"] is None


def test_ir_last_received_reports_only_frames_the_node_received() -> None:
    """Transmitting is not receiving.

    ``ir_last_received`` is the receiver's output -- what an installer points a
    handset at the node to learn.  Echoing the node's own transmissions into it
    would let a hub read back its own command and mistake it for confirmation
    that the AC heard it.
    """
    world = build_world()
    node = build_node(world, "presence_bed1")

    node.send_ir_coolix(*coolix_words(power=True))
    assert state(node, "ir_last_received") is UNAVAILABLE

    # The exact string the firmware's on_coolix lambda builds:
    # snprintf(..., "coolix:0x%06X,0x%06X", x.first, x.second).
    node.receive_coolix(0xB2BFC0, 0xB2BFC0)
    assert state(node, "ir_last_received") == "coolix:0xB2BFC0,0xB2BFC0"
    assert len(world.events_of("ir.received")) == 1


def test_coolix_words_are_what_crosses_the_api() -> None:
    """The API carries two opaque integers, and they round-trip.

    The firmware exposes ``send_ir_coolix(code_first: int, code_second: int)``
    and nothing else -- an ESPHome action takes bool/int/float/string only, and
    the node parses none of it.  A hub rule written against a readable payload
    would have nothing it could send to real hardware, so the simulator's API
    surface is the integer pair too.
    """
    first, second = coolix_words(power=True, mode="cool", setpoint=24)
    # A normal Coolix frame repeats the word, which is why the firmware's
    # comment says callers usually pass the same value twice.
    assert first == second
    assert 0 <= first <= 0xFFFFFF
    assert coolix_payload(first, second) == f"coolix:0x{first:06X},0x{first:06X}"
    assert coolix_command(first, second) == {
        "power": True,
        "mode": "cool",
        "setpoint": 24.0,
    }
    # Different settings are different words, or the link would be untestable.
    assert coolix_words(power=False) != coolix_words(power=True)


def test_ir_codec_round_trips() -> None:
    """The readable code format is a simulator convenience, and reversible.

    It exists so a failing scenario reads as ``power=on;mode=cool;setpoint=24``
    rather than as two hex words.  It never reaches an entity or an API action:
    the harness converts it to a Coolix word pair at the point of transmission
    and ``ir_last_received`` publishes only the hex form.
    """
    assert decode_ir_code(encode_ir_code(power=True, mode="dry", setpoint=25)) == {
        "power": True,
        "mode": "dry",
        "setpoint": 25.0,
    }
    assert decode_ir_code("off") == {"power": False}
    assert decode_ir_code("cool 23") == {"mode": "cool", "setpoint": 23.0}
    assert decode_ir_code("power=on,fan=high") == {"power": True, "fan": "high"}
    # An unrecognised frame decodes to nothing rather than to a guess -- exactly
    # what an AC does with a frame meant for a television.
    assert decode_ir_code("0xB2BF40") == {}


def test_unknown_frame_leaves_the_ac_alone() -> None:
    """A frame the unit does not understand changes none of its settings.

    The node shifts out whatever two words it was handed and has no opinion
    about them -- it cannot tell a valid command from a captured frame meant
    for a television.  Deciding the payload means nothing is the air
    conditioner's job, and it does it by changing nothing.
    """
    world = build_world()
    node = build_node(world, "presence_bed1")
    unit = world.ac("ac_bed1")
    before = (unit.power, unit.mode, unit.setpoint_c)

    node.send_ir_coolix(0x000000, 0x000000)

    assert (unit.power, unit.mode, unit.setpoint_c) == before
    # It was received -- the link was clear -- it just meant nothing.
    assert unit.ir_commands_received == 1
    assert unit.ir_commands_dropped == 0


# ===========================================================================
# Configuration
# ===========================================================================


def test_node_refuses_a_room_that_does_not_exist() -> None:
    world = build_world()
    with pytest.raises(KeyError):
        build_node(
            world, "presence_bed1", config=node_config(world, "presence_bed1", room="attic")
        )


def test_node_refuses_to_be_built_without_a_room() -> None:
    world = build_world()
    config = node_config(world, "presence_bed1")
    config.pop("room")
    with pytest.raises(ValueError, match="must state its room"):
        build_node(world, "presence_bed1", config=config)


def test_tick_period_follows_the_world() -> None:
    """A node sampling every second in a 300 s world buys nothing but events."""
    world = build_world(tick=300.0)
    node = build_node(world, "presence_bed1")
    assert node.tick_period == pytest.approx(300.0)
