"""Tests for :mod:`veyviz_agent.llm`.

The contract names one test here, ``test_llm_cannot_actuate``, and it is the
reason this file exists in the shape it does. It does not call the module and
check that nothing switched; it parses the module and checks that nothing
*could*. A runtime test only covers the paths it happens to exercise, and the
path that matters is the one somebody adds in eighteen months when a customer
asks why the assistant cannot just turn the light on while it is at it.

Three separate proofs, because there are three separate ways the boundary could
be lost:

* :func:`test_llm_cannot_actuate` -- no call to any actuation API appears in the
  AST, under any receiver, at any nesting depth.
* :func:`test_no_import_reaches_the_agent` -- the *transitive* import closure of
  ``llm.py`` does not contain ``veyviz_agent.agent``. A direct import ban is not
  enough: importing a helper that imports the agent would put an agent one
  attribute away.
* :func:`test_apply_refuses_at_runtime` -- the one function that looks like it
  applies a proposal raises instead, so the belt is there as well as the braces.

The rest of the file is about the two things the module is actually for: turning
a sentence into a proposal that the policy table already agrees with, and
phrasing a report that never shows a number it does not have.
"""

from __future__ import annotations

import ast
import inspect
import json
from datetime import time as dtime
from pathlib import Path
from typing import Any, Dict, Set

import pytest

from veyviz_agent import llm as llm_module
from veyviz_agent.llm import (
    CannotAutomate,
    Draft,
    Interpreter,
    TemplatePhraser,
    Vocabulary,
    inr,
    monthly_report_prose,
    rebuild,
    render_proposal,
)
from veyviz_agent.rules import LoadKind, RuleEngine, Thresholds
from veyviz_agent.tariff import bill, crossing_cost, next_boundary
from veyviz_agent.types import ActuationDenied, Proposal

# --------------------------------------------------------------------- house

#: The reference three-bedroom house, in the hub's own config shape. Two fans
#: on purpose: "turn the fan on" has to be a question, not a coin toss.
CONFIG: Dict[str, Any] = {
    "sensors": {"living": "presence_living", "bed1": "presence_bed1"},
    "loads": {
        "light_living": {"kind": "light", "target": "sw_living.relay1", "room": "living"},
        "fan_living": {"kind": "fan", "target": "sw_living.relay2", "room": "living"},
        "socket_living": {"kind": "socket", "target": "sw_living.relay3", "room": "living"},
        "pooja_lamp": {
            "kind": "pooja_lamp",
            "target": "sw_living.relay4",
            "room": "living",
        },
        "light_bed1": {"kind": "light", "target": "sw_bed1.relay1", "room": "bed1"},
        "fan_bed1": {"kind": "fan", "target": "sw_bed1.relay2", "room": "bed1"},
        "light_outdoor": {
            "kind": "outdoor",
            "target": "sw_bed1.relay3",
            "room": "outdoor",
        },
        "geyser": {"kind": "geyser", "target": "db.relay1", "room": "bath1"},
        "pump": {
            "kind": "pump",
            "target": "utility.pump",
            "room": "utility",
            "level_key": "utility.tank_level",
        },
        # A room with no presence node at all, so the "no sensor, no rule"
        # refusal has something real to refuse.
        "light_bed2": {"kind": "light", "target": "sw_bed2.relay1", "room": "bed2"},
    },
}


@pytest.fixture()
def vocabulary() -> Vocabulary:
    return Vocabulary.from_config(CONFIG)


@pytest.fixture()
def interpreter(vocabulary: Vocabulary) -> Interpreter:
    return Interpreter(vocabulary)


# ------------------------------------------------------------ the boundary


#: Every name that switches something, anywhere in this codebase. ``command`` is
#: the agent's; the rest are the ESPHome client's, reachable from a client the
#: module must not have either.
ACTUATION_CALLS = frozenset(
    {
        "command",
        "send_command",
        "switch_command",
        "light_command",
        "execute_service",
        "turn_on",
        "turn_off",
        "set_state",
        "actuate",
        "publish",
    }
)


def _tree(module: Any) -> ast.Module:
    return ast.parse(inspect.getsource(module))


def test_llm_cannot_actuate() -> None:
    """No call to any actuation API exists anywhere in ``llm.py``.

    Checked against the AST rather than by running the module, because a
    runtime test proves only what it exercised. This proves the file does not
    contain the capability at all -- including inside a branch nobody has hit
    yet, a callback, or a comprehension.

    ``Action.command()`` is on the list even though it only builds a payload
    rather than sending one. A module that computed a command payload would be
    one refactor away from having somewhere to send it, and the point of the
    boundary is that there is no gradient towards crossing it.
    """
    tree = _tree(llm_module)

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = (
            func.attr
            if isinstance(func, ast.Attribute)
            else func.id
            if isinstance(func, ast.Name)
            else ""
        )
        assert name not in ACTUATION_CALLS, (
            f"llm.py calls {name}() at line {node.lineno}. The module that "
            "drafts automations must not be able to perform one: a model that "
            "can phrase a report is a model that can be argued into switching "
            "a geyser."
        )

    # ...and it holds no agent to call one on, under any name.
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr != "agent", (
                f"llm.py reads .agent at line {node.lineno}; holding an agent is "
                "holding an actuation path"
            )
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            assert node.id != "agent", "llm.py binds a name called 'agent'"

    # ...and nothing in it is registered as a module, which is what would get an
    # agent injected into it behind everybody's back.
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            assert node.name not in {"start", "on_state"}, (
                f"llm.py defines the agent module hook {node.name}(); "
                "agent.register() would then set .agent on it"
            )


def _import_closure(module_name: str) -> Set[str]:
    """Every ``veyviz_agent`` module reachable from this one, transitively.

    Walked over source rather than over ``sys.modules``, so a module another
    test happened to import first cannot make this pass by accident.
    """
    package = Path(inspect.getfile(llm_module)).parent
    seen: Set[str] = set()
    queue = [module_name]
    while queue:
        current = queue.pop()
        if current in seen:
            continue
        seen.add(current)
        path = package / f"{current}.py"
        if not path.exists():
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            found = []
            if isinstance(node, ast.Import):
                found = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                found = [base] + [f"{base}.{a.name}" for a in node.names]
            for dotted in found:
                if dotted.startswith("veyviz_agent."):
                    queue.append(dotted.split(".", 1)[1].split(".")[0])
    return seen


def test_no_import_reaches_the_agent() -> None:
    """Not directly, and not through anything ``llm.py`` imports either.

    A ban on the direct import would be trivially defeated by importing
    something that imports it: an agent one attribute deep is still an agent.
    """
    closure = _import_closure("llm")
    assert "agent" not in closure, (
        f"llm.py transitively imports veyviz_agent.agent via {sorted(closure)}"
    )
    assert "llm" in closure and "rules" in closure  # the walk really walked


def test_llm_imports_nothing_that_could_leave_the_house() -> None:
    """No network client, and no simulator."""
    forbidden = {
        "socket",
        "http",
        "urllib",
        "requests",
        "httpx",
        "aiohttp",
        "ssl",
        "subprocess",
        "sim",
    }
    for node in ast.walk(_tree(llm_module)):
        if isinstance(node, ast.Import):
            names = [alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [(node.module or "").split(".")[0]]
        else:
            continue
        for name in names:
            assert name not in forbidden, f"llm.py imports {name}"


def test_llm_never_reads_wall_time() -> None:
    """A proposal is a statement about what should happen, not about now."""
    for node in ast.walk(_tree(llm_module)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in {"now", "utcnow", "today", "sleep", "monotonic"}, (
                f"llm.py calls {node.func.attr}() at line {node.lineno}"
            )


def test_apply_refuses_at_runtime(interpreter: Interpreter) -> None:
    """The function a maintainer would reach for says no, and says why."""
    proposal = interpreter.interpret("switch the bedroom fan on when it is hot")
    with pytest.raises(ActuationDenied, match="rules.RuleEngine"):
        llm_module.apply(proposal)


def test_a_proposal_is_inert(interpreter: Interpreter) -> None:
    """No ``apply``, no callables, and it survives a round trip through JSON.

    If a proposal could act on itself the approval step would be decorative, and
    if it could not be serialised it could not be shown on a phone before being
    agreed to.
    """
    proposal = interpreter.interpret("turn the living room light on")
    assert isinstance(proposal, Proposal)
    assert not hasattr(proposal, "apply")
    encoded = json.dumps(proposal.rule)
    assert json.loads(encoded) == proposal.rule
    assert not any(callable(v) for v in proposal.rule.values())


# ------------------------------------------------------------- the refusals


def test_a_socket_is_refused_with_a_reason(interpreter: Interpreter) -> None:
    """Not "unsupported": the actual reason, in words a customer can act on."""
    with pytest.raises(CannotAutomate) as raised:
        interpreter.interpret("switch the living room socket on when I get home")
    assert "immersion rod" in raised.value.reason
    assert interpreter.reply("switch the living room socket on") == raised.value.reason


def test_the_pooja_lamp_is_refused(interpreter: Interpreter) -> None:
    """"Pooja lamp" contains "lamp"; resolving it to a light would automate a shrine."""
    with pytest.raises(CannotAutomate) as raised:
        interpreter.interpret("turn the pooja lamp on at 6 pm and off at midnight")
    assert "shrine" in raised.value.reason


def test_a_socket_cannot_be_reached_through_a_light_rule(vocabulary: Vocabulary) -> None:
    """Even a draft handed in directly, claiming the wrong kind, is refused.

    This is the dangerous version: not a sentence the parser mishandled, but a
    structured draft -- the shape a hosted model would return -- pointed at the
    channel the socket is on.
    """
    binding = vocabulary.binding("socket_living")
    assert binding is not None
    draft = Draft(load="socket_living", kind=LoadKind.LIGHT, room="living")
    with pytest.raises(CannotAutomate, match="immersion rod"):
        llm_module.propose(draft, binding)


def test_a_light_without_a_lux_sensor_is_refused(interpreter: Interpreter) -> None:
    """No daylight check available means no light rule offered, not one without."""
    with pytest.raises(CannotAutomate) as raised:
        interpreter.interpret("switch the guest room light on when somebody is there")
    assert "daylight" in raised.value.reason


def test_a_fan_dwell_that_admits_a_walk_through_is_refused(
    interpreter: Interpreter,
) -> None:
    """The engine's own validation rejects it, and the reason is passed through."""
    with pytest.raises(CannotAutomate) as raised:
        interpreter.interpret(
            "switch the bedroom fan on after 30 seconds when it is above 29 degrees"
        )
    assert "walk-through" in raised.value.reason


def test_an_ambiguous_room_is_a_question(interpreter: Interpreter) -> None:
    """Two fans in the house means this is a question, not a coin toss."""
    with pytest.raises(CannotAutomate) as raised:
        interpreter.interpret("turn the fan on when it is hot")
    assert "Which room" in raised.value.reason
    assert "bed1" in raised.value.reason and "living" in raised.value.reason


def test_two_bare_numbers_are_refused_rather_than_guessed(
    interpreter: Interpreter,
) -> None:
    """Silence beats a wrong number, thresholds included."""
    with pytest.raises(CannotAutomate, match="more than one number"):
        interpreter.interpret(
            "switch the bedroom fan on above 29 and below 40"
        )


def test_a_negation_is_answered_with_the_hold(interpreter: Interpreter) -> None:
    """"Never do this" wants a hold, which works with the hub unplugged."""
    reply = interpreter.reply("never switch the bedroom fan on by yourself")
    assert "three times" in reply
    assert "does not need me to be running" in reply


def test_an_unknown_load_is_admitted_not_invented(interpreter: Interpreter) -> None:
    with pytest.raises(CannotAutomate, match="could not tell"):
        interpreter.interpret("do something clever about the weather")


# ------------------------------------------------------------- the proposals


def test_a_light_proposal_keeps_the_daylight_check(interpreter: Interpreter) -> None:
    """The customer never mentioned daylight. The policy adds it anyway.

    This is the whole safety argument for building proposals with the engine's
    own rule builder: the sentence cannot leave out the part that stops a lamp
    coming on at noon, because the sentence does not get to choose the shape.
    """
    proposal = interpreter.interpret("put the living room light on when we are in")
    kinds = [c["type"] for c in proposal.rule["conditions"]]
    assert "LuxBelow" in kinds
    assert "Occupied" in kinds
    assert "daylight" in proposal.explanation


def test_a_fan_proposal_keeps_the_dwell(interpreter: Interpreter) -> None:
    proposal = interpreter.interpret("switch the bedroom fan on when it gets hot")
    dwell = [c for c in proposal.rule["conditions"] if c["type"] == "DwellAtLeast"]
    assert dwell and dwell[0]["seconds"] >= 180.0
    assert "walk-through" in proposal.explanation


def test_the_number_in_the_sentence_reaches_the_rule(interpreter: Interpreter) -> None:
    proposal = interpreter.interpret(
        "switch the bedroom fan on when it goes above 29 degrees"
    )
    temperature = [
        c for c in proposal.rule["conditions"] if c["type"] == "TemperatureAbove"
    ]
    assert temperature and temperature[0]["value"] == 29.0


def test_a_bare_number_is_attributed_and_the_assumption_is_shown(
    interpreter: Interpreter,
) -> None:
    """Attributed to the only threshold a fan rule has, and said out loud."""
    proposal = interpreter.interpret("bedroom fan on when it is above 29")
    temperature = [
        c for c in proposal.rule["conditions"] if c["type"] == "TemperatureAbove"
    ]
    assert temperature and temperature[0]["value"] == 29.0
    assert "degrees Celsius" in proposal.explanation


def test_the_outdoor_light_is_not_offered_a_lux_sensor(
    interpreter: Interpreter,
) -> None:
    """Dusk to dawn from lat/lon, never a photocell -- even if asked nicely."""
    proposal = interpreter.interpret("put the outdoor light on when it gets dark")
    kinds = [c["type"] for c in proposal.rule["conditions"]]
    assert kinds == ["SolarNight"]
    assert not any("illuminance" in entity for entity in proposal.rule["entities"])


def test_a_geyser_window_comes_from_the_sentence(interpreter: Interpreter) -> None:
    proposal = interpreter.interpret("run the geyser between 5:30 and 7:00")
    window = [c for c in proposal.rule["conditions"] if c["type"] == "Between"]
    assert window and window[0]["start"] == "05:30" and window[0]["end"] == "07:00"


def test_five_thirty_am_is_one_time_not_two(vocabulary: Vocabulary) -> None:
    """A regression: the bare-hour pass must not also read "30 am"."""
    draft, binding = Interpreter(vocabulary).draft("geyser at 5:30 am")
    assert draft.start == dtime(5, 30)
    assert draft.end is None
    assert binding.load == "geyser"


def test_malayalam_is_understood(interpreter: Interpreter) -> None:
    """Malayalam script, and the code-switched form people actually speak."""
    for utterance in ("ബെഡ്റൂം ഫാൻ ഓൺ ചെയ്യണം", "bedroom ഫാൻ on cheyyanam"):
        proposal = interpreter.interpret(utterance)
        assert proposal.rule["load"] == "fan_bed1"
        assert proposal.rule["target"] == "sw_bed1.relay2"


def test_confidence_is_lower_when_less_was_heard(interpreter: Interpreter) -> None:
    """A guessed room and no numbers must not look like a confident reading."""
    sure = interpreter.interpret("bedroom fan on above 29 degrees")
    # No room said, no number said, and the load named by a synonym rather than
    # by its own name: the match was inferred from there being only one motor in
    # the house, which is a guess even when it is a good one.
    vague = interpreter.interpret("automate the motor")
    assert sure.confidence == 1.0
    assert vague.confidence < sure.confidence
    assert "read it before you agree" in render_proposal(vague)


def test_the_rendering_says_what_it_will_never_do(interpreter: Interpreter) -> None:
    """An approval screen that omits the shape of the rule is not approval."""
    text = render_proposal(interpreter.interpret("run the pump when the tank is low"))
    assert "tank level only" in text
    assert "Nothing happens until you approve it" in text


# ----------------------------------------------------------------- approval


def test_rebuild_produces_the_rule_the_customer_read(
    interpreter: Interpreter, vocabulary: Vocabulary
) -> None:
    """What gets installed is derived from what was shown, not from a cache."""
    proposal = interpreter.interpret(
        "switch the bedroom fan on when it goes above 29 degrees"
    )
    rule = rebuild(proposal, vocabulary)
    assert rule.name == proposal.rule["name"]
    assert rule.target == proposal.rule["target"]
    assert rule.explain() == proposal.rule["explain"]
    # And the engine accepts it, which is the only thing that ever will.
    engine = RuleEngine(bindings=vocabulary.bindings)
    engine.add(rule)
    assert engine.rule(rule.name) is rule


def test_rebuilding_a_proposal_with_no_draft_refuses(vocabulary: Vocabulary) -> None:
    """A proposal from somewhere else is not rebuilt from guesswork."""
    forged = Proposal(title="x", explanation="y", rule={"name": "whatever"})
    with pytest.raises(CannotAutomate, match="no draft"):
        rebuild(forged, vocabulary)


def test_a_proposal_replaces_rather_than_races(interpreter: Interpreter) -> None:
    """Two rules on one relay is a light that flickers and a fault nobody finds."""
    proposal = interpreter.interpret("bedroom fan on above 29 degrees")
    assert proposal.rule["replaces"] == proposal.rule["name"]


def test_site_latitude_reaches_the_outdoor_rule() -> None:
    """The sun's position is not a matter of opinion, but it is a matter of place."""
    config = dict(CONFIG)
    config["site"] = {"latitude": 11.25, "longitude": 75.78}
    vocabulary = Vocabulary.from_config(config)
    proposal = Interpreter(vocabulary).interpret("outdoor light on at night")
    solar = proposal.rule["conditions"][0]
    assert solar["type"] == "SolarNight"
    assert solar["latitude"] == 11.25


def test_thresholds_are_the_only_thing_a_draft_can_move() -> None:
    """The draft's fields are a subset of the engine's threshold fields.

    Checked structurally rather than by inspection, so a new draft field that
    is not a policy threshold fails here rather than at approval time in a
    customer's house.
    """
    movable = {
        "lux",
        "light_grace_s",
        "corridor_brightness",
        "corridor_timeout_s",
        "fan_temperature_c",
        "fan_dwell_s",
        "fan_off_after_s",
        "ac_arrival_minutes",
        "geyser_start",
        "geyser_end",
        "pump_on_below_pct",
        "pump_off_above_pct",
    }
    assert movable <= {f.name for f in Thresholds.__dataclass_fields__.values()}


# -------------------------------------------------------------------- prose


def test_inr_groups_the_indian_way() -> None:
    """1,23,456 -- not 123,456. A bill that groups wrongly reads as somebody else's."""
    assert inr(123456.5) == "₹1,23,456.50"
    assert inr(999.0) == "₹999.00"
    assert inr(1234.0) == "₹1,234.00"


def test_an_unknown_figure_is_never_a_zero() -> None:
    """₹0 looks like good news. "Not known" looks like the truth."""
    assert inr(None) == "not known"


def test_the_report_labels_an_estimated_bill() -> None:
    """KSEB's fixed charge is unverifiable, so every total carrying that hole says so."""
    month = bill(240).as_dict()
    assert month["confidence"] == "estimated"  # the tariff module's own verdict
    prose = monthly_report_prose({"month": "June 2025", "bill": month})
    assert "(estimated)" in prose
    assert month["disclosure"] in prose


def test_the_report_withholds_an_early_projection() -> None:
    """No number at all when the projection cannot be believed.

    A day-7 extrapolation of a 60-day cycle multiplies sampling error about
    8.5x. Printing it "for information" is how it gets quoted back as a promise.
    """
    prose = monthly_report_prose(
        {
            "month": "June 2025",
            "projection": {
                "confidence": "unknown",
                "projected_units": 812.0,
                "projection_withheld_because": "only 7 of 60 days have elapsed",
            },
            "boundary": 500,
        }
    )
    assert "too early" in prose
    assert "812" not in prose


def test_the_report_names_the_real_marginal_cost() -> None:
    """~₹297 at the 250 boundary, not the ₹500-800 the calculator sites quote."""
    units = 240
    boundary = next_boundary(units)
    cost = crossing_cost(units)
    assert boundary == 250 and cost is not None
    prose = monthly_report_prose(
        {
            "month": "June 2025",
            "projection": {
                "confidence": "measured",
                "projected_units": 268.0,
                "projection_low_units": 259.0,
            },
            "boundary": boundary,
            "crossing_cost_inr": float(cost),
        }
    )
    assert "re-rates the whole month" in prose
    assert inr(float(cost)) in prose
    assert 250.0 < float(cost) < 350.0


def test_the_report_does_not_warn_when_the_low_end_clears_the_boundary() -> None:
    prose = monthly_report_prose(
        {
            "projection": {
                "confidence": "measured",
                "projected_units": 240.0,
                "projection_low_units": 210.0,
            },
            "boundary": 250,
        }
    )
    assert "on course to stay under" in prose
    assert "re-rates" not in prose


def test_the_report_speaks_in_rupees_not_kwh() -> None:
    """Customers reason in rupees. The translation is ours to do, not theirs."""
    prose = monthly_report_prose(
        {"month": "June 2025", "bill": bill(180).as_dict(), "pushes_used": 1, "pushes_allowed": 2}
    )
    assert "₹" in prose
    assert "kwh" not in prose.lower()


def test_a_quiet_month_says_so_rather_than_saying_nothing() -> None:
    prose = monthly_report_prose({"month": "June 2025", "appliances": []})
    assert "Nothing in the house is behaving oddly" in prose


def test_a_flagged_appliance_carries_its_confidence() -> None:
    prose = monthly_report_prose(
        {
            "appliances": [
                {
                    "label": "Fridge",
                    "message": "drawing about 20% more than usual",
                    "confidence": "estimated",
                }
            ]
        }
    )
    assert "Fridge: drawing about 20% more than usual (estimated)" in prose


def test_a_missing_section_is_omitted_not_invented() -> None:
    """An empty report is short. It is not full of zeroes."""
    assert monthly_report_prose({}) == ""


def test_a_phraser_can_change_the_words_but_not_the_numbers() -> None:
    """The rounding, labelling and disclosure happen before the phraser sees it."""

    class Shouty(TemplatePhraser):
        language = "en"

        def sentence(self, key: str, **values: Any) -> str:
            return super().sentence(key, **values).upper()

    month = bill(240).as_dict()
    prose = monthly_report_prose({"bill": month}, phraser=Shouty())
    assert prose == prose.upper()
    assert inr(month["total_inr"]).upper() in prose
