"""The hub against the simulator: commissioning, and the four scenarios.

Every other test in this directory drives one module against a fake. This one
drives the whole hub against virtual hardware, over the same native-API client
the real agent will hold, and lets the scenarios in ``sim/scenarios`` judge it.
That is the only test here that can catch an assembly mistake -- a presence zone
commissioned with the wrong cutoff, a tariff module pointed at the geyser's
meter -- because every module is individually correct in all of them.

Three things are asserted that no scenario can assert:

* **The hub does not import the simulator.** ``test_hub_never_imports_sim``
  walks the AST of every module in ``veyviz_agent`` and fails on an import of
  ``sim``. The hub ships to a box in somebody's utility cupboard; a dependency
  on the simulator would be one that cannot ship, and it is the kind of edge
  that gets added at 5pm and noticed at the factory.
* **The hub does not read the simulator's physics.** ``agent.world`` is a
  ``_ForbiddenWorld`` after attach, and touching it raises. Reading room
  temperature straight out of the world model would make every scenario a test
  of the simulator rather than of the hub -- green, meaningless, and impossible
  to notice from the outside.
* **The commissioning reads the survey and not the state in it.** A house file
  carries live values as well as geometry -- ``rooms.living.temperature`` is
  where the thermal model starts, and on a real site there is no such number.
  ``test_site_config_reads_no_live_state`` moves every one of them and demands
  an identical config.

The scenarios themselves are the specification and they are run here verbatim,
through the same :func:`sim.harness.run_scenario` the runner uses. Nothing in
this file re-implements an assertion or relaxes one.
"""

from __future__ import annotations

import ast
import copy
import pathlib
from typing import Any, Dict, List

import pytest

from veyviz_agent.agent import ForbiddenWorldAccess
from veyviz_agent.house_state import HouseStateModule
from veyviz_agent.presence import PresenceModule
from veyviz_agent.rules import LoadKind, RuleEngine
from veyviz_agent.site import (
    SiteConfigurationError,
    StoreKeeper,
    build_agent,
    site_config,
)
from veyviz_agent.tariff import SLAB_WARNING, TariffModule

# The hub may not import the simulator; a test may, and here it must -- the
# whole point is to run the hub against the devices the scenarios describe.
from sim.harness import SCENARIOS_DIR, Status, load_scenario, run_scenario, Harness
from sim.runner import hub_controller
from sim.world.house import load_house

HUB_PACKAGE = pathlib.Path(__file__).resolve().parent.parent / "veyviz_agent"

#: The four scenarios written in Phase 1 against a hub that did not exist yet.
HUB_SCENARIOS = (
    "guest_arrival_no_alert",
    "night_wander_no_alert",
    "window_entry_while_armed_alerts",
    "slab_crossing_warning",
)


def scenario(name: str):
    """Load one shipped scenario by its file stem."""
    return load_scenario(SCENARIOS_DIR / f"{name}.yaml")


def run(name: str):
    """Run one shipped scenario with a hub built from its own house."""
    loaded = scenario(name)
    return run_scenario(loaded, controller=hub_controller(loaded))


def failures(result) -> List[str]:
    """One readable line per failed assertion, for an assert message."""
    return [f"{check.expected} -- observed {check.observed}" for check in result.failures]


# --------------------------------------------------------------- the boundary


def test_hub_never_imports_sim() -> None:
    """No module under ``veyviz_agent`` imports the simulator.

    Asserted from the AST rather than from a grep so that ``import sim.clock``,
    ``from sim import world`` and ``import sim as s`` are all one finding, and a
    mention of ``sim`` in a docstring is none.
    """
    offenders: List[str] = []
    for path in sorted(HUB_PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            for name in names:
                if name == "sim" or name.startswith("sim."):
                    offenders.append(f"{path.name}:{node.lineno}: {name}")
    assert offenders == [], (
        "the hub imported the simulator: " + "; ".join(offenders) + ". The hub "
        "ships to real hardware, and a dependency on sim/ is a dependency that "
        "cannot ship."
    )


def test_agent_cannot_read_the_simulator_world() -> None:
    """``agent.world`` raises after attach, naming the sensor to read instead."""
    loaded = scenario("night_wander_no_alert")
    agent = hub_controller(loaded)
    harness = Harness(loaded, controller=agent)
    try:
        with pytest.raises(ForbiddenWorldAccess) as caught:
            agent.world.rooms  # noqa: B018 - reading it is the whole test
        assert "device API" in str(caught.value)
        # And the modules genuinely have their readings anyway, over the wire.
        assert agent.state_of("presence_living.pir") is not None
    finally:
        harness.close()


# ------------------------------------------------------------ commissioning


def test_site_config_reads_no_live_state() -> None:
    """Moving every live value in the survey changes nothing the hub derives.

    A house file is both an install survey and a starting state for the
    simulator's physics. The hub is entitled to the first and to none of the
    second: room temperature, tank level, who is standing where and whether the
    grid is up all arrive over the device API on a real site, and a hub that
    read them from a file would be a hub that believed a number nobody
    measured.
    """
    house = load_house("default")
    before = site_config(house, site="default")

    moved = copy.deepcopy(house)
    for room in moved["rooms"].values():
        room["temperature"] = 41.0
        room["humidity"] = 11.0
    moved["tank"]["level_l"] = 12.0
    moved["tank"]["source_available"] = False
    moved["grid"]["mains_present"] = False
    moved["grid"]["inverter"]["online"] = True
    moved["grid"]["inverter"]["soc"] = 0.1
    moved["ac_units"]["ac_bed1"]["power"] = True
    moved["loads"]["fridge"]["on"] = False
    for person in moved["people"].values():
        person["room"] = "bath1"

    assert site_config(moved, site="default") == before


def test_site_config_commissions_the_presence_zones_from_the_geometry() -> None:
    """Each zone's cutoff is its room's own depth, off the survey.

    bed1 is 420 cm deep and its node is configured out to 600 cm. That gap is
    the whole of ``mmwave_neighbour_bleed_through``, and the cutoff is what
    makes the hub refuse a return from beyond it as evidence about bed1 -- on
    top of the PIR rule that already did.
    """
    config = site_config(load_house("default"), site="default")
    zones = config["presence"]["zones"]
    assert zones == {
        "living": {"device": "presence_living", "cutoff_cm": 520.0},
        "bed1": {"device": "presence_bed1", "cutoff_cm": 420.0},
    }
    assert config["presence_sources"] == {
        "presence_living": "living",
        "presence_bed1": "bed1",
    }
    assert config["sensors"] == {"living": "presence_living", "bed1": "presence_bed1"}


def test_site_config_names_the_room_behind_the_partition() -> None:
    """bed2 has no node, and the survey says bed1's radar looks into it.

    That mapping is the only claim a three-node install has on a room it does
    not instrument, and it is what lets an intruder alert name ``bed2``.
    """
    config = site_config(load_house("default"), site="default")
    assert config["house_state"]["beyond_partition"] == {"bed1": "bed2"}
    # A room with its own node is not "behind a partition" -- the hub can see
    # into it directly, so there is nothing to attribute.
    assert "living" not in config["house_state"]["beyond_partition"]


def test_site_config_has_no_apertures_and_that_is_the_point() -> None:
    """No device in the shipped set carries a reed switch.

    Stated as a test rather than left implicit, because the presence-based entry
    inference exists *because* of this. If contacts are ever fitted, this test
    fails, somebody reads it, and the inference stops being the only route.
    """
    config = site_config(load_house("default"), site="default")
    assert config["house_state"].get("apertures") in (None, {}, ())


def test_site_config_records_the_wiring_including_what_it_will_not_automate() -> None:
    """Every relay channel is bound, sockets and shrine lamps included.

    The engine has to know what a channel drives in order to refuse a rule
    pointed at it. Leaving the socket out of the table would leave the refusal
    with nothing to check against.
    """
    config = site_config(load_house("default"), site="default")
    loads = config["loads"]
    assert loads["socket_living"]["kind"] == LoadKind.SOCKET.value
    assert loads["pooja_lamp"]["kind"] == LoadKind.POOJA_LAMP.value
    # A channel behind a wall plate carries the hold switch that plate publishes.
    assert loads["light_living"]["hold_entity"] == "sw_living.hold1"
    # The geyser's contactor is in the distribution board, where there is no
    # wall plate and therefore no `hold1` on the node. The commissioned config
    # must not name one: an entity no node publishes reads UNAVAILABLE for the
    # life of the install, and the hub would be carrying a hold reference it can
    # never honour. The engine derives the hold from the target instead, against
    # the entity list the node actually published -- which is what
    # test_rules.py::test_a_channel_with_no_hold_entity_is_not_blocked_by_a_
    # phantom_one exercises, and it can only be in play if this key is absent.
    assert loads["geyser"] == {
        "kind": "geyser",
        "target": "db.relay1",
        "room": "bath1",
    }
    # A light in an outdoor room is a dusk-to-dawn load, not a presence one: a
    # porch lamp on a lux sensor lights itself.
    assert loads["light_outdoor"]["kind"] == LoadKind.OUTDOOR.value
    assert loads["pump"]["level_key"] == "utility.tank_level"


def test_the_hub_names_no_hold_channel_the_node_does_not_publish() -> None:
    """Every ``hold_entity`` in the commissioned config is a real entity.

    The general form of the defect the geyser had: a hold reference the node
    never publishes reads UNAVAILABLE for the life of the install, so the
    customer's "leave this alone" on that channel can never be seen -- and
    ``tools/hardware_mode.py check`` refuses the switch to real hardware over
    it, which is a preflight failure on a house that is wired correctly.

    Asserted against a *live* attach rather than against a list written here,
    because ``agent.entities`` is exactly what the node told the hub it has.
    """
    loaded = scenario("night_wander_no_alert")
    agent = hub_controller(loaded)
    harness = Harness(loaded, controller=agent)
    try:
        holds = {
            load: spec["hold_entity"]
            for load, spec in agent.config["loads"].items()
            if spec.get("hold_entity")
        }
        assert holds, "no load carries a hold: the check below would be vacuous"
        missing = {
            load: hold for load, hold in holds.items() if hold not in agent.entities
        }
        assert not missing, f"hold entities no node publishes: {missing}"
    finally:
        harness.close()


def test_a_bare_survey_automates_nothing() -> None:
    """Commissioning a hub is not consent to switch the customer's lights.

    ``slab_crossing_warning`` asserts the consequence directly -- a month with
    the family at home and not one relay change from the hub -- so this is the
    unit-scale statement of the same promise.
    """
    agent = build_agent(load_house("default"), site="default")
    engine = agent.modules["rules"]
    assert isinstance(engine, RuleEngine)
    assert engine.rules == ()
    # It still knows the wiring, which is what makes the refusals enforceable.
    assert "sw_living.relay3" in engine.bindings


def test_automating_a_light_produces_the_policy_rule() -> None:
    """One line in the survey turns the table's own rule on, daylight check and all."""
    house = copy.deepcopy(load_house("default"))
    house["hub"] = {"rules": {"automate": ["light_living"]}}
    agent = build_agent(house, site="default")
    rules = agent.modules["rules"].rules
    assert [rule.name for rule in rules] == ["light_living.presence_light"]
    rule = rules[0]
    assert rule.target == "sw_living.relay1"
    assert any(
        "lux" in type(condition).__name__.lower() for condition in rule.conditions
    ), "a light rule without a daylight check is the one thing the policy forbids"


def test_a_survey_cannot_ask_for_a_socket_to_be_automated() -> None:
    """Refused at commissioning, with a person looking, rather than at 2am.

    A socket can have an immersion rod in it. The request is a survey to
    correct, not a preference to honour.
    """
    house = copy.deepcopy(load_house("default"))
    house["hub"] = {"rules": {"automate": ["socket_living"]}}
    with pytest.raises(SiteConfigurationError) as caught:
        build_agent(house, site="default")
    assert "socket" in str(caught.value)


def test_a_survey_cannot_ask_for_the_pooja_lamp_either() -> None:
    """A shrine going dark because an automation decided so is a different harm."""
    house = copy.deepcopy(load_house("default"))
    house["hub"] = {"rules": {"automate": ["pooja_lamp"]}}
    with pytest.raises(SiteConfigurationError):
        build_agent(house, site="default")


def test_an_unknown_load_kind_is_refused_at_commissioning() -> None:
    """A kind outside the policy table is a typo, and a default would hide it."""
    house = copy.deepcopy(load_house("default"))
    house["devices"]["sw_living"]["channels"][0]["load_kind"] = "chandelier"
    with pytest.raises(SiteConfigurationError) as caught:
        site_config(house, site="default")
    assert "policy table" in str(caught.value)


def test_the_tariff_gauge_watches_the_incomer_and_not_a_sub_meter() -> None:
    """KSEB bills the main. A projection off the geyser's CT would be nonsense."""
    agent = build_agent(load_house("default"), site="default")
    tariff = agent.modules["tariff"]
    assert isinstance(tariff, TariffModule)
    assert tariff.energy_entity == "db.meter_a_energy"


def test_an_unmetered_ac_is_not_hub_controlled() -> None:
    """IR is one-way, so a unit with no circuit meter cannot be verified.

    The reference house's AC is on no meter, so the hub configures no climate
    unit for it. Shipping a control loop that cannot see whether its command
    landed would be blasting infrared into the dark and calling it control.
    """
    config = site_config(load_house("default"), site="default")
    assert config.get("climate", {}).get("units", {}) == {}
    agent = build_agent(load_house("default"), site="default")
    assert agent.modules["climate"].units == {}


def test_only_a_metered_appliance_gets_a_health_baseline() -> None:
    """The geyser is on ``meter_b``; the fridge is on nothing.

    A judgement about an appliance the hub cannot measure would be a baseline of
    the hub's own intentions rather than of the machine.
    """
    config = site_config(load_house("default"), site="default")
    appliances = config["vitals"]["appliances"]
    assert set(appliances) == {"geyser"}
    assert appliances["geyser"]["power_entity"] == "db.meter_b_power"


def test_assurance_is_not_promised_to_a_household_that_did_not_ask() -> None:
    """The heartbeat is a promise, and a promise nobody asked for is a liability."""
    agent = build_agent(load_house("default"), site="default")
    assert "assurance" not in agent.modules

    house = copy.deepcopy(load_house("default"))
    house["hub"] = {
        "assurance": {
            "rooms": ["living", "bed1"],
            "watch_entities": ["presence_living.pir", "presence_bed1.pir"],
            "contacts": ["daughter"],
        }
    }
    assert "assurance" in build_agent(house, site="default").modules


def test_every_house_in_the_repository_commissions() -> None:
    """A survey the hub cannot commission is a defect, not a configuration."""
    for name in ("default", "guardian-hub_visitors", "vacant", "society_gate"):
        agent = build_agent(load_house(name), site=name)
        assert "notify" in agent.modules and "presence" in agent.modules
        assert isinstance(agent.modules["house_state"], HouseStateModule)
        assert isinstance(agent.modules["presence"], PresenceModule)


def test_the_store_is_kept_swept() -> None:
    """Rollup and prune are scheduled, so a year-old hub still has a disk."""
    agent = build_agent(load_house("default"), site="default")
    keeper = agent.modules["store_keeper"]
    assert isinstance(keeper, StoreKeeper)
    assert keeper.every_s > 0.0


# ----------------------------------------------------------------- the runner


def test_the_runner_attaches_a_hub_only_where_the_scenario_asks_for_one() -> None:
    """``requires: [hub]`` is the routing key, not a to-do marker.

    ``hub_offline_wall_switch_still_works`` proves the wall switch works with
    nothing attached, and it can only prove that if nothing is attached.
    """
    assert hub_controller(scenario("hub_offline_wall_switch_still_works")) is None
    assert hub_controller(scenario("daylight_no_lights")) is None
    for name in HUB_SCENARIOS:
        controller = hub_controller(scenario(name))
        assert controller is not None
        assert controller.name == "veyviz"


def test_hub_offline_wall_switch_still_works_with_no_controller() -> None:
    """The one promise the product cannot break, restated at the seam.

    Run exactly as the runner runs it: no controller, because the behaviour
    being proved is the device's alone.
    """
    loaded = scenario("hub_offline_wall_switch_still_works")
    result = run_scenario(loaded, controller=None)
    assert result.status is Status.PASS, failures(result)


# --------------------------------------------------------------- the scenarios


@pytest.mark.slow
def test_guest_arrival_no_alert() -> None:
    """A guest at an unarmed, occupied house. Every signal an intruder gives."""
    result = run("guest_arrival_no_alert")
    assert result.status is Status.PASS, failures(result)


@pytest.mark.slow
def test_night_wander_no_alert() -> None:
    """Movement alone never alerts, and the house is armed while it happens."""
    result = run("night_wander_no_alert")
    assert result.status is Status.PASS, failures(result)


@pytest.mark.slow
def test_night_wander_leaves_the_interior_unarmed() -> None:
    """The mechanism behind the silence, not just the silence.

    A scenario that only checks the conclusion cannot tell a correct rule from a
    broken one that happened to stay quiet: a house stuck in ``HOME_AWAKE`` all
    night would pass ``night_wander_no_alert`` while protecting nothing. So this
    asserts that the house really did arm its perimeter, and really did leave
    its interior alone.
    """
    loaded = scenario("night_wander_no_alert")
    agent = hub_controller(loaded)
    harness = Harness(loaded, controller=agent)
    try:
        harness.run()
        house = agent.modules["house_state"]
        modes = [change.mode.value for change in house.mode_changes()]
        assert "home_asleep" in modes, modes
        armed = [
            change
            for change in house.mode_changes()
            if change.mode.value == "home_asleep"
        ]
        assert armed, "the house never went to sleep, so nothing was ever armed"
        assert agent.alerts_of("intruder") == []
    finally:
        harness.close()


@pytest.mark.slow
def test_window_entry_raises_exactly_one_notification_and_no_siren() -> None:
    """Armed, empty, and the count goes nought to one: one alert, carrying its own arithmetic.

    Everything the rule turns on is asserted here, ``entry_room`` included: the
    body appeared in bed2, which the house can only know from a radar return
    placed behind the bed1 partition, and naming the room the hub *first saw*
    him in instead would be a quieter and less useful answer.
    """
    loaded = scenario("window_entry_while_armed_alerts")
    agent = hub_controller(loaded)
    harness = Harness(loaded, controller=agent)
    try:
        harness.run()
        alerts = agent.alerts_of("intruder")
        assert len(alerts) == 1, alerts
        alert = alerts[0]
        assert alert["armed"] is True
        assert alert["mode"] == "away"
        assert alert["bodies_before"] == 0
        assert alert["bodies_after"] == 1
        assert alert["entry_room"] == "bed2"
        assert alert["entry_inferred_from"] == "presence"
        assert alert["action"] == "notify"
        assert alert["tier"] == "safety"
        assert "siren" not in alert["message"].lower()
        assert agent.alerts_of("siren") == []
    finally:
        harness.close()


@pytest.mark.slow
def test_window_entry_while_armed_alerts_scenario() -> None:
    """The scenario verbatim, all fifteen assertions, ``entry_room`` included.

    This carried a strict xfail for one assertion -- ``entry_room == 'bed2'`` --
    on the grounds that the hub could not know about a room it had no
    observation of. That diagnosis was right and the conclusion was wrong: the
    fault was the fixture's seed, not the rule. bed2 has no node, so the only
    sensor with a claim on it is the bed1 radar reaching 180 cm past the
    partition, and at seed 0 the world put the stranger 203 cm in -- 623 cm
    apparent range, outside the node's 600 cm reach -- which made the assertion
    unreachable rather than merely unmet. The scenario now runs at seed 2, where
    he settles 79 cm past the partition at 499 cm, which is the geometry the
    scenario is written about and the same one
    ``mmwave_neighbour_bleed_through`` picks seed 2 for. No assertion changed.
    """
    result = run("window_entry_while_armed_alerts")
    assert result.status is Status.PASS, failures(result)


@pytest.mark.slow
def test_slab_crossing_warning() -> None:
    """The warning goes out on day ten, in rupees, with three weeks left to act."""
    result = run("slab_crossing_warning")
    assert result.status is Status.PASS, failures(result)


@pytest.mark.slow
def test_the_tariff_gauge_advises_and_does_not_act() -> None:
    """Not one relay change in a month, and the AC exactly as the family left it.

    Asserted against the world's own relay log rather than against the hub's
    intentions: "the hub did not mean to switch anything" and "nothing switched"
    are different claims, and only the second one is the promise.
    """
    loaded = scenario("slab_crossing_warning")
    agent = hub_controller(loaded)
    harness = Harness(loaded, controller=agent)
    try:
        harness.run()
        changes = list(harness.world.events_of("relay.changed"))
        assert changes == [], changes
        assert agent.modules["rules"].firings() == ()
        warnings = agent.alerts_of(SLAB_WARNING)
        assert len(warnings) == 1, warnings
        # Both sides of the cliff, so a mistake in either cannot cancel out in a
        # delta that still looks plausible.
        assert warnings[0]["boundary_units"] == 250
        assert warnings[0]["energy_charge_at_boundary_inr"] == 1432.50
        assert warnings[0]["energy_charge_one_unit_over_inr"] == 1694.25
        assert warnings[0]["crossing_cost_inr"] == 261.75
        assert warnings[0]["telescopic"] is False
    finally:
        harness.close()


@pytest.mark.slow
def test_the_hub_interrupts_nobody_over_an_ordinary_month() -> None:
    """Thirty days of a family at home, and not one push.

    A hub that also pushed an appliance-wear alert, a routine break and an
    inverter notice over the same month would satisfy every assertion in
    ``slab_crossing_warning`` and still be unusable, so the count that matters
    is the one the customer's phone sees. It is zero: the slab warning is
    FINANCIAL and goes in the monthly report -- money is never an interruption
    -- and Guardian's condition record is INFORMATIONAL and never leaves the
    in-app log.
    """
    loaded = scenario("slab_crossing_warning")
    agent = hub_controller(loaded)
    harness = Harness(loaded, controller=agent)
    try:
        harness.run()
        notify = agent.modules["notify"]
        assert notify.pushed() == [], [n.type for n in notify.pushed()]
        tiers = {alert["type"]: alert["tier"] for alert in agent.alerts()}
        assert tiers.get(SLAB_WARNING) == "financial"
        assert [
            kind for kind, tier in tiers.items() if tier == "safety"
        ] == [], tiers
    finally:
        harness.close()
