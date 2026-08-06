"""House configuration: inheritance, deep merge, and every validation branch.

``sim/world/house.py`` is the only place in the simulator where a *typo* can
become a passing test.  A scenario that names ``rooms.bed11.temperature`` fails
loudly at preflight, but a house file that puts a load in a room that does not
exist, or wires a geyser onto a latching relay, produces a house that builds and
then quietly means something other than what the author wrote.  So the interesting
tests here are all negative: each one asserts that a specific wrong house is
*rejected*, and names the problem it is rejected for.

The second half of the file guards a duplication the module makes on purpose.
``KNOWN_DEVICE_TYPES``, ``_FAIL_OPEN_KINDS`` and friends are plain-string mirrors
of enums in ``sim.devices``, held separately so that validating a house never
drags the device layer into the import graph.  A mirror with nothing checking it
is a divergence waiting to happen -- and the divergence would be silent, because
each side passes its own tests.  These tests are that check.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from sim.devices import DEVICE_TYPES
from sim.devices.base import (
    DEFAULT_OFF_LOADS,
    FAIL_OPEN_LOADS,
    RelayKind,
    RestoreMode,
)
from sim.world.house import (
    HOUSES_DIR,
    KNOWN_DEVICE_TYPES,
    PARTITION_KINDS,
    HouseConfigError,
    _DEFAULT_OFF_KINDS,
    _FAIL_OPEN_KINDS,
    _RELAY_KINDS,
    _RESTORE_MODES,
    check_house,
    deep_merge,
    house_names,
    house_path,
    load_alias_map,
    load_house,
    load_house_file,
    validate_house,
)
from sim.world.occupancy import PartitionKind


def _house(**overrides: Any) -> Dict[str, Any]:
    """A minimal but *valid* house, so a test can break exactly one thing."""
    config: Dict[str, Any] = {
        "name": "unit",
        "rooms": {
            "living": {"adjacent": {"kitchen": "open"}},
            "kitchen": {"adjacent": {"living": "open"}},
        },
        "loads": {"light_living": {"room": "living", "kind": "light", "rated_w": 20.0}},
        "devices": {
            "sw": {
                "type": "switch4",
                "room": "living",
                "channels": [
                    {
                        "relay": 1,
                        "load": "light_living",
                        "load_kind": "light",
                        "relay_kind": "latching",
                        "restore_mode": "sense_actual",
                    }
                ],
            }
        },
        "people": {"amma": {"room": "living"}},
        "ac_units": {},
    }
    config.update(overrides)
    return config


def _problems(config: Dict[str, Any]) -> List[str]:
    return validate_house(config)


def _one_problem(config: Dict[str, Any], fragment: str) -> None:
    found = _problems(config)
    assert found, f"expected a problem mentioning {fragment!r}, house validated clean"
    assert any(fragment in problem for problem in found), found


# --------------------------------------------------------------------- merging


def test_deep_merge_merges_mappings_key_by_key() -> None:
    merged = deep_merge({"a": {"x": 1, "y": 2}}, {"a": {"y": 3}})
    assert merged == {"a": {"x": 1, "y": 3}}


def test_deep_merge_replaces_lists_wholesale() -> None:
    """``bleed_rooms: []`` has to be able to mean *no* bleed rooms.

    An element-wise list merge would make an override incapable of removing an
    inherited entry, and the commissioning fault a bleed room represents is
    exactly the thing a scenario needs to be able to switch off.
    """
    merged = deep_merge({"bleed_rooms": ["bed2"]}, {"bleed_rooms": []})
    assert merged["bleed_rooms"] == []


def test_deep_merge_does_not_mutate_either_argument() -> None:
    base = {"rooms": {"living": {"temperature": 28.0}}}
    override = {"rooms": {"living": {"temperature": 31.0}}}
    deep_merge(base, override)
    assert base["rooms"]["living"]["temperature"] == 28.0
    assert override["rooms"]["living"]["temperature"] == 31.0


# --------------------------------------------------------------------- loading


def test_every_shipped_house_loads_and_validates() -> None:
    for name in house_names():
        config = load_house(name)
        assert config["name"]
        assert validate_house(config) == []


def test_unknown_house_names_the_ones_that_exist() -> None:
    with pytest.raises(HouseConfigError) as excinfo:
        house_path("no_such_house")
    assert "default" in str(excinfo.value)


def test_extends_inherits_the_parent_and_states_only_differences() -> None:
    default = load_house("default")
    vacant = load_house("vacant")
    assert set(vacant["rooms"]) == set(default["rooms"])
    assert vacant["rooms"]["living"]["humidity"] == 58.0
    assert vacant["weather"]["humidity_min"] == 85.0


def test_circular_inheritance_is_caught(tmp_path: Path) -> None:
    """Two houses extending each other must fail rather than recurse forever."""
    (HOUSES_DIR / "_cycle_a.yaml").write_text("extends: _cycle_b\nname: a\n")
    (HOUSES_DIR / "_cycle_b.yaml").write_text("extends: _cycle_a\nname: b\n")
    try:
        with pytest.raises(HouseConfigError) as excinfo:
            load_house_file(HOUSES_DIR / "_cycle_a.yaml")
        assert "circular" in str(excinfo.value)
    finally:
        (HOUSES_DIR / "_cycle_a.yaml").unlink(missing_ok=True)
        (HOUSES_DIR / "_cycle_b.yaml").unlink(missing_ok=True)


def test_an_empty_house_file_reads_as_an_empty_mapping(tmp_path: Path) -> None:
    path = tmp_path / "empty.yaml"
    path.write_text("")
    assert load_house_file(path) == {}


def test_a_house_file_that_is_not_a_mapping_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "list.yaml"
    path.write_text("- one\n- two\n")
    with pytest.raises(HouseConfigError) as excinfo:
        load_house_file(path)
    assert "mapping" in str(excinfo.value)


def test_yaml_boolean_keys_are_mapped_back_to_words(tmp_path: Path) -> None:
    """YAML 1.1 turns a bare ``on:`` key into ``True``.

    Which would make ``on: true`` on a load arrive as ``{True: True}`` and the
    load would silently never be energised at start-up.  Demanding every house
    file quote the word is worse than mapping it back here.
    """
    path = tmp_path / "boolkeys.yaml"
    path.write_text("loads:\n  fridge:\n    room: kitchen\n    on: true\n")
    loaded = load_house_file(path)
    assert loaded["loads"]["fridge"]["on"] is True


def test_check_house_raises_listing_every_problem_at_once() -> None:
    config = _house()
    config["loads"]["light_living"]["room"] = "nowhere"
    config["people"]["amma"]["room"] = "elsewhere"
    with pytest.raises(HouseConfigError) as excinfo:
        check_house(config)
    message = str(excinfo.value)
    assert "nowhere" in message and "elsewhere" in message


def test_load_house_can_skip_validation_for_a_deliberately_broken_house(
    tmp_path: Path,
) -> None:
    path = HOUSES_DIR / "_broken_unit.yaml"
    path.write_text(yaml.safe_dump({"rooms": {"a": {}}, "loads": {"x": {"room": "b"}}}))
    try:
        assert load_house("_broken_unit", validate=False)["loads"]["x"]["room"] == "b"
        with pytest.raises(HouseConfigError):
            load_house("_broken_unit")
    finally:
        path.unlink(missing_ok=True)


# ------------------------------------------------------------------ structure


def test_a_house_with_no_rooms_is_rejected_before_anything_else() -> None:
    assert validate_house({"rooms": {}}) == ["'rooms' must be a non-empty mapping"]


def test_loads_written_as_a_list_instead_of_a_mapping_is_rejected() -> None:
    """``loads:`` is keyed by load name, and a list has no names in it.

    An empty list still reads as "no loads", which is a reasonable thing for a
    house file to say; a list with entries in it is somebody who wrote YAML
    sequence syntax by habit, and every one of those entries would be silently
    unreachable.
    """
    assert validate_house({"rooms": {"a": {}}, "loads": [{"light": {}}]}) == [
        "'loads' must be a mapping"
    ]


@pytest.mark.parametrize(
    "key, fragment",
    [
        ("devices", "'devices' must be a mapping"),
        ("people", "'people' must be a mapping"),
        ("ac_units", "'ac_units' must be a mapping"),
    ],
)
def test_top_level_sections_written_as_lists_are_rejected(
    key: str, fragment: str
) -> None:
    config = _house()
    config[key] = [{"one": {}}]
    _one_problem(config, fragment)


# ---------------------------------------------------------------------- rooms


def test_a_room_that_is_not_a_mapping_is_rejected() -> None:
    config = _house()
    config["rooms"]["living"] = "warm"
    _one_problem(config, "must be a mapping")


def test_adjacency_that_is_not_a_mapping_is_rejected() -> None:
    config = _house()
    config["rooms"]["living"]["adjacent"] = ["kitchen"]
    _one_problem(config, "'adjacent' must be a mapping")


def test_a_room_adjacent_to_itself_is_rejected() -> None:
    config = _house()
    config["rooms"]["living"]["adjacent"]["living"] = "open"
    _one_problem(config, "adjacent to itself")


def test_adjacency_to_an_unknown_room_is_rejected() -> None:
    config = _house()
    config["rooms"]["living"]["adjacent"]["attic"] = "thin"
    _one_problem(config, "unknown room 'attic'")


def test_an_unknown_partition_kind_lists_the_valid_ones() -> None:
    config = _house()
    config["rooms"]["living"]["adjacent"]["kitchen"] = "glass"
    _one_problem(config, "is not one of")


def test_a_one_sided_adjacency_is_rejected() -> None:
    """A wall has two sides and a house file has to say so from both.

    A one-sided declaration means radar bleeds one way and not the other, which
    is not a property any partition has -- and it would make the bleed-through
    scenario depend on which node the assertion happened to point at.
    """
    config = _house()
    del config["rooms"]["kitchen"]["adjacent"]["living"]
    _one_problem(config, "not declared back")


def test_a_disagreeing_adjacency_is_rejected() -> None:
    config = _house()
    config["rooms"]["kitchen"]["adjacent"]["living"] = "solid"
    _one_problem(config, "but")


# ---------------------------------------------------------------------- loads


def test_a_load_that_is_not_a_mapping_is_rejected() -> None:
    config = _house()
    config["loads"]["light_living"] = 20
    _one_problem(config, "must be a mapping")


def test_a_load_with_no_room_is_rejected() -> None:
    config = _house()
    del config["loads"]["light_living"]["room"]
    _one_problem(config, "names no room")


def test_a_load_in_an_unknown_room_is_rejected() -> None:
    config = _house()
    config["loads"]["light_living"]["room"] = "garage"
    _one_problem(config, "unknown room 'garage'")


def test_a_non_numeric_wattage_is_rejected() -> None:
    config = _house()
    config["loads"]["light_living"]["rated_w"] = "twenty"
    _one_problem(config, "rated_w must be a number")


# ------------------------------------------------------------------ ac units


def test_an_ac_unit_in_an_unknown_room_is_rejected() -> None:
    config = _house()
    config["loads"]["ac"] = {"room": "living", "kind": "ac"}
    config["ac_units"]["ac"] = {"room": "attic", "load": "ac"}
    _one_problem(config, "ac unit 'ac' is in unknown room")


def test_an_ac_unit_driving_an_unknown_load_is_rejected() -> None:
    config = _house()
    config["ac_units"]["ac"] = {"room": "living", "load": "ac_missing"}
    _one_problem(config, "drives unknown load")


def test_an_ac_unit_whose_load_is_in_another_room_is_rejected() -> None:
    """The compressor cools the room its indoor unit is in, and nowhere else.

    If the two disagree the thermal model cools one room while the meter bills
    another, and every AC scenario silently measures the wrong room.
    """
    config = _house()
    config["loads"]["ac"] = {"room": "kitchen", "kind": "ac"}
    config["ac_units"]["ac"] = {"room": "living", "load": "ac"}
    _one_problem(config, "but its load")


# --------------------------------------------------------------------- people


def test_a_person_starting_in_an_unknown_room_is_rejected() -> None:
    config = _house()
    config["people"]["amma"]["room"] = "veranda"
    _one_problem(config, "unknown room 'veranda'")


def test_a_person_outside_the_house_is_fine() -> None:
    config = _house()
    config["people"]["amma"]["room"] = None
    assert _problems(config) == []


# -------------------------------------------------------------------- devices


def test_a_device_that_is_not_a_mapping_is_rejected() -> None:
    config = _house()
    config["devices"]["sw"] = "switch4"
    _one_problem(config, "must be a mapping")


def test_an_unknown_device_type_lists_the_known_ones() -> None:
    config = _house()
    config["devices"]["sw"]["type"] = "thermostat"
    _one_problem(config, "known types are")


def test_a_device_in_an_unknown_room_is_rejected() -> None:
    config = _house()
    config["devices"]["sw"]["room"] = "cellar"
    _one_problem(config, "device 'sw' is in unknown room")


@pytest.mark.parametrize("key", ["load", "pump_load"])
def test_a_device_naming_a_load_that_does_not_exist_is_rejected(key: str) -> None:
    config = _house()
    config["devices"]["sw"][key] = "borewell"
    _one_problem(config, f"{key} 'borewell' is not a known load")


def test_a_bleed_room_that_does_not_exist_is_rejected() -> None:
    config = _house()
    config["devices"]["sw"]["bleed_rooms"] = ["bed9"]
    _one_problem(config, "does not exist")


def test_a_bleed_room_behind_a_solid_wall_is_rejected() -> None:
    """Radar bleeds through thin partitions only, and only deterministically.

    Declaring a bleed room behind concrete would let a scenario "prove" a
    commissioning fault that the physics refuses to produce, so the config is
    where it has to be caught.
    """
    config = _house()
    config["rooms"]["living"]["adjacent"]["kitchen"] = "solid"
    config["rooms"]["kitchen"]["adjacent"]["living"] = "solid"
    config["devices"]["sw"]["bleed_rooms"] = ["kitchen"]
    _one_problem(config, "radar only bleeds through 'thin'")


def test_a_bleed_room_through_a_thin_partition_is_accepted() -> None:
    config = _house()
    config["rooms"]["living"]["adjacent"]["kitchen"] = "thin"
    config["rooms"]["kitchen"]["adjacent"]["living"] = "thin"
    config["devices"]["sw"]["bleed_rooms"] = ["kitchen"]
    assert _problems(config) == []


# ------------------------------------------------------------------- channels


def test_channels_must_be_a_list() -> None:
    config = _house()
    config["devices"]["sw"]["channels"] = {"relay": 1}
    _one_problem(config, "'channels' must be a list")


def test_a_channel_that_is_not_a_mapping_is_rejected() -> None:
    config = _house()
    config["devices"]["sw"]["channels"] = ["relay1"]
    _one_problem(config, "each channel must be a mapping")


def test_a_relay_configured_twice_is_rejected() -> None:
    config = _house()
    config["devices"]["sw"]["channels"].append(
        {"relay": 1, "load": "light_living", "load_kind": "light"}
    )
    _one_problem(config, "configured twice")


def test_a_channel_with_no_load_is_rejected() -> None:
    config = _house()
    del config["devices"]["sw"]["channels"][0]["load"]
    _one_problem(config, "no load named")


def test_a_channel_driving_a_load_that_does_not_exist_is_rejected() -> None:
    config = _house()
    config["devices"]["sw"]["channels"][0]["load"] = "light_attic"
    _one_problem(config, "does not exist")


def test_an_invalid_relay_kind_is_rejected() -> None:
    config = _house()
    config["devices"]["sw"]["channels"][0]["relay_kind"] = "solid_state"
    _one_problem(config, "relay_kind 'solid_state' invalid")


def test_an_invalid_restore_mode_is_rejected() -> None:
    config = _house()
    config["devices"]["sw"]["channels"][0]["restore_mode"] = "restore_maybe"
    _one_problem(config, "restore_mode 'restore_maybe' invalid")


def _geyser_house(**channel: Any) -> Dict[str, Any]:
    config = _house()
    config["loads"]["geyser"] = {"room": "living", "kind": "geyser", "rated_w": 3000.0}
    entry = {"relay": 2, "load": "geyser", "load_kind": "geyser"}
    entry.update(channel)
    config["devices"]["sw"]["channels"].append(entry)
    return config


def test_a_geyser_on_a_latching_relay_is_rejected_by_the_house_file() -> None:
    """Caught here as well as in ``RelayChannel``, and deliberately so.

    ``RelayChannel`` raises at construction, deep inside device building, with a
    traceback nobody reads as "line 41 of your house file". Catching it during
    validation means the person who wrote the wrong line is told which line.
    """
    _one_problem(
        _geyser_house(relay_kind="latching", restore_mode="always_off"),
        "must be on a non_latching",
    )


def test_a_geyser_that_restores_state_is_rejected() -> None:
    _one_problem(
        _geyser_house(restore_mode="restore_last"),
        "there is no override for a load that can injure or ignite",
    )


def test_a_geyser_may_never_claim_an_override() -> None:
    _one_problem(
        _geyser_house(allow_restore_on_power="the customer likes hot water"),
        "may never set allow_restore_on_power",
    )


def test_a_pooja_lamp_that_resumes_must_state_why() -> None:
    config = _house()
    config["loads"]["pooja_lamp"] = {"room": "living", "kind": "pooja_lamp"}
    config["devices"]["sw"]["channels"].append(
        {
            "relay": 3,
            "load": "pooja_lamp",
            "load_kind": "pooja_lamp",
            "relay_kind": "latching",
            "restore_mode": "sense_actual",
        }
    )
    _one_problem(config, "must state why in allow_restore_on_power")


def test_a_pooja_lamp_with_a_stated_reason_is_accepted() -> None:
    config = _house()
    config["loads"]["pooja_lamp"] = {"room": "living", "kind": "pooja_lamp"}
    config["devices"]["sw"]["channels"].append(
        {
            "relay": 3,
            "load": "pooja_lamp",
            "load_kind": "pooja_lamp",
            "relay_kind": "latching",
            "restore_mode": "sense_actual",
            "allow_restore_on_power": "the lamp is always lit; it must return",
        }
    )
    assert _problems(config) == []


# -------------------------------------------------------------------- aliases


def test_alias_map_points_a_load_name_at_the_channel_that_switches_it() -> None:
    assert load_alias_map(_house())["light_living"] == ("sw", "relay1")


def test_alias_map_maps_a_pump_load_to_the_utility_nodes_pump_switch() -> None:
    config = _house()
    config["loads"]["pump"] = {"room": "living", "kind": "pump"}
    config["devices"]["util"] = {"type": "utility", "pump_load": "pump"}
    assert load_alias_map(config)["pump"] == ("util", "pump")


def test_an_explicit_alias_block_overrides_the_derived_map() -> None:
    config = _house()
    config["aliases"] = {"light_living": "sw.relay4"}
    assert load_alias_map(config)["light_living"] == ("sw", "relay4")


def test_an_alias_with_no_entity_part_is_ignored() -> None:
    config = _house()
    config["aliases"] = {"light_living": "sw"}
    assert load_alias_map(config)["light_living"] == ("sw", "relay1")


def test_a_load_nothing_switches_has_no_alias() -> None:
    config = _house()
    config["loads"]["fridge"] = {"room": "kitchen", "kind": "socket"}
    assert "fridge" not in load_alias_map(config)


# ------------------------------------------------------- the deliberate mirrors


def test_known_device_types_mirrors_the_device_registry() -> None:
    assert KNOWN_DEVICE_TYPES == frozenset(DEVICE_TYPES)


def test_fail_open_kinds_mirror_the_device_layers_fail_open_loads() -> None:
    assert _FAIL_OPEN_KINDS == frozenset(kind.value for kind in FAIL_OPEN_LOADS)


def test_default_off_kinds_mirror_the_device_layers_default_off_loads() -> None:
    assert _DEFAULT_OFF_KINDS == frozenset(kind.value for kind in DEFAULT_OFF_LOADS)


def test_partition_kinds_mirror_the_occupancy_enum() -> None:
    assert PARTITION_KINDS == frozenset(kind.value for kind in PartitionKind)


def test_relay_kinds_and_restore_modes_mirror_their_enums() -> None:
    assert _RELAY_KINDS == frozenset(kind.value for kind in RelayKind)
    assert _RESTORE_MODES == frozenset(mode.value for mode in RestoreMode)
