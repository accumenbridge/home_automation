"""Tests for :mod:`sim.harness` and :mod:`sim.runner`.

The harness is the thing every other test in this repository is eventually
expressed through, so the bar here is different: it is not enough that a
scenario passes, it has to be impossible for a *broken* scenario to pass
quietly.  Most of the file is therefore about rejection --

* a scenario missing a ``because`` must fail to load, not run and pass;
* a misspelled action name must name the valid ones, at load time;
* an ambiguous bare entity id must name its candidates rather than picking one;
* an assertion whose predicate means nothing about its subject must be refused,
  because a predicate that is silently ignored is an assertion that cannot fail.

The positive tests then check the other half: that each assertion form really
does detect the thing it claims to, which is done by asserting the *negation*
and watching it fail.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from sim.clock import DEFAULT_START
from sim.controller import CapturedAlert, NullController
from sim.harness import (
    ACTIONS,
    METRICS,
    AssertionSpec,
    EntityResolutionError,
    Harness,
    Scenario,
    ScenarioLoadError,
    Status,
    discover_scenarios,
    load_scenario,
    load_scenario_mapping,
    parse_duration,
    run_scenario,
)
from sim.runner import exit_code_for, main, require_all_enabled, run

BECAUSE = "a reason, because every assertion needs one"


# --------------------------------------------------------------------- helpers


def scenario_mapping(**overrides: Any) -> Dict[str, Any]:
    """A minimal valid scenario, so a test can break exactly one thing."""
    base: Dict[str, Any] = {
        "name": "unit",
        "description": "inline scenario built by the test suite",
        "house": "default",
        "start": "2025-06-01 12:00",
        "tick": 1,
        "seed": 0,
        "timeline": [],
        "assertions": [
            {"at": "12:01", "world": "grid.mains_present", "state": True,
             "because": BECAUSE}
        ],
    }
    base.update(overrides)
    return base


def load(**overrides: Any) -> Scenario:
    return load_scenario_mapping(scenario_mapping(**overrides))


def run_inline(**overrides: Any):
    return run_scenario(load(**overrides))


def build_harness(**overrides: Any) -> Harness:
    return Harness(load(**overrides))


def write_scenario(directory: Path, name: str, mapping: Dict[str, Any]) -> Path:
    mapping = dict(mapping)
    mapping["name"] = name
    path = directory / f"{name}.yaml"
    path.write_text(yaml.safe_dump(mapping), encoding="utf-8")
    return path


# ------------------------------------------------------------ schema: rejection


def test_missing_because_is_a_load_error_naming_the_assertion() -> None:
    """An assertion with no stated reason is not a specification."""
    mapping = scenario_mapping(
        assertions=[{"at": "12:01", "world": "grid.mains_present", "state": True}]
    )
    with pytest.raises(ScenarioLoadError) as excinfo:
        load_scenario_mapping(mapping)
    message = str(excinfo.value)
    assert "because" in message
    assert "assertions[0]" in message


def test_blank_because_is_rejected_too() -> None:
    mapping = scenario_mapping(
        assertions=[
            {"at": "12:01", "world": "grid.mains_present", "state": True, "because": "   "}
        ]
    )
    with pytest.raises(ScenarioLoadError, match="because"):
        load_scenario_mapping(mapping)


def test_unknown_top_level_key_is_rejected() -> None:
    with pytest.raises(ScenarioLoadError, match="unknown key"):
        load_scenario_mapping(scenario_mapping(untill="oops"))


def test_unknown_action_lists_the_valid_ones() -> None:
    """A typo in an action name is a load error, not a mid-run surprise."""
    mapping = scenario_mapping(
        timeline=[{"at": "12:00", "action": "switch.turn_up", "target": "geyser"}]
    )
    with pytest.raises(ScenarioLoadError) as excinfo:
        load_scenario_mapping(mapping)
    message = str(excinfo.value)
    assert "switch.turn_up" in message
    assert "switch.turn_on" in message


def test_unknown_action_parameter_is_rejected_with_the_accepted_names() -> None:
    mapping = scenario_mapping(
        timeline=[{"at": "12:00", "action": "switch.turn_on", "targett": "geyser"}]
    )
    with pytest.raises(ScenarioLoadError) as excinfo:
        load_scenario_mapping(mapping)
    assert "targett" in str(excinfo.value)
    assert "'target'" in str(excinfo.value)


def test_missing_required_action_parameter_is_rejected() -> None:
    mapping = scenario_mapping(timeline=[{"at": "12:00", "action": "switch.turn_on"}])
    with pytest.raises(ScenarioLoadError, match="missing required parameter"):
        load_scenario_mapping(mapping)


def test_open_ended_action_accepts_arbitrary_command_keys() -> None:
    """``device.entity_command`` takes ``**command``, so it must not be policed."""
    scenario = load(
        timeline=[
            {
                "at": "12:00",
                "action": "device.entity_command",
                "device": "db",
                "entity": "relay1",
                "state": True,
            }
        ]
    )
    assert scenario.timeline[0].params["state"] is True


def test_scenario_with_no_assertions_is_rejected() -> None:
    with pytest.raises(ScenarioLoadError, match="no assertions"):
        load_scenario_mapping(scenario_mapping(assertions=[]))


def test_name_must_match_the_file_stem() -> None:
    with pytest.raises(ScenarioLoadError, match="does not match the file stem"):
        load_scenario_mapping(scenario_mapping(name="something_else"), name="unit")


def test_unknown_house_is_rejected() -> None:
    with pytest.raises(ScenarioLoadError, match="unknown house"):
        load_scenario_mapping(scenario_mapping(house="palace"))


def test_unknown_requirement_is_rejected() -> None:
    with pytest.raises(ScenarioLoadError, match="unknown requirement"):
        load_scenario_mapping(scenario_mapping(requires=["telepathy"]))


def test_bad_time_expression_is_rejected_at_load() -> None:
    mapping = scenario_mapping(
        timeline=[{"at": "half past six", "action": "power.outage"}]
    )
    with pytest.raises(ScenarioLoadError, match="bad 'at'"):
        load_scenario_mapping(mapping)


@pytest.mark.parametrize(
    "assertion, expected",
    [
        ({"at": "12:01", "because": BECAUSE, "state": "on"}, "exactly one of"),
        (
            {
                "at": "12:01",
                "because": BECAUSE,
                "entity": "geyser",
                "world": "grid.voltage",
                "state": "on",
            },
            "exactly one of",
        ),
        ({"at": "12:01", "because": BECAUSE, "entity": "geyser"}, "nothing about it"),
        (
            {"at": "12:01", "because": BECAUSE, "entity": "geyser", "count": 1},
            "mean nothing about",
        ),
        (
            {"at": "12:01", "because": BECAUSE, "event": "relay.changed", "state": "on"},
            "mean nothing about",
        ),
        (
            {"at": "12:01", "because": BECAUSE, "entity": "geyser", "approx": 1.0},
            "needs a 'tol'",
        ),
        (
            {"at": "12:01", "because": BECAUSE, "entity": "geyser", "state": "on",
             "tol": 0.1},
            "only means something with 'approx'",
        ),
        (
            {"at": "12:01", "because": BECAUSE, "entity": "geyser", "state": "on",
             "where": {"load": "geyser"}},
            "'where' filters event fields",
        ),
        (
            {"at": "12:01", "because": BECAUSE, "entity": "geyser", "stat": "on"},
            "unknown key",
        ),
        (
            {"at": "12:01", "because": BECAUSE, "metric": "wobble:fridge", "min": 1},
            "unknown metric",
        ),
        (
            {"at": "12:01", "because": BECAUSE, "metric": "energy_kwh", "min": 1},
            "must be",
        ),
    ],
)
def test_malformed_assertions_are_rejected(assertion: Dict[str, Any], expected: str) -> None:
    with pytest.raises(ScenarioLoadError, match=expected):
        load_scenario_mapping(scenario_mapping(assertions=[assertion]))


def test_metric_naming_a_load_that_does_not_exist_fails_before_the_clock_moves() -> None:
    """Preflight resolves every subject against the built world, up front."""
    scenario = load(
        assertions=[
            {"at": "12:01", "metric": "energy_kwh:no_such_load", "min": 0.0,
             "because": BECAUSE}
        ]
    )
    harness = Harness(scenario)
    try:
        with pytest.raises(ScenarioLoadError, match="no_such_load"):
            harness.preflight()
    finally:
        harness.close()


def test_world_path_typo_fails_preflight_rather_than_mid_run() -> None:
    scenario = load(
        assertions=[
            {"at": "12:01", "world": "rooms.bed9.temperature", "min": 0.0,
             "because": BECAUSE}
        ]
    )
    harness = Harness(scenario)
    try:
        with pytest.raises(ScenarioLoadError, match="bed9"):
            harness.preflight()
    finally:
        harness.close()


# ------------------------------------------------------------ entity resolution


@pytest.fixture()
def harness() -> Harness:
    built = build_harness()
    yield built
    built.close()


def test_alias_resolves_a_load_name_to_the_channel_that_switches_it(
    harness: Harness,
) -> None:
    device, entity = harness.resolve_entity("geyser")
    assert device.name == "db"
    assert entity.object_id == "relay1"


def test_pump_alias_comes_from_the_utility_node_pump_load(harness: Harness) -> None:
    device, entity = harness.resolve_entity("pump")
    assert (device.name, entity.object_id) == ("utility", "pump")


def test_device_dot_entity_resolves(harness: Harness) -> None:
    device, entity = harness.resolve_entity("sw_bed1.relay2")
    assert (device.name, entity.object_id) == ("sw_bed1", "relay2")


def test_bare_object_id_resolves_when_only_one_device_has_it(harness: Harness) -> None:
    device, entity = harness.resolve_entity("tank_level")
    assert (device.name, entity.object_id) == ("utility", "tank_level")


def test_ambiguous_bare_object_id_names_every_candidate(harness: Harness) -> None:
    """Never a silent first-match: three boards carry ``relay1``."""
    with pytest.raises(EntityResolutionError) as excinfo:
        harness.resolve_entity("relay1")
    message = str(excinfo.value)
    assert "ambiguous" in message
    for candidate in ("db.relay1", "sw_bed1.relay1", "sw_living.relay1"):
        assert candidate in message


def test_unknown_entity_reference_explains_all_three_routes(harness: Harness) -> None:
    with pytest.raises(EntityResolutionError) as excinfo:
        harness.resolve_entity("nonsense")
    message = str(excinfo.value)
    assert "load alias" in message and "device.entity" in message


def test_unknown_device_in_a_dotted_reference_lists_the_devices(
    harness: Harness,
) -> None:
    with pytest.raises(EntityResolutionError, match="no device 'sw_attic'"):
        harness.resolve_entity("sw_attic.relay1")


def test_unknown_entity_on_a_known_device_lists_its_entities(harness: Harness) -> None:
    with pytest.raises(EntityResolutionError, match="has no entity 'relay9'"):
        harness.resolve_entity("db.relay9")


# --------------------------------------------------------------- assertion forms


ALL_FORMS = [
    {"at": "12:01", "entity": "light_living", "state": "on", "because": BECAUSE},
    {"at": "12:02", "entity": "utility.tank_level", "unavailable": True,
     "because": BECAUSE},
    {"at": "12:02", "entity": "db.grid_voltage", "available": True, "because": BECAUSE},
    {"at": "12:02", "entity": "db.grid_voltage", "min": 200.0, "max": 245.0,
     "because": BECAUSE},
    {"at": "12:02", "entity": "db.grid_frequency", "approx": 50.0, "tol": 0.01,
     "because": BECAUSE},
    {"at": "12:02", "world": "rooms.living.temperature", "min": 20.0, "max": 40.0,
     "because": BECAUSE},
    {"at": "12:02", "world": "grid.mains_present", "state": True, "because": BECAUSE},
    {"at": "12:02", "event": "relay.changed", "where": {"load": "light_living"},
     "count": 1, "because": BECAUSE},
    {"at": "12:02", "event": "pump.dry_run_blocked", "never": True, "because": BECAUSE},
    {"at": "12:02", "metric": "runtime_s:light_living", "min": 60.0, "because": BECAUSE},
    {"at": "12:02", "alert": "intruder", "count": 0, "because": BECAUSE},
]

FORMS_TIMELINE = [
    {"at": "12:00", "action": "switch.turn_on", "target": "light_living"},
    {"at": "12:01", "action": "sensor.fault", "device": "utility",
     "entity": "tank_distance", "mode": "disconnect"},
]


def test_every_assertion_form_evaluates_and_holds() -> None:
    result = run_inline(timeline=FORMS_TIMELINE, assertions=ALL_FORMS)
    assert result.status is Status.PASS, [f.report("unit") for f in result.failures]
    assert len(result.checks) == len(ALL_FORMS)


@pytest.mark.parametrize("index", range(len(ALL_FORMS)))
def test_every_assertion_form_can_fail(index: int) -> None:
    """Negate one form at a time; each must detect its own negation.

    A form that passes both ways is not checking anything.
    """
    negated = dict(ALL_FORMS[index])
    for key, flip in (
        ("state", lambda value: "off" if value == "on" else "nonsense"),
        ("unavailable", lambda value: not value),
        ("available", lambda value: not value),
        ("min", lambda value: value + 1_000_000.0),
        ("approx", lambda value: value + 1_000.0),
        ("count", lambda value: value + 7),
        ("never", lambda value: not value),
    ):
        if key in negated:
            negated[key] = flip(negated[key])
            break
    else:  # pragma: no cover - every form carries one of the above
        pytest.fail(f"nothing to negate in {ALL_FORMS[index]}")

    result = run_inline(timeline=FORMS_TIMELINE, assertions=[negated])
    assert result.status is Status.FAIL, f"{negated} passed when negated"


def test_state_against_an_unavailable_entity_fails_rather_than_matching() -> None:
    """Silence is not a value.  ``state: "off"`` must not match UNAVAILABLE."""
    result = run_inline(
        timeline=[
            {"at": "12:00", "action": "sensor.fault", "device": "utility",
             "entity": "tank_distance", "mode": "disconnect"}
        ],
        assertions=[
            {"at": "12:02", "entity": "utility.tank_level", "state": "off",
             "because": BECAUSE}
        ],
    )
    assert result.status is Status.FAIL
    assert result.failures[0].observed == "unavailable"


def test_numeric_bound_on_an_unavailable_entity_fails_and_says_why() -> None:
    result = run_inline(
        timeline=[
            {"at": "12:00", "action": "sensor.fault", "device": "utility",
             "entity": "tank_distance", "mode": "disconnect"}
        ],
        assertions=[
            {"at": "12:02", "entity": "utility.tank_level", "min": 0.0,
             "because": BECAUSE}
        ],
    )
    assert result.status is Status.FAIL
    assert "unavailable" in result.failures[0].observed


def test_event_where_clause_discriminates_between_loads() -> None:
    result = run_inline(
        timeline=[{"at": "12:00", "action": "switch.turn_on", "target": "light_living"}],
        assertions=[
            {"at": "12:01", "event": "relay.changed", "where": {"load": "geyser"},
             "never": True, "because": BECAUSE},
            {"at": "12:01", "event": "relay.changed", "where": {"load": "light_living"},
             "count": 1, "because": BECAUSE},
        ],
    )
    assert result.status is Status.PASS


def test_alert_assertions_read_the_attached_controller() -> None:
    """With a controller attached, ``alert:`` counts what it actually raised."""

    class NoisyController(NullController):
        name = "noisy"

        def __init__(self) -> None:
            self._alerts: List[CapturedAlert] = []

        def attach(self, world: Any, clients: Dict[str, Any]) -> None:
            self._alerts.append(CapturedAlert(type="intruder", room="living"))

        def alerts(self) -> List[CapturedAlert]:
            return list(self._alerts)

    scenario = load(
        assertions=[
            {"at": "12:01", "alert": "intruder", "count": 1, "because": BECAUSE},
            {"at": "12:01", "alert": "intruder", "where": {"room": "kitchen"},
             "count": 0, "because": BECAUSE},
        ]
    )
    result = run_scenario(scenario, controller=NoisyController())
    assert result.status is Status.PASS


# ---------------------------------------------------------------- the schedule


def test_action_and_assertion_at_the_same_instant_run_in_file_order() -> None:
    """The timeline block comes first, so an action lands before the check."""
    result = run_inline(
        timeline=[{"at": "12:30", "action": "switch.turn_on", "target": "light_living"}],
        assertions=[
            {"at": "12:30", "entity": "light_living", "state": "on", "because": BECAUSE}
        ],
    )
    assert result.status is Status.PASS
    assert result.checks[0].at.hour == 12 and result.checks[0].at.minute == 30


def test_assertions_are_evaluated_at_their_own_instant_not_at_the_end() -> None:
    """The light is on at 12:01 and off at 12:03; both must be observable."""
    result = run_inline(
        timeline=[
            {"at": "12:00", "action": "switch.turn_on", "target": "light_living"},
            {"at": "12:02", "action": "switch.turn_off", "target": "light_living"},
        ],
        assertions=[
            {"at": "12:01", "entity": "light_living", "state": "on", "because": BECAUSE},
            {"at": "12:03", "entity": "light_living", "state": "off", "because": BECAUSE},
        ],
    )
    assert result.status is Status.PASS
    assert result.checks[0].at < result.checks[1].at


def test_relative_and_day_offsets_resolve_against_the_scenario_start() -> None:
    scenario = load(
        start="2025-06-01 06:00",
        timeline=[
            {"at": "+90s", "action": "log.mark", "text": "one"},
            {"at": "+90s", "action": "log.mark", "text": "two"},
        ],
        assertions=[
            {"at": "D2 06:00", "event": "log.mark", "count": 2, "because": BECAUSE}
        ],
    )
    harness = Harness(scenario)
    try:
        steps = harness.schedule()
    finally:
        harness.close()
    assert steps[0].at.strftime("%H:%M:%S") == "06:01:30"
    assert steps[1].at.strftime("%H:%M:%S") == "06:03:00"
    # D2 is the second day *of the scenario*, not two days after the last entry.
    assert steps[2].at.date().day == 2
    assert steps[2].at.strftime("%H:%M") == "06:00"


# -------------------------------------------------------------------- actions


def test_every_registered_action_has_a_docstring() -> None:
    """The registry doubles as the scenario author's reference."""
    undocumented = sorted(name for name, spec in ACTIONS.items() if not spec.doc)
    assert undocumented == []


def test_contract_actions_are_all_registered() -> None:
    required = {
        "switch.turn_on", "switch.turn_off", "switch.toggle", "wall.flip",
        "power.outage", "power.restore", "power.inverter_on", "power.inverter_off",
        "wifi.drop", "wifi.restore", "device.reboot", "device.power_loss",
        "device.power_restore", "person.arrive", "person.leave", "person.move",
        "person.stationary", "door.open", "window.open", "tank.set_level",
        "tank.draw", "tank.source_dry", "tank.source_refill", "weather.set",
        "ir.block", "ir.unblock", "ac.command", "load.degrade",
        "device.entity_command", "sensor.fault", "gate.present_tag", "nfc.tap",
        "log.mark",
    }
    assert required <= set(ACTIONS)


def test_wall_flip_drives_the_relay_and_the_triple_flip_raises_a_hold() -> None:
    result = run_inline(
        timeline=[
            {"at": "12:00", "action": "wall.flip", "target": "light_living",
             "times": 3, "interval": "300ms"}
        ],
        assertions=[
            {"at": "12:01", "entity": "sw_living.hold1", "state": "on",
             "because": BECAUSE},
            {"at": "12:01", "event": "hold.set", "count": 1, "because": BECAUSE},
            {"at": "12:01", "entity": "light_living", "state": "on",
             "because": BECAUSE},
        ],
    )
    assert result.status is Status.PASS, [f.report("unit") for f in result.failures]


def test_commanding_a_node_with_no_radio_is_an_error_not_a_fiction() -> None:
    """Only the wall switch reaches a node with no network."""
    result = run_inline(
        timeline=[
            {"at": "12:00", "action": "wifi.drop", "target": "sw_living"},
            {"at": "12:01", "action": "switch.turn_on", "target": "light_living"},
        ],
    )
    assert result.status is Status.ERROR
    assert "radio is down" in (result.error or "")


def test_every_device_gets_a_live_api_client(harness: Harness) -> None:
    """A hub-shaped connection exists before any scenario drops one.

    Dropping a connection that was never made would prove nothing about a node
    losing its hub, so the harness connects one per device at build time.
    """
    assert set(harness.clients) == set(harness.devices)
    assert all(client.connected for client in harness.clients.values())
    assert all(device.api.client_count == 1 for device in harness.devices.values())


def test_dropping_the_radio_drops_the_client_and_invalidates_its_cache() -> None:
    scenario = load()
    built = Harness(scenario)
    try:
        client = built.clients["sw_living"]
        built.devices["sw_living"].api.send_command("relay1", state=True)
        assert client.state_of("relay1") is True
        ACTIONS["wifi.drop"].fn(built, target="sw_living")
        assert not client.connected
        assert client.drop_count == 1
        # Every cached value became a guess the moment the link went; the relay
        # is genuinely still closed, and the hub is no longer entitled to say so.
        assert client.state_of("relay1") is not True
        assert built.devices["sw_living"].channel("relay1").physical_state is True
    finally:
        built.close()


def test_a_whole_house_outage_takes_the_nodes_with_it() -> None:
    result = run_inline(
        timeline=[{"at": "12:00", "action": "power.outage"}],
        assertions=[
            {"at": "12:01", "entity": "db.grid_voltage", "unavailable": True,
             "because": BECAUSE},
            {"at": "12:01", "world": "devices.db.powered", "state": False,
             "because": BECAUSE},
        ],
    )
    assert result.status is Status.PASS


def test_a_single_node_cut_survives_the_supply_sync() -> None:
    """``device.power_loss`` is one MCB, and the house sync must not undo it."""
    result = run_inline(
        timeline=[{"at": "12:00", "action": "device.power_loss", "target": "sw_bed1"}],
        assertions=[
            {"at": "12:10", "world": "devices.sw_bed1.powered", "state": False,
             "because": BECAUSE},
            {"at": "12:10", "world": "devices.sw_living.powered", "state": True,
             "because": BECAUSE},
        ],
    )
    assert result.status is Status.PASS


def test_device_power_restore_brings_a_cut_node_back() -> None:
    result = run_inline(
        timeline=[
            {"at": "12:00", "action": "device.power_loss", "target": "sw_bed1"},
            {"at": "12:05", "action": "device.power_restore", "target": "sw_bed1"},
        ],
        assertions=[
            {"at": "12:06", "world": "devices.sw_bed1.powered", "state": True,
             "because": BECAUSE}
        ],
    )
    assert result.status is Status.PASS


def test_wifi_drop_with_a_duration_restores_itself() -> None:
    result = run_inline(
        timeline=[
            {"at": "12:00", "action": "wifi.drop", "target": "all", "duration": "60s"}
        ],
        assertions=[
            {"at": "12:00:30", "entity": "sw_living.wifi_signal", "unavailable": True,
             "because": BECAUSE},
            {"at": "12:02", "entity": "sw_living.wifi_signal", "available": True,
             "because": BECAUSE},
        ],
    )
    assert result.status is Status.PASS


def test_nfc_tap_pairs_into_a_visit_with_a_duration() -> None:
    result = run_inline(
        timeline=[
            {"at": "12:00", "action": "nfc.tap", "who": "caretaker"},
            {"at": "12:20", "action": "nfc.tap", "who": "caretaker"},
        ],
        assertions=[
            {"at": "12:21", "event": "caretaker.visit",
             "where": {"who": "caretaker", "duration_s": 1200.0}, "count": 1,
             "because": BECAUSE}
        ],
    )
    assert result.status is Status.PASS


def test_ac_command_travels_through_the_blaster_and_a_blocked_one_swallows_it() -> None:
    result = run_inline(
        timeline=[
            {"at": "12:00", "action": "ir.block", "target": "ac_bed1"},
            {"at": "12:01", "action": "ac.command", "target": "ac_bed1", "power": True,
             "mode": "cool", "setpoint": 24},
        ],
        assertions=[
            {"at": "12:02", "world": "ac_units.ac_bed1.power", "state": False,
             "because": BECAUSE},
            {"at": "12:02", "event": "ac.ir_dropped", "count": 1, "because": BECAUSE},
        ],
    )
    assert result.status is Status.PASS


def test_an_action_that_cannot_be_carried_out_reports_ERROR() -> None:
    result = run_inline(
        timeline=[{"at": "12:00", "action": "person.move", "who": "amma", "to": "attic"}]
    )
    assert result.status is Status.ERROR
    assert "attic" in (result.error or "")


# -------------------------------------------------------------------- metrics


def test_metric_registry_has_the_four_contract_metrics() -> None:
    assert set(METRICS) == {
        "duty_cycle_change",
        "cycles_per_hour",
        "energy_kwh",
        "runtime_s",
    }


def test_duty_cycle_change_is_measured_not_read_back_from_the_parameter() -> None:
    """A worn seal shows up as a measured rise against the first week.

    Fourteen days at a 300 s tick.  The baseline and the current figure are both
    computed from recorded runtime, so this is the same arithmetic a hub does
    against a real fridge -- not a read-back of ``health``.
    """
    result = run_inline(
        start="2025-06-01 00:00",
        tick=300,
        timeline=[
            {"at": "D8 00:00", "action": "load.degrade", "target": "fridge",
             "health": 0.6}
        ],
        assertions=[
            {"at": "D15 00:00", "metric": "duty_cycle_change:fridge", "min": 0.20,
             "because": BECAUSE},
            {"at": "D15 00:00", "metric": "cycles_per_hour:fridge", "min": 1.0,
             "because": BECAUSE},
            {"at": "D15 00:00", "metric": "energy_kwh:fridge", "min": 1.0,
             "because": BECAUSE},
        ],
    )
    assert result.status is Status.PASS, [f.report("unit") for f in result.failures]


def test_duty_cycle_change_refuses_to_answer_without_two_windows() -> None:
    """Not enough history is a failure with a reason, never a plausible number."""
    result = run_inline(
        assertions=[
            {"at": "12:05", "metric": "duty_cycle_change:fridge", "min": 0.0,
             "because": BECAUSE}
        ]
    )
    assert result.status is Status.FAIL
    assert "two full windows" in result.failures[0].observed


def test_metric_window_can_be_stated_in_the_spec() -> None:
    result = run_inline(
        timeline=[{"at": "12:00", "action": "switch.turn_on", "target": "light_living"}],
        assertions=[
            {"at": "12:10", "metric": "runtime_s:light_living:5m", "min": 290.0,
             "max": 300.0, "because": BECAUSE}
        ],
    )
    assert result.status is Status.PASS, [f.report("unit") for f in result.failures]


# ------------------------------------------------------------- failure reports


def test_a_failure_report_carries_everything_needed_to_diagnose_it() -> None:
    result = run_inline(
        timeline=[{"at": "12:00", "action": "switch.turn_on", "target": "geyser"}],
        assertions=[
            {"at": "12:01", "entity": "geyser", "state": "off",
             "because": "PO_OFF policy -- a geyser must never self-start"}
        ],
    )
    assert result.status is Status.FAIL
    report = result.failures[0].report(result.name)
    assert "FAIL unit" in report
    assert "12:01:00" in report
    assert "state == 'off'" in report
    assert "observed  on" in report
    assert "PO_OFF policy" in report
    assert "world events" in report
    assert "relay.changed" in report


def test_the_event_tail_is_capped_at_fifteen() -> None:
    result = run_inline(
        timeline=[
            {"at": f"12:{minute:02d}", "action": "log.mark", "text": str(minute)}
            for minute in range(1, 40)
        ],
        assertions=[
            {"at": "12:45", "event": "log.mark", "count": 0, "because": BECAUSE}
        ],
    )
    assert result.status is Status.FAIL
    assert len(result.failures[0].events) == 15


# --------------------------------------------------------------- shipped files


def test_every_shipped_scenario_loads() -> None:
    paths = discover_scenarios()
    assert paths, "no scenarios found"
    for path in paths:
        load_scenario(path)


def test_every_shipped_scenario_names_itself_after_its_file() -> None:
    for path in discover_scenarios():
        assert load_scenario(path).name == path.stem


def test_every_shipped_scenario_resolves_every_subject_it_names() -> None:
    """Including the hub-dependent ones, which Phase 1 never runs.

    The runner calls a PENDING scenario "written, validated, and waiting on a
    hub".  Nothing else makes the second word true: a hub scenario naming an
    entity that does not exist would sit in the report looking healthy for the
    whole of Phase 2 and surface on the day somebody first attaches a
    controller, which is the worst possible moment to find a typo.
    """
    pending = 0
    for path in discover_scenarios():
        scenario = load_scenario(path)
        pending += bool(scenario.pending)
        harness = Harness(scenario)
        try:
            harness.preflight()
        finally:
            harness.close()
    assert pending, "expected at least one hub-dependent scenario to be covered"


def test_a_pending_scenario_naming_a_nonexistent_entity_reports_error() -> None:
    """A pending scenario is still built and preflighted, so a typo is loud now.

    PENDING has to mean "this is a real scenario we cannot run yet", not "this
    file was never checked".  The distinction only survives if a broken pending
    scenario is reported as ERROR rather than quietly counted as debt.
    """
    result = run_inline(
        requires=["hub"],
        assertions=[
            {
                "at": "12:01",
                "entity": "sw_living.no_such_entity",
                "state": "off",
                "because": BECAUSE,
            }
        ],
    )
    assert result.status is Status.ERROR
    assert "no_such_entity" in (result.error or "")


def test_the_three_harness_scenarios_pass() -> None:
    """These three are the proof that the schema describes something real."""
    for name in (
        "power_outage_and_restore",
        "hub_offline_wall_switch_still_works",
        "geyser_dry_run_attempt",
    ):
        path = Path(__file__).resolve().parents[1] / "scenarios" / f"{name}.yaml"
        result = run_scenario(load_scenario(path))
        assert result.status is Status.PASS, "\n".join(
            check.report(name) for check in result.failures
        ) or (result.error or "")


# --------------------------------------------------------------------- runner


def test_a_pending_scenario_is_not_run_and_does_not_fail_the_build(
    tmp_path: Path, monkeypatch
) -> None:
    """With no hub to attach, a hub scenario reports PENDING and is not run.

    Phase 3 ships a hub, so the runner normally builds one -- see
    :func:`test_a_hub_scenario_is_run_once_there_is_a_hub`. This is the other
    branch: a tree checked out without ``hub/`` is a Phase 1 tree and must
    report itself as one rather than failing to start. A stub controller that
    made the scenario pass would be a second source of truth for policy that
    lives in exactly one place.
    """
    write_scenario(
        tmp_path,
        "needs_a_hub",
        scenario_mapping(
            requires=["hub"],
            assertions=[
                {"at": "12:01", "alert": "intruder", "count": 99, "because": BECAUSE}
            ],
        ),
    )
    monkeypatch.setattr("sim.runner.hub_controller", lambda scenario: None)
    stream = io.StringIO()
    results = run(directory=tmp_path, stream=stream)
    assert [r.status for r in results] == [Status.PENDING]
    assert results[0].checks == []
    assert exit_code_for(results) == 0
    assert "PENDING" in stream.getvalue()


def test_a_hub_scenario_is_run_once_there_is_a_hub(tmp_path: Path) -> None:
    """``requires: [hub]`` is a routing key, not a to-do marker.

    The scenario below asserts something only a controller can satisfy, so a
    runner that quietly left it PENDING with a hub sitting right there would be
    hiding the very thing Phase 3 exists to prove.
    """
    write_scenario(
        tmp_path,
        "needs_a_hub",
        scenario_mapping(
            requires=["hub"],
            assertions=[
                {"at": "12:01", "alert": "intruder", "count": 0, "because": BECAUSE}
            ],
        ),
    )
    results = run(directory=tmp_path, stream=io.StringIO())
    assert [r.status for r in results] == [Status.PASS]
    assert exit_code_for(results, require_all=True) == 0


def test_require_all_promotes_pending_to_a_failure(tmp_path: Path, monkeypatch) -> None:
    write_scenario(tmp_path, "needs_a_hub", scenario_mapping(requires=["hub"]))
    monkeypatch.setattr("sim.runner.hub_controller", lambda scenario: None)
    results = run(directory=tmp_path, stream=io.StringIO())
    assert exit_code_for(results, require_all=False) == 0
    assert exit_code_for(results, require_all=True) == 1


@pytest.mark.parametrize(
    "value, expected",
    [("1", True), ("true", True), ("YES", True), ("on", True), ("0", False),
     ("", False), ("no", False)],
)
def test_require_all_env_parsing(value: str, expected: bool) -> None:
    assert require_all_enabled({"VEYVIZ_REQUIRE_ALL": value}) is expected


def test_runner_exits_zero_when_everything_passes(tmp_path: Path) -> None:
    write_scenario(tmp_path, "good", scenario_mapping())
    assert main(["--dir", str(tmp_path)]) == 0


def test_runner_exits_one_on_a_failure(tmp_path: Path, capsys) -> None:
    write_scenario(
        tmp_path,
        "bad",
        scenario_mapping(
            assertions=[
                {"at": "12:01", "world": "grid.mains_present", "state": False,
                 "because": "the grid is up, so this must fail"}
            ]
        ),
    )
    assert main(["--dir", str(tmp_path)]) == 1
    captured = capsys.readouterr().out
    assert "FAIL bad" in captured
    assert "the grid is up" in captured


def test_runner_exits_one_on_an_unloadable_scenario(tmp_path: Path, capsys) -> None:
    (tmp_path / "broken.yaml").write_text("name: broken\nassertions: []\n", encoding="utf-8")
    assert main(["--dir", str(tmp_path)]) == 1
    assert "ERROR" in capsys.readouterr().out


def test_runner_exits_one_when_a_scenario_errors(tmp_path: Path) -> None:
    write_scenario(
        tmp_path,
        "explodes",
        scenario_mapping(
            timeline=[{"at": "12:00", "action": "person.move", "who": "amma",
                       "to": "attic"}]
        ),
    )
    assert main(["--dir", str(tmp_path)]) == 1


def test_require_all_changes_the_process_exit_code(tmp_path: Path, monkeypatch) -> None:
    # The hub-less branch again: PENDING is only reachable when no controller
    # can be built, and the exit code is what CI actually gates on.
    write_scenario(tmp_path, "needs_a_hub", scenario_mapping(requires=["hub"]))
    monkeypatch.setattr("sim.runner.hub_controller", lambda scenario: None)
    monkeypatch.delenv("VEYVIZ_REQUIRE_ALL", raising=False)
    assert main(["--dir", str(tmp_path)]) == 0
    monkeypatch.setenv("VEYVIZ_REQUIRE_ALL", "1")
    assert main(["--dir", str(tmp_path)]) == 1


def test_scenario_selection_by_name(tmp_path: Path, capsys) -> None:
    write_scenario(tmp_path, "one", scenario_mapping())
    write_scenario(tmp_path, "two", scenario_mapping())
    assert main(["--dir", str(tmp_path), "--scenario", "two"]) == 0
    captured = capsys.readouterr().out
    assert "two" in captured and "one " not in captured


def test_selecting_a_scenario_that_does_not_exist_is_loud(tmp_path: Path) -> None:
    write_scenario(tmp_path, "one", scenario_mapping())
    with pytest.raises(SystemExit, match="nope"):
        main(["--dir", str(tmp_path), "--scenario", "nope"])


def test_json_output_is_machine_readable(tmp_path: Path, capsys) -> None:
    import json

    write_scenario(tmp_path, "good", scenario_mapping())
    assert main(["--dir", str(tmp_path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["counts"]["PASS"] == 1
    assert payload["scenarios"][0]["name"] == "good"
    assert payload["scenarios"][0]["assertions"] == 1


def test_list_prints_the_stems(tmp_path: Path, capsys) -> None:
    write_scenario(tmp_path, "alpha", scenario_mapping())
    assert main(["--dir", str(tmp_path), "--list"]) == 0
    assert capsys.readouterr().out.strip() == "alpha"


def test_verbose_prints_passing_assertions(tmp_path: Path) -> None:
    write_scenario(tmp_path, "good", scenario_mapping())
    stream = io.StringIO()
    run(directory=tmp_path, stream=stream, verbose=True)
    assert "ok  12:01:00" in stream.getvalue()


# ------------------------------------------------------------------- utilities


@pytest.mark.parametrize(
    "text, seconds",
    [
        ("300ms", 0.3),
        ("90s", 90.0),
        ("5m", 300.0),
        ("2h", 7200.0),
        ("7d", 604800.0),
        ("1h30m", 5400.0),
        (12, 12.0),
        ("12", 12.0),
    ],
)
def test_parse_duration(text: Any, seconds: float) -> None:
    assert parse_duration(text) == pytest.approx(seconds)


@pytest.mark.parametrize("text", ["", "soon", "5x", "-3s"])
def test_parse_duration_rejects_nonsense(text: str) -> None:
    with pytest.raises(ValueError):
        parse_duration(text)


def test_default_start_is_used_when_a_scenario_states_none() -> None:
    assert load(start=None).start == DEFAULT_START
