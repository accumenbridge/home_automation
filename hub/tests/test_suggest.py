"""Tests for :mod:`veyviz_agent.suggest`.

The module's whole claim is "proposes, never acts unasked", so the file is
organised around the three ways that claim could be false:

* it could act -- ``test_suggest_never_actuates`` reads the AST, and
  ``test_a_fortnight_of_watching_switches_nothing`` watches every fake device
  for a command that never comes;
* it could propose something the policy table forbids --
  ``test_a_socket_is_never_proposed`` drives ten days of somebody switching a
  socket on at the same time every evening, which is exactly the pattern a
  naive detector would love, and asserts the answer is a recorded refusal;
* it could act *unasked* -- ``test_approval_is_the_only_path_to_a_live_rule``
  checks the engine is still empty until somebody says yes.

The rest is about the thing it exists for: learning the household's own
threshold rather than defending the one we shipped.

No test reads wall time. :class:`FakeClock` is a discrete-event scheduler, and a
fortnight of behaviour runs in about a millisecond.
"""

from __future__ import annotations

import ast
import heapq
import inspect
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

from veyviz_agent import suggest as suggest_module
from veyviz_agent.agent import VeyvizAgent
from veyviz_agent.clock import IST
from veyviz_agent.llm import Vocabulary
from veyviz_agent.notify import NotifyModule
from veyviz_agent.rules import (
    LoadKind,
    RuleEngine,
    default_rules,
    load_bindings,
)
from veyviz_agent.store import Store
from veyviz_agent.suggest import (
    DISMISSED_CONFIG_KEY,
    OBSERVATION_EVENT,
    Evidence,
    SuggestModule,
)
from veyviz_agent.types import AlertTier

#: A Tuesday, so a fortnight of "most days" does not straddle anything odd.
START = datetime(2025, 6, 10, 6, 0, tzinfo=IST)
DAY = timedelta(days=1)

CONFIG: Dict[str, Any] = {
    "sensors": {"living": "presence_living", "bed1": "presence_bed1"},
    "loads": {
        "light_living": {"kind": "light", "target": "sw_living.relay1", "room": "living"},
        "fan_bed1": {"kind": "fan", "target": "sw_bed1.relay2", "room": "bed1"},
        "socket_living": {"kind": "socket", "target": "sw_living.relay3", "room": "living"},
        "pooja_lamp": {
            "kind": "pooja_lamp",
            "target": "sw_living.relay4",
            "room": "living",
        },
        "geyser": {"kind": "geyser", "target": "db.relay1", "room": "bath1"},
    },
}

#: The household's own light level: they reach for the lamp well before the
#: shipped 300 lx threshold would.
HOUSE_LUX = 180.0
HOUSE_TEMP_C = 29.5


# ---------------------------------------------------------------------- clock


class _Timer:
    __slots__ = ("callback", "period", "cancelled", "name")

    def __init__(
        self, callback: Callable[[], None], period: Optional[float], name: str
    ) -> None:
        self.callback = callback
        self.period = period
        self.cancelled = False
        self.name = name


class FakeClock:
    """Discrete-event virtual time satisfying :class:`veyviz_agent.clock.Clock`."""

    def __init__(self, start: datetime) -> None:
        self._now = start
        self._heap: List[Tuple[datetime, int, _Timer]] = []
        self._seq = 0

    @property
    def now(self) -> datetime:
        return self._now

    def every(
        self, period: float, callback: Callable[[], None], *, name: str = ""
    ) -> _Timer:
        return self._schedule(period, callback, period, name)

    def after(
        self, delay: float, callback: Callable[[], None], *, name: str = ""
    ) -> _Timer:
        return self._schedule(delay, callback, None, name)

    def cancel(self, handle: Any) -> None:
        if handle is not None:
            handle.cancelled = True

    def _schedule(
        self,
        delay: float,
        callback: Callable[[], None],
        period: Optional[float],
        name: str,
    ) -> _Timer:
        timer = _Timer(callback, period, name)
        self._seq += 1
        heapq.heappush(
            self._heap, (self._now + timedelta(seconds=delay), self._seq, timer)
        )
        return timer

    def advance(self, seconds: float) -> None:
        target = self._now + timedelta(seconds=seconds)
        while self._heap and self._heap[0][0] <= target:
            when, _seq, timer = heapq.heappop(self._heap)
            self._now = when
            if timer.cancelled:
                continue
            timer.callback()
            if timer.period is not None and not timer.cancelled:
                self._seq += 1
                heapq.heappush(
                    self._heap,
                    (when + timedelta(seconds=timer.period), self._seq, timer),
                )
        self._now = target

    def advance_to(self, when: datetime) -> None:
        self.advance((when - self._now).total_seconds())


# --------------------------------------------------------------------- devices


@dataclass(frozen=True)
class _Update:
    """The shape ``VeyvizAgent._on_state`` unpacks from a device push."""

    object_id: str
    state: Any


class FakeClient:
    """One device, with the surface the agent binds against.

    Real enough that the agent's own fan-out is exercised: the test pushes a
    state on a device and the module hears about it the way it would in a house,
    rather than having ``on_state`` called for it.
    """

    def __init__(self, entities: Dict[str, str]) -> None:
        self.entities = dict(entities)
        self.states: Dict[str, Any] = {}
        self.commands: List[Tuple[str, Dict[str, Any]]] = []
        self.connected = True
        self._subscribers: List[Callable[[_Update], None]] = []

    def list_entities(self) -> List[Dict[str, str]]:
        return [{"object_id": oid, "kind": kind} for oid, kind in self.entities.items()]

    def on_state(self, callback: Callable[[_Update], None]) -> None:
        self._subscribers.append(callback)

    def state_of(self, object_id: str) -> Any:
        return self.states.get(object_id)

    def send_command(self, object_id: str, **command: Any) -> None:
        self.commands.append((object_id, dict(command)))

    def set(self, object_id: str, state: Any) -> None:
        """Set a value without announcing it -- a sensor the hub reads on demand."""
        self.states[object_id] = state

    def push(self, object_id: str, state: Any) -> None:
        self.states[object_id] = state
        for callback in list(self._subscribers):
            callback(_Update(object_id, state))


# --------------------------------------------------------------------- harness


class Harness:
    """An agent, a store, fake devices and the suggest module."""

    def __init__(
        self,
        *,
        start: datetime = START,
        store: Optional[Store] = None,
        engine: Any = None,
        notify: Any = None,
        **settings: Any,
    ) -> None:
        self.clock = FakeClock(start)
        self.store = Store() if store is None else store
        self.agent = VeyvizAgent(site="test", clock=self.clock, store=self.store)
        self.clients: Dict[str, FakeClient] = {
            "sw_living": FakeClient(
                {"relay1": "switch", "relay3": "switch", "relay4": "switch"}
            ),
            "sw_bed1": FakeClient({"relay2": "switch"}),
            "db": FakeClient({"relay1": "switch"}),
            "presence_living": FakeClient(
                {"illuminance": "sensor", "temperature": "sensor"}
            ),
            "presence_bed1": FakeClient(
                {"illuminance": "sensor", "temperature": "sensor"}
            ),
        }
        self.clients["presence_living"].set("illuminance", HOUSE_LUX)
        self.clients["presence_bed1"].set("temperature", HOUSE_TEMP_C)

        self.vocabulary = Vocabulary.from_config(CONFIG)
        self.module = SuggestModule(self.vocabulary, **settings)
        if notify is not None:
            self.agent.register("notify", notify)
        if engine is not None:
            self.agent.register("rules", engine)
        self.agent.register("suggest", self.module)
        self.agent.attach(clients=self.clients)

    # -------------------------------------------------------------- driving

    def switch_on(self, key: str) -> None:
        """Somebody presses a switch. The device reports it, as one would."""
        device, _, object_id = key.partition(".")
        self.clients[device].push(object_id, True)

    def switch_off(self, key: str) -> None:
        device, _, object_id = key.partition(".")
        self.clients[device].push(object_id, False)

    def daily(self, key: str, days: int, *, at_hour: int = 19, minute: int = 0) -> None:
        """Switch it on by hand at about the same time, ``days`` days running."""
        for _ in range(days):
            target = self.clock.now.replace(
                hour=at_hour, minute=minute, second=0, microsecond=0
            )
            if target <= self.clock.now:
                target += DAY
            self.clock.advance_to(target)
            self.switch_on(key)
            self.clock.advance(3600.0)
            self.switch_off(key)

    def offered(self) -> Tuple[Any, ...]:
        """Every open suggestion, after a refresh.

        The module's own six-hour timer fires while a test walks the clock
        forward, so a suggestion is usually already open before the test asks.
        That is the realistic path -- nobody presses "look again" in a house --
        and reading the open set rather than the return of one refresh is what
        makes these tests independent of which tick noticed first.
        """
        self.module.refresh()
        return self.module.suggestions()

    @property
    def commands(self) -> List[Tuple[str, Dict[str, Any]]]:
        """Everything sent to any device, ever."""
        return [
            (f"{name}.{oid}", command)
            for name, client in self.clients.items()
            for oid, command in client.commands
        ]


@pytest.fixture()
def harness() -> Harness:
    return Harness(min_days=5)


# ------------------------------------------------------------------- the AST


def test_suggest_never_actuates() -> None:
    """A pattern detector must not be a second actuation path.

    Read off the AST rather than from a run: the module has branches that only
    fire after a fortnight of a particular shape of behaviour, and a runtime
    test covers the ones it happened to reach.
    """
    tree = ast.parse(inspect.getsource(suggest_module))
    forbidden = {
        "command",
        "send_command",
        "switch_command",
        "execute_service",
        "turn_on",
        "turn_off",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in forbidden, (
                f"suggest.py calls {node.func.attr}() at line {node.lineno}; "
                "suggestions are proposed, never performed"
            )


def test_suggest_never_reads_wall_time() -> None:
    """The rolling window is only rolling if its clock can be moved."""
    tree = ast.parse(inspect.getsource(suggest_module))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in {"utcnow", "today", "sleep", "monotonic"}, (
                f"suggest.py calls {node.func.attr}() at line {node.lineno}"
            )


def test_suggest_imports_no_network_and_no_simulator() -> None:
    tree = ast.parse(inspect.getsource(suggest_module))
    forbidden = {"socket", "http", "urllib", "requests", "httpx", "aiohttp", "sim"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [(node.module or "").split(".")[0]]
        else:
            continue
        for name in names:
            assert name not in forbidden, f"suggest.py imports {name}"


# ------------------------------------------------------------- the watching


def test_a_fortnight_of_switching_becomes_a_suggestion(harness: Harness) -> None:
    """Six evenings of reaching for the same lamp is a habit worth offering to keep."""
    harness.daily("sw_living.relay1", 6)
    offered = harness.offered()

    assert [s.pattern.load for s in offered] == ["light_living"]
    suggestion = offered[0]
    assert suggestion.evidence is Evidence.HABIT
    # The suggestion carries the evidence as it stood when it was made -- the
    # six-hour timer noticed on the fifth evening -- while the module keeps
    # counting behind it.
    assert suggestion.pattern.days_seen >= harness.module.min_days
    assert harness.module.pattern("light_living").days_seen == 6
    assert 0.0 < suggestion.proposal.confidence < 1.0  # never certainty


def test_a_fortnight_of_watching_switches_nothing(harness: Harness) -> None:
    """The headline claim, checked against every device in the house."""
    harness.daily("sw_living.relay1", 10)
    harness.module.refresh()
    assert harness.module.suggestions()  # it did have an opinion
    assert harness.commands == []  # and it kept it to itself


def test_three_days_is_a_coincidence_not_a_habit(harness: Harness) -> None:
    """Below the threshold there is no suggestion, and no half-formed one either."""
    harness.daily("sw_living.relay1", 3)
    assert harness.module.refresh() == ()
    assert harness.module.suggestions() == ()
    assert harness.module.patterns()[0].days_seen == 3  # it is still watching


def test_the_window_really_rolls() -> None:
    """A household that changed its habits in March is not argued with about February."""
    harness = Harness(min_days=99)  # high enough that nothing is ever suggested
    harness.daily("sw_living.relay1", 6)
    assert len(harness.module.observations("light_living")) == 6

    harness.clock.advance(20 * 86400.0)
    harness.module.refresh()
    assert harness.module.observations("light_living") == ()
    assert harness.module.patterns() == ()


def test_our_own_automations_are_not_learned_from() -> None:
    """Learning from our own rules is how a threshold walks away from the household.

    The engine commands the channel, the relay reports back that it is on, and
    that echo must not be read as a person expressing a preference -- otherwise
    every automation slowly reinforces itself into whatever it happened to do
    first.
    """

    class StubEngine:
        """Just the three things ``suggest`` duck-types off a rule engine."""

        rules: Tuple[Any, ...] = ()

        def __init__(self) -> None:
            self.log: List[Any] = []

        def add(self, rule: Any) -> Any:  # pragma: no cover - not exercised here
            return rule

        def remove(self, name: str) -> None:  # pragma: no cover
            return None

        def commands_to(self, target: str) -> Tuple[Any, ...]:
            return tuple(f for f in self.log if f.target == target)

        def note(self, target: str, at: datetime) -> None:
            self.log.append(_Firing(target=target, at=at))

    engine = StubEngine()
    harness = Harness(min_days=5, engine=engine)
    for _ in range(8):
        target = harness.clock.now.replace(hour=19, minute=0, second=0, microsecond=0)
        if target <= harness.clock.now:
            target += DAY
        harness.clock.advance_to(target)
        engine.note("sw_living.relay1", harness.clock.now)
        harness.switch_on("sw_living.relay1")
        harness.clock.advance(3600.0)
        harness.switch_off("sw_living.relay1")

    assert harness.module.observations("light_living") == ()
    assert harness.module.refresh() == ()


@dataclass(frozen=True)
class _Firing:
    """The two fields ``suggest`` reads off a rule engine's firing log."""

    target: str
    at: datetime


# ------------------------------------------------------------- the refusals


def test_a_socket_is_never_proposed(harness: Harness) -> None:
    """The pattern a naive detector would love, and the answer is still no.

    Ten evenings, same hour, same socket. There is no filter rejecting this: a
    socket rule cannot be constructed at all, so what comes back is a recorded
    refusal the app can show -- "considered, and deliberately not automated" --
    rather than silence a customer would read as an oversight.
    """
    harness.daily("sw_living.relay3", 10)
    harness.module.refresh()

    assert harness.module.suggestions() == ()
    assert "socket_living" in harness.module.refusals
    assert "immersion rod" in harness.module.refusals["socket_living"]
    assert harness.module.snapshot()["not_automated"]["socket_living"]
    # ...and it is still counted, so the app can say what it saw.
    assert harness.module.pattern("socket_living").days_seen == 10


def test_the_pooja_lamp_is_never_proposed(harness: Harness) -> None:
    harness.daily("sw_living.relay4", 12)
    harness.module.refresh()
    assert harness.module.suggestions() == ()
    assert "shrine" in harness.module.refusals["pooja_lamp"]


# ------------------------------------------------------------- the learning


def test_the_households_own_threshold_is_what_is_offered(harness: Harness) -> None:
    """They reach for the lamp at 180 lx. We shipped 300. Offer theirs."""
    harness.daily("sw_living.relay1", 7)
    suggestion = harness.offered()[0]

    lux = [
        c
        for c in suggestion.proposal.rule["conditions"]
        if c["type"] == "LuxBelow"
    ]
    assert lux and lux[0]["value"] == HOUSE_LUX
    assert "180 lux" in suggestion.proposal.explanation


def test_the_learned_fan_temperature_is_offered(harness: Harness) -> None:
    harness.daily("sw_bed1.relay2", 6, at_hour=14)
    suggestion = next(s for s in harness.offered() if s.pattern.load == "fan_bed1")
    temperature = [
        c
        for c in suggestion.proposal.rule["conditions"]
        if c["type"] == "TemperatureAbove"
    ]
    assert temperature and temperature[0]["value"] == HOUSE_TEMP_C
    # And the policy's own dwell survives the customer's threshold.
    dwell = [
        c
        for c in suggestion.proposal.rule["conditions"]
        if c["type"] == "DwellAtLeast"
    ]
    assert dwell and dwell[0]["seconds"] >= 180.0


def test_a_geyser_window_is_learned_and_rounded(harness: Harness) -> None:
    """05:37 becomes 05:35. False precision in a schedule reads as a bug."""
    harness.daily("db.relay1", 6, at_hour=5, minute=37)
    suggestion = next(s for s in harness.offered() if s.pattern.load == "geyser")
    window = [
        c for c in suggestion.proposal.rule["conditions"] if c["type"] == "Between"
    ]
    assert window and window[0]["start"] == "05:35"


def test_a_missing_sensor_reading_is_not_recorded_as_zero(harness: Harness) -> None:
    """A dead lux sensor must not teach the house that lamps go on in the dark."""
    harness.clients["presence_living"].set("illuminance", None)
    harness.daily("sw_living.relay1", 6)
    pattern = harness.module.pattern("light_living")
    assert pattern is not None
    assert pattern.ambient is None
    # ...so the shipped threshold is what gets offered, and it says so.
    suggestion = harness.offered()[0]
    lux = [
        c for c in suggestion.proposal.rule["conditions"] if c["type"] == "LuxBelow"
    ]
    assert lux and lux[0]["value"] == 300.0
    assert "standard rule" in suggestion.proposal.explanation


def test_a_refinement_below_the_margin_is_not_offered() -> None:
    """A feed of suggestions that change nothing is a feed nobody opens."""
    bindings = load_bindings(CONFIG)
    engine = RuleEngine(default_rules(bindings), bindings=bindings)
    harness = Harness(min_days=5, engine=engine, refine_margin=0.2)
    # 290 lx against the shipped 300 is a 3% move: real, and not worth asking.
    harness.clients["presence_living"].set("illuminance", 290.0)
    harness.daily("sw_living.relay1", 8)
    assert harness.module.refresh() == ()


def test_a_refinement_above_the_margin_is_offered() -> None:
    bindings = load_bindings(CONFIG)
    engine = RuleEngine(default_rules(bindings), bindings=bindings)
    harness = Harness(min_days=5, engine=engine, refine_margin=0.2)
    harness.daily("sw_living.relay1", 8)  # the house's own 180 lx
    assert [s.evidence for s in harness.offered()] == [Evidence.REFINEMENT]


# ------------------------------------------------------------- the approval


def test_approval_is_the_only_path_to_a_live_rule() -> None:
    """Nothing is loaded until a person says yes, and then exactly one thing is."""
    bindings = load_bindings(CONFIG)
    engine = RuleEngine(bindings=bindings)  # deliberately empty
    harness = Harness(min_days=5, engine=engine)
    harness.daily("sw_living.relay1", 6)
    suggestion = harness.offered()[0]

    assert engine.rules == ()  # still nothing, after the suggestion exists

    rule = harness.module.approve(suggestion.id)
    assert engine.rule(rule.name) is rule
    assert rule.load_kind is LoadKind.LIGHT
    assert harness.module.suggestions() == ()  # answered, so no longer open
    # ...and approving still did not switch anything.
    assert harness.commands == []


def test_approval_replaces_rather_than_races() -> None:
    """Two rules on one relay is a light that flickers and a fault nobody finds."""
    bindings = load_bindings(CONFIG)
    engine = RuleEngine(default_rules(bindings), bindings=bindings)
    harness = Harness(min_days=5, engine=engine)
    before = len(engine.rules)
    harness.daily("sw_living.relay1", 8)
    suggestion = harness.offered()[0]

    rule = harness.module.approve(suggestion.id)
    assert len(engine.rules) == before
    assert engine.rule(rule.name) is rule
    lux = [c for c in rule.conditions if type(c).__name__ == "LuxBelow"]
    assert lux and lux[0].value == HOUSE_LUX


def test_approving_something_that_was_never_offered_is_an_error(
    harness: Harness,
) -> None:
    with pytest.raises(KeyError):
        harness.module.approve("light_living.presence_light")


def test_a_dismissal_stops_the_nagging(harness: Harness) -> None:
    harness.daily("sw_living.relay1", 6)
    suggestion = harness.offered()[0]

    assert harness.module.dismiss(suggestion.id, reason="we like doing it ourselves")
    assert harness.module.suggestions() == ()

    harness.daily("sw_living.relay1", 6)
    assert harness.offered() == ()
    assert "light_living" in harness.module.dismissed()


def test_a_dismissal_expires_rather_than_being_forever(harness: Harness) -> None:
    """A no in June is not a no in September; habits and houses change."""
    harness.daily("sw_living.relay1", 6)
    harness.module.dismiss(harness.offered()[0].id)

    harness.clock.advance(61 * 86400.0)
    harness.daily("sw_living.relay1", 6)
    assert harness.offered()
    assert harness.module.dismissed() == {}


def test_a_dismissal_survives_a_reboot() -> None:
    """Otherwise every power cut re-asks a question already answered."""
    store = Store()
    first = Harness(min_days=5, store=store)
    first.daily("sw_living.relay1", 6)
    first.module.dismiss(first.offered()[0].id, reason="no thanks")
    assert store.get_config(DISMISSED_CONFIG_KEY)

    second = Harness(min_days=5, store=store, start=first.clock.now)
    assert "light_living" in second.module.dismissed()
    assert second.offered() == ()


# ------------------------------------------------------------ the durability


def test_the_window_survives_a_reboot() -> None:
    """Kerala has power cuts. A fortnight of learning must not restart with each."""
    store = Store()
    first = Harness(min_days=5, store=store)
    first.daily("sw_living.relay1", 6)
    assert len(first.module.observations("light_living")) == 6
    assert len(store.events(OBSERVATION_EVENT)) == 6

    second = Harness(min_days=5, store=store, start=first.clock.now)
    restored = second.module.observations("light_living")
    assert len(restored) == 6
    assert [o.ambient for o in restored] == [HOUSE_LUX] * 6
    # ...and the restored window is enough to have an opinion straight away.
    assert second.offered()


def test_a_reboot_does_not_resurrect_expired_observations() -> None:
    store = Store()
    first = Harness(min_days=99, store=store)
    first.daily("sw_living.relay1", 6)

    later = first.clock.now + timedelta(days=30)
    second = Harness(min_days=5, store=store, start=later)
    assert second.module.observations() == ()


# ------------------------------------------------------------ the announcing


def test_a_suggestion_is_logged_and_never_pushed() -> None:
    """A hub that interrupted you to offer help would be its own worst argument.

    INFORMATIONAL by policy, which ``notify.py`` never pushes at any volume for
    any reason -- so the two pushes a month the hub is allowed stay available
    for something the customer would actually want woken for.
    """

    class RecordingPusher:
        def __init__(self) -> None:
            self.sent: List[Any] = []

        def send(self, notification: Any) -> bool:
            self.sent.append(notification)
            return True

    pusher = RecordingPusher()
    harness = Harness(min_days=5, notify=NotifyModule(pusher=pusher))
    harness.daily("sw_living.relay1", 6)
    harness.module.refresh()

    alerts = harness.agent.alerts_of("suggestion")
    assert len(alerts) == 1
    assert alerts[0]["tier"] == AlertTier.INFORMATIONAL.value
    assert pusher.sent == []


def test_the_same_suggestion_is_not_announced_twice(harness: Harness) -> None:
    harness.daily("sw_living.relay1", 6)
    harness.module.refresh()
    harness.module.refresh()
    harness.module.refresh()
    assert len(harness.agent.alerts_of("suggestion")) == 1


def test_the_snapshot_says_what_is_being_watched_and_what_never_will_be(
    harness: Harness,
) -> None:
    harness.daily("sw_living.relay1", 6)
    harness.daily("sw_living.relay3", 6)
    harness.module.refresh()

    snapshot = harness.module.snapshot()
    assert snapshot["window_days"] == 14.0
    assert {p["load"] for p in snapshot["patterns"]} == {"light_living", "socket_living"}
    assert [s["pattern"]["load"] for s in snapshot["suggestions"]] == ["light_living"]
    assert "socket_living" in snapshot["not_automated"]


def test_a_module_with_no_agent_does_nothing_rather_than_guessing() -> None:
    """An unregistered module has no clock, and must not reach for one."""
    module = SuggestModule(Vocabulary.from_config(CONFIG))
    assert module.refresh() == ()
    assert module.observations() == ()
    module.on_state("sw_living.relay1", True)
    assert module.observations() == ()


def test_only_rising_edges_are_evidence(harness: Harness) -> None:
    """Switching something off is not a request to have it automated."""
    for _ in range(8):
        harness.clock.advance(3600.0)
        harness.switch_off("sw_living.relay1")
    assert harness.module.observations() == ()


def test_a_repeat_of_the_same_state_is_not_a_second_press(harness: Harness) -> None:
    """Devices re-publish. A re-publish is not somebody pressing a switch again."""
    harness.switch_on("sw_living.relay1")
    for _ in range(5):
        harness.clock.advance(60.0)
        harness.switch_on("sw_living.relay1")
    assert len(harness.module.observations()) == 1
