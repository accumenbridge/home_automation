"""Tests for elderly routine monitoring, and for the heartbeat above all.

``test_heartbeat_alerts_when_monitoring_stops`` is the test the build contract
names by hand, and it is here under exactly that name because it is the promise:
if monitoring itself stops, the family must be told. A safety promise that fails
silently is worse than never having made it, because it displaces the telephone
call that would otherwise have happened.

Its twin, :func:`test_a_quiet_night_is_not_a_stopped_monitor`, is just as
important and is the reason the liveness check asks whether the sensors can be
*read* rather than how recently somebody moved. Get that backwards and a
sleeping household is an emergency every night while a dead node is a calm
house -- wrong on both counts, in the two directions that each destroy the
product.

The clock is the simulator's, so three weeks of learned routine costs
milliseconds, and the store is the real one, because the routine is fitted from
what comes back out of it.
"""

from __future__ import annotations

import ast
import pathlib
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import pytest

from veyviz_agent.assurance import (
    AssuranceConfigurationError,
    AssuranceModule,
    DEFAULT_MIN_TOLERANCE_S,
    GAP_ALERT,
    HEARTBEAT_KEY,
    MARKER_SERIES,
    MONITORING_ALERT,
    Marker,
    QUIET_ALERT,
    RESUMED_ALERT,
    RISING,
    ROUTINE_ALERT,
    Routine,
    _readable,
    _seconds_into_day,
)
from veyviz_agent.store import Store
from veyviz_agent.types import Alert, AlertTier, RoomState

# The hub may not import the simulator; a test may, and here it must -- the
# UNAVAILABLE that tells "offline" from "asleep" has to be the real one.
from sim.clock import VirtualClock
from sim.esphome_api import UNAVAILABLE

IST = timezone(timedelta(hours=5, minutes=30), name="IST")
#: A Tuesday, five in the morning, before anybody in the house is up.
EARLY = datetime(2025, 6, 17, 5, 0, tzinfo=IST)

PIRS = ("presence_living.pir", "presence_bed1.pir", "presence_kitchen.pir")

ASSURANCE_PY = (
    pathlib.Path(__file__).resolve().parents[1] / "veyviz_agent" / "assurance.py"
)


# ------------------------------------------------------------------- fixtures


class FakeAgent:
    """Stands in for :class:`~veyviz_agent.agent.VeyvizAgent`.

    Exposes only what a module is allowed to use: ``state_of``, ``raise_alert``,
    ``every``, ``clock``, ``store`` and ``modules``. This module never commands
    anything, so there is deliberately no reason for it to have a ``command``
    that works -- see :func:`test_assurance_never_actuates`.
    """

    def __init__(
        self,
        clock: VirtualClock,
        states: Optional[Dict[str, Any]] = None,
        store: Optional[Store] = None,
    ) -> None:
        self.clock = clock
        self.site = "kochi"
        self.states: Dict[str, Any] = dict(states or {})
        self.store = store
        self.config: Dict[str, Any] = {}
        self.modules: Dict[str, Any] = {}
        self.commands: List[Tuple[str, Dict[str, Any]]] = []
        self.raised: List[Alert] = []

    def state_of(self, key: str) -> Any:
        return self.states.get(key, UNAVAILABLE)

    def command(self, key: str, **command: Any) -> None:  # pragma: no cover
        self.commands.append((key, command))

    def every(self, period: float, callback: Any, *, name: str = "") -> Any:
        return self.clock.every(period, callback, name=name)

    def register(self, name: str, module: Any) -> Any:
        self.modules[name] = module
        module.agent = self
        return module

    def raise_alert(self, alert: Alert) -> Dict[str, Any]:
        if alert.at is None:
            alert.at = self.clock.now
        self.raised.append(alert)
        return alert.as_dict()

    def push(self, key: str, value: Any) -> None:
        self.states[key] = value
        for module in list(self.modules.values()):
            handler = getattr(module, "on_state", None)
            if handler is not None:
                handler(key, value)

    def alerts_of(self, alert_type: str) -> List[Alert]:
        return [a for a in self.raised if a.type == alert_type]


class FakeCloud:
    """An outbound queue, standing in for the thing outside the house."""

    def __init__(self) -> None:
        self.agent: Any = None
        self.queued: List[Tuple[str, Dict[str, Any]]] = []

    def queue(self, kind: str, payload: Dict[str, Any]) -> None:
        self.queued.append((kind, dict(payload)))


def build(
    *,
    start: datetime = EARLY,
    sensors_live: bool = True,
    **kwargs: Any,
) -> Tuple[AssuranceModule, FakeAgent, VirtualClock, Store]:
    """An Assurance module wired to a fake agent, a real store, a virtual clock."""
    clock = VirtualClock(start=start)
    store = Store()
    states: Dict[str, Any] = {}
    if sensors_live:
        # A PIR reading False is a PIR that is being read. That is the whole
        # distinction the liveness check turns on.
        states = {key: False for key in PIRS}
    agent = FakeAgent(clock, states=states, store=store)
    kwargs.setdefault("watch_entities", PIRS)
    kwargs.setdefault("contacts", ["daughter"])
    module = AssuranceModule(**kwargs)
    agent.register("assurance", module)
    return module, agent, clock, store


def seed_routine(
    store: Store,
    *,
    until: datetime,
    marker: str = RISING,
    days: int = 14,
    hour: int = 6,
    minute: int = 30,
    drift_minutes: Tuple[int, ...] = (-4, 0, 3, -2, 5, 1, -5),
) -> None:
    """Give the store a household's own history for one marker.

    The small drift is deliberate: a real household is not metronomic, and the
    tolerance is built out of exactly this spread.
    """
    for day in range(1, days + 1):
        at = (until - timedelta(days=day)).replace(
            hour=hour, minute=minute, second=0, microsecond=0
        ) + timedelta(minutes=drift_minutes[day % len(drift_minutes)])
        store.record(MARKER_SERIES, _seconds_into_day(at), at, marker=marker)


def move(module: AssuranceModule, room: str = "living") -> None:
    """One arrival, the way the presence stack reports one.

    Activity is the edge into a room, so an empty-then-occupied pair is what a
    person crossing the house actually produces.
    """
    module.note_presence(room, RoomState.EMPTY)
    module.note_presence(room, RoomState.OCCUPIED)


def kill_the_sensors(agent: FakeAgent) -> None:
    """What the API client does to its cache the instant a connection drops."""
    for key in PIRS:
        agent.states[key] = UNAVAILABLE


# ------------------------------------------------------------ state coercion


def test_readable_tells_offline_from_off() -> None:
    """The single distinction the heartbeat rests on."""
    assert _readable(False) is True  # a PIR reporting no motion
    assert _readable(0.0) is True
    assert _readable("idle") is True
    assert _readable(UNAVAILABLE) is False  # a node that has dropped
    assert _readable(None) is False
    assert _readable(float("nan")) is False


# ----------------------------------------------------------------- heartbeat


def test_heartbeat_alerts_when_monitoring_stops() -> None:
    """The promise, and the test the build contract names.

    Every node has dropped off the network. There is no motion to see and there
    never will be again, and a naive implementation reports a perfectly calm
    house to a family who were told it was being watched.
    """
    module, agent, clock, _store = build(offline_after_s=1800.0)
    module.start()
    assert module.monitoring_live is True

    kill_the_sensors(agent)
    clock.advance(2 * 3600.0)

    alerts = agent.alerts_of(MONITORING_ALERT)
    assert len(alerts) == 1
    assert alerts[0].tier is AlertTier.SAFETY  # uncapped, and it must be
    assert alerts[0].detail["sensors_readable"] == 0
    assert alerts[0].detail["contacts"] == ["daughter"]
    assert "cannot tell you they are alright" in alerts[0].message
    assert module.monitoring_live is False


def test_a_quiet_night_is_not_a_stopped_monitor() -> None:
    """The other half, and the reason liveness is readability.

    Somebody asleep produces no state changes for eight hours. A check built on
    "when did anything last move" would call that an emergency every single
    night, and the family would switch it off within the week.
    """
    module, agent, clock, _store = build(offline_after_s=1800.0)
    module.start()

    clock.advance(8 * 3600.0)  # a whole night, sensors readable, nobody moving

    assert agent.alerts_of(MONITORING_ALERT) == []
    assert module.monitoring_live is True


def test_one_surviving_node_is_degraded_not_blind() -> None:
    module, agent, clock, _store = build(offline_after_s=1800.0, min_sensors=1)
    module.start()

    agent.states[PIRS[0]] = UNAVAILABLE
    agent.states[PIRS[1]] = UNAVAILABLE
    clock.advance(2 * 3600.0)

    assert agent.alerts_of(MONITORING_ALERT) == []
    readable, watched = module.sensors_readable()
    assert (readable, watched) == (1, 3)


def test_monitoring_coming_back_is_said_quietly() -> None:
    """A push saying "never mind" at 4am helps nobody; the message that
    mattered has already been sent."""
    module, agent, clock, _store = build(offline_after_s=1800.0)
    module.start()
    kill_the_sensors(agent)
    clock.advance(2 * 3600.0)
    assert len(agent.alerts_of(MONITORING_ALERT)) == 1

    for key in PIRS:
        agent.states[key] = False
    clock.advance(2 * 3600.0)

    resumed = agent.alerts_of(RESUMED_ALERT)
    assert len(resumed) == 1
    assert resumed[0].tier is AlertTier.INFORMATIONAL
    assert module.monitoring_live is True
    # And it does not re-alert on the same outage.
    assert len(agent.alerts_of(MONITORING_ALERT)) == 1


def test_a_stopped_monitor_alerts_once_not_every_beat() -> None:
    module, agent, clock, _store = build(offline_after_s=1800.0)
    module.start()
    kill_the_sensors(agent)

    clock.advance(12 * 3600.0)

    assert len(agent.alerts_of(MONITORING_ALERT)) == 1


def test_heartbeat_alerts_after_a_gap_in_scheduling() -> None:
    """The hub itself stopped. The gap is a window nothing was being watched in,
    and it survives the restart because the beat is persisted."""
    clock = VirtualClock(start=EARLY)
    store = Store()
    store.put_config(HEARTBEAT_KEY, clock.now - timedelta(hours=3))
    agent = FakeAgent(clock, states={key: False for key in PIRS}, store=store)
    module = AssuranceModule(watch_entities=PIRS, contacts=["son"])
    agent.register("assurance", module)

    module.start()

    alerts = agent.alerts_of(GAP_ALERT)
    assert len(alerts) == 1
    assert alerts[0].tier is AlertTier.SAFETY
    assert alerts[0].detail["gap_s"] == pytest.approx(3 * 3600.0)
    assert "180 minutes" in alerts[0].message


def test_an_ordinary_beat_is_not_a_gap() -> None:
    module, agent, clock, _store = build()
    module.start()

    clock.advance(4 * 900.0)

    assert agent.alerts_of(GAP_ALERT) == []
    assert module.last_beat == clock.now


def test_the_beat_is_persisted_so_the_next_boot_can_see_the_gap() -> None:
    module, _agent, clock, store = build()
    module.start()
    clock.advance(900.0)

    stored = store.get_config(HEARTBEAT_KEY)
    assert isinstance(stored, datetime)
    assert stored == clock.now


def test_the_heartbeat_is_published_for_an_external_watchdog() -> None:
    """A dead hub cannot alert. No software on the dead machine can.

    So the beat goes outward too, queued and never posted, and the absence of
    those beats is the only thing that can catch the failure this module cannot
    report on its own behalf.
    """
    module, agent, clock, _store = build()
    cloud = agent.register("cloud", FakeCloud())
    module.start()
    clock.advance(3 * 900.0)

    kinds = {kind for kind, _payload in cloud.queued}
    assert kinds == {"assurance.heartbeat"}
    assert len(cloud.queued) >= 4
    assert cloud.queued[-1][1]["live"] is True
    assert cloud.queued[-1][1]["sensors_watched"] == 3


def test_a_heartbeat_with_nothing_to_watch_says_so_rather_than_claiming_health() -> None:
    """A site with no watch entities cannot tell asleep from offline, and the
    beat reports that rather than reporting health it cannot verify."""
    module, _agent, _clock, _store = build(watch_entities=[])
    module.start()

    record = module.beat()

    assert record["sensors_watched"] == 0
    assert record["sensors_readable"] == 0


def test_stopping_is_written_down() -> None:
    """The last line before a silence should say what caused the silence."""
    module, _agent, _clock, store = build()
    module.start()

    module.stop()

    assert [event["kind"] for event in store.events("assurance.stopped")]


# ------------------------------------------------------------------ learning


def test_no_alert_before_the_routine_is_learned() -> None:
    """Silence beats a wrong number.

    Three days of history would encode last week's houseguest as this person's
    normal life, and a false alarm on day two is how a family learns to ignore
    the alarm on day two hundred.
    """
    module, agent, clock, store = build(min_days=7)
    seed_routine(store, until=EARLY, days=3)
    module.start()

    clock.advance(8 * 3600.0)  # right through a morning in which nothing happens

    assert module.routine(RISING) is None
    assert agent.alerts_of(ROUTINE_ALERT) == []
    assert module.snapshot()["unlearned"] == [RISING]


def test_the_routine_is_learned_from_the_household_itself() -> None:
    module, _agent, _clock, store = build(min_days=7)
    seed_routine(store, until=EARLY, days=14)
    module.start()

    routine = module.routine(RISING)
    assert routine is not None
    assert routine.days == 14
    # 06:30, give or take the few minutes a real person varies by.
    assert routine.median_s == pytest.approx(6.5 * 3600.0, abs=400.0)
    assert 0.0 < routine.spread_s < 600.0


def test_the_tolerance_comes_from_the_household_not_from_a_constant() -> None:
    """A family that varies by two hours must not be judged against one that
    does not -- and neither may be judged more tightly than the floor."""
    regular = Routine(marker=RISING, median_s=6.5 * 3600, spread_s=60.0, days=14)
    irregular = Routine(marker=RISING, median_s=6.5 * 3600, spread_s=3600.0, days=14)

    assert regular.tolerance_s() == pytest.approx(DEFAULT_MIN_TOLERANCE_S)
    assert irregular.tolerance_s() > regular.tolerance_s()
    # And the ceiling stops the check quietly becoming no check at all.
    chaotic = Routine(marker=RISING, median_s=6.5 * 3600, spread_s=9 * 3600.0, days=14)
    assert chaotic.tolerance_s() == pytest.approx(4 * 3600.0)


def test_a_routine_fitted_from_nothing_is_none_not_zero() -> None:
    assert Routine.fit(RISING, []) is None


def test_only_the_first_activity_of_the_day_is_the_marker() -> None:
    module, _agent, clock, store = build(min_days=7)
    module.start()

    module.note_activity("living", clock.now + timedelta(hours=1, minutes=30))
    module.note_activity("living", clock.now + timedelta(hours=3))

    points = store.series(MARKER_SERIES, EARLY - timedelta(days=1), marker=RISING)
    assert len(points) == 1
    assert points[0][1] == pytest.approx(6.5 * 3600.0)


def test_presence_pushes_are_the_activity_source() -> None:
    """This module reads occupancy transitions, not raw radar."""
    module, _agent, clock, _store = build(min_days=7)
    module.start()

    clock.advance(5400.0)
    module.note_presence("living", RoomState.TRANSIENT)

    assert module.last_activity == clock.now
    assert RISING in module.today()


def test_a_raw_motion_sensor_is_an_activity_source() -> None:
    """For a site with no presence module at all.

    The guarantee is weaker -- a bare PIR cannot tell a person from a curtain --
    and it is offered rather than refused because a house with one sensor in it
    is still a house somebody lives alone in.
    """
    module, agent, clock, _store = build(
        min_days=7, motion_entities=["presence_kitchen.pir"], rooms=["kitchen"]
    )
    module.start()
    clock.advance(5400.0)

    agent.push("presence_kitchen.pir", True)

    assert module.last_activity == clock.now
    assert module.snapshot()["last_activity_room"] == "kitchen"

    # And the off edge is not a second arrival.
    previous = module.last_activity
    clock.advance(60.0)
    agent.push("presence_kitchen.pir", False)
    assert module.last_activity == previous


def test_a_room_that_stays_occupied_is_one_arrival_not_many() -> None:
    module, _agent, clock, _store = build(min_days=7)
    module.start()
    clock.advance(5400.0)

    module.note_presence("living", RoomState.TRANSIENT)
    first = module.last_activity
    clock.advance(60.0)
    module.note_presence("living", RoomState.OCCUPIED)

    assert module.last_activity == first


# -------------------------------------------------------------- routine break


def test_a_late_morning_alerts_the_family() -> None:
    """The product. Nothing has happened by a time when something always has.

    Not phrased as a certainty and not escalated anywhere: it says it may be
    nothing and that it is worth a telephone call, because the only person who
    can tell a lie-in from a fall is a person.
    """
    module, agent, clock, store = build(min_days=7)
    seed_routine(store, until=EARLY, days=14)
    module.start()

    clock.advance(5 * 3600.0)  # 10:00, and nobody has stirred

    alerts = agent.alerts_of(ROUTINE_ALERT)
    assert len(alerts) == 1
    assert alerts[0].tier is AlertTier.SAFETY
    assert alerts[0].detail["marker"] == RISING
    assert alerts[0].detail["days_learned"] == 14
    assert alerts[0].detail["contacts"] == ["daughter"]
    assert "worth a telephone call" in alerts[0].message


def test_a_normal_morning_says_nothing() -> None:
    module, agent, clock, store = build(min_days=7)
    seed_routine(store, until=EARLY, days=14)
    module.start()

    clock.advance(5400.0)  # 06:30, and then an ordinary morning
    for _hour in range(5):
        move(module, "living")
        clock.advance(3600.0)

    assert agent.alerts_of(ROUTINE_ALERT) == []
    assert agent.alerts_of(QUIET_ALERT) == []


def test_a_slightly_late_morning_is_still_a_morning() -> None:
    """The floor under the tolerance exists so a metronomic household is not
    alarmed over twenty minutes."""
    module, agent, clock, store = build(min_days=7)
    seed_routine(store, until=EARLY, days=14)
    module.start()

    clock.advance(2 * 3600.0)  # 07:00, half an hour late
    module.note_presence("living", RoomState.OCCUPIED)
    clock.advance(3 * 3600.0)

    assert agent.alerts_of(ROUTINE_ALERT) == []


def test_one_alert_per_morning_not_one_every_tick() -> None:
    """Repetition is how an alert becomes noise, and this module cannot afford
    for its alerts to become noise."""
    module, agent, clock, store = build(min_days=7)
    seed_routine(store, until=EARLY, days=14)
    module.start()

    clock.advance(8 * 3600.0)  # hours of ticks past the deadline

    assert len(agent.alerts_of(ROUTINE_ALERT)) == 1


def test_acknowledging_lets_it_speak_again() -> None:
    module, agent, clock, store = build(min_days=7)
    seed_routine(store, until=EARLY, days=14)
    module.start()
    clock.advance(5 * 3600.0)
    assert len(agent.alerts_of(ROUTINE_ALERT)) == 1

    module.acknowledge()
    clock.advance(3600.0)

    assert len(agent.alerts_of(ROUTINE_ALERT)) == 2


def test_a_missed_room_is_its_own_fact() -> None:
    """"The kitchen was not used this morning" is a different statement from
    "nothing moved", and for somebody who has had a fall it is often the
    earlier one."""
    module, agent, clock, store = build(
        min_days=7, markers=[Marker(name="kitchen", rooms=("kitchen",))]
    )
    seed_routine(store, until=EARLY, days=14)
    seed_routine(store, until=EARLY, days=14, marker="kitchen", hour=7, minute=0)
    module.start()

    clock.advance(5400.0)  # 06:30: they are up, in the bedroom
    module.note_presence("bed1", RoomState.OCCUPIED)
    clock.advance(4 * 3600.0)  # and the kitchen is never used

    assert agent.alerts_of(ROUTINE_ALERT) != []
    markers = {alert.detail["marker"] for alert in agent.alerts_of(ROUTINE_ALERT)}
    assert markers == {"kitchen"}


# ----------------------------------------------------------------- quiet


def test_a_long_silence_during_the_day_alerts() -> None:
    module, agent, clock, store = build(min_days=7, quiet_max_s=4 * 3600.0)
    seed_routine(store, until=EARLY, days=14)
    module.start()

    clock.advance(5400.0)  # 06:30, they get up
    module.note_presence("living", RoomState.OCCUPIED)
    clock.advance(5 * 3600.0)  # and nothing at all after that

    alerts = agent.alerts_of(QUIET_ALERT)
    assert len(alerts) == 1
    assert alerts[0].tier is AlertTier.SAFETY
    assert alerts[0].detail["room"] == "living"
    # It says explicitly that the sensors are fine, because the family's first
    # question will be whether this is another false alarm from the box.
    assert "not a fault" in alerts[0].message


def test_the_night_is_not_a_silence_worth_reporting() -> None:
    """Eight hours of nothing at 3am is a person asleep. A check that did not
    know that would ring every night, after which nobody is listening."""
    module, agent, clock, store = build(min_days=7, quiet_max_s=4 * 3600.0)
    seed_routine(store, until=EARLY, days=14)
    module.start()

    clock.advance(5400.0)  # 06:30
    for _hour in range(14):  # an ordinary day, moving about every hour
        move(module, "living")
        clock.advance(3600.0)
    move(module, "bed1")  # 20:30, off to bed
    clock.advance(9 * 3600.0)  # asleep until half past five

    assert agent.alerts_of(QUIET_ALERT) == []


def test_no_quiet_alert_before_the_routine_is_learned() -> None:
    module, agent, clock, _store = build(min_days=7, quiet_max_s=3600.0)
    module.start()
    module.note_presence("living", RoomState.OCCUPIED)

    clock.advance(6 * 3600.0)

    assert agent.alerts_of(QUIET_ALERT) == []


# ------------------------------------------------------------------ markers


def test_the_rising_marker_is_always_there() -> None:
    """A site that forgot it would lose the waking hours the quiet check is
    measured from, silently."""
    module = AssuranceModule(markers=[Marker(name="kitchen", rooms=("kitchen",))])
    assert [marker.name for marker in module.markers][0] == RISING


def test_a_marker_matches_its_rooms_only() -> None:
    kitchen = Marker(name="kitchen", rooms=("kitchen",))
    assert kitchen.matches("kitchen") is True
    assert kitchen.matches("bed1") is False
    # An empty room list is "anywhere", which is what rising means.
    assert Marker(name=RISING).matches("anywhere") is True


def test_marker_config_accepts_the_short_forms() -> None:
    assert Marker.from_mapping("kitchen", None).rooms == ("kitchen",)
    assert Marker.from_mapping("kitchen", "kitchen").rooms == ("kitchen",)
    assert Marker.from_mapping("wash", ["bath1", "bath2"]).rooms == ("bath1", "bath2")
    detailed = Marker.from_mapping(
        "wash", {"rooms": ["bath1"], "description": "the bathroom being used"}
    )
    assert detailed.title() == "the bathroom being used"
    with pytest.raises(AssuranceConfigurationError):
        Marker.from_mapping("wash", {"rooms": ["bath1"], "descriptoin": "typo"})
    with pytest.raises(AssuranceConfigurationError):
        Marker.from_mapping("wash", 7)


# ------------------------------------------------------------------- config


def test_from_config_builds_the_site() -> None:
    module = AssuranceModule.from_config(
        {
            "assurance": {
                "rooms": ["living", "kitchen", "bed1"],
                "markers": {"kitchen": ["kitchen"]},
                "watch_entities": list(PIRS),
                "contacts": ["daughter", "son"],
                "min_days": 10,
                "quiet_max_s": 7200,
            }
        }
    )

    assert module.rooms == ("living", "kitchen", "bed1")
    assert [marker.name for marker in module.markers] == [RISING, "kitchen"]
    assert module.contacts == ("daughter", "son")
    assert module.min_days == 10
    assert module.quiet_max_s == 7200.0


def test_from_config_refuses_an_unknown_setting() -> None:
    with pytest.raises(AssuranceConfigurationError):
        AssuranceModule.from_config({"assurance": {"quiet_max": 3600}})


def test_a_heartbeat_period_of_zero_is_refused() -> None:
    """The one setting that may not be switched off."""
    with pytest.raises(AssuranceConfigurationError) as excinfo:
        AssuranceModule(heartbeat_s=0.0)
    assert "heartbeat" in str(excinfo.value)


def test_a_routine_cannot_be_fitted_from_less_than_a_day() -> None:
    with pytest.raises(AssuranceConfigurationError):
        AssuranceModule(min_days=0)


# ---------------------------------------------------------------- read model


def test_snapshot_says_what_is_and_is_not_being_watched() -> None:
    module, _agent, clock, store = build(
        min_days=7, markers=[Marker(name="kitchen", rooms=("kitchen",))]
    )
    seed_routine(store, until=EARLY, days=14)
    module.start()
    clock.advance(5400.0)
    module.note_presence("living", RoomState.OCCUPIED)

    snapshot = module.snapshot()

    assert snapshot["monitoring_live"] is True
    assert snapshot["sensors_readable"] == 3
    assert RISING in snapshot["routines"]
    # The kitchen has never been watched long enough, and the app is told so
    # rather than being left to infer a promise that is not being kept.
    assert snapshot["unlearned"] == ["kitchen"]
    assert snapshot["last_activity_room"] == "living"


# ----------------------------------------------------------- architecture


def _wall_clock_calls(path: pathlib.Path) -> List[str]:
    """Names of any real-time call in a module: ``datetime.now``, ``time.time``."""
    banned = {"now", "utcnow", "today", "time", "monotonic", "sleep"}
    roots = {"datetime", "date", "time"}
    found: List[str] = []
    for node in ast.walk(ast.parse(path.read_text())):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        value = node.func.value
        if (
            isinstance(value, ast.Name)
            and value.id in roots
            and node.func.attr in banned
        ):
            found.append(f"{value.id}.{node.func.attr}")
    return found


def test_assurance_does_not_import_the_simulator() -> None:
    source = ASSURANCE_PY.read_text()
    assert "import sim" not in source
    assert "from sim" not in source


def test_assurance_never_actuates() -> None:
    """This module watches. It has no business switching anything, and a house
    that turned a light on because somebody was late would be answering a
    question nobody asked."""
    tree = ast.parse(ASSURANCE_PY.read_text())
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "command"
    ]
    assert calls == []


def test_assurance_reads_no_wall_clock() -> None:
    """Every instant comes from ``agent.clock``.

    Checked with :mod:`ast` rather than by searching the text, so the module
    docstring may explain the rule without breaking the test that enforces it.
    """
    assert _wall_clock_calls(ASSURANCE_PY) == []


# ================================================================== end to end


def test_a_dropped_node_is_a_stopped_monitor_over_the_real_api() -> None:
    """The heartbeat, end to end, against the API that will ship.

    ``APIClient._on_dropped`` marks every cached value UNAVAILABLE the instant a
    connection goes, because from the hub's side a radio drop and a dead node
    are indistinguishable. That is the exact signal this module's promise rests
    on, so it is worth proving against the real client rather than against a
    dictionary a test filled in.
    """
    from sim.esphome_api import APIClient, APIServer, DeviceInfo, EntityKind
    from veyviz_agent.agent import VeyvizAgent

    server = APIServer(
        DeviceInfo("veyviz-presence-living", "presence", "aa:bb", "2025.1.0")
    )
    pir = server.add("pir", "PIR", EntityKind.BINARY_SENSOR, state=False)

    clock = VirtualClock(start=EARLY)
    client = APIClient(server, clock=clock)
    client.connect()

    agent = VeyvizAgent(site="kochi", clock=clock, store=Store())
    module = agent.register(
        "assurance",
        AssuranceModule(
            watch_entities=["presence_living.pir"],
            contacts=["daughter"],
            offline_after_s=1800.0,
        ),
    )
    agent.attach(None, {"presence_living": client})

    pir.publish(True)
    pir.publish(False)
    clock.advance(4 * 3600.0)
    assert module.monitoring_live is True
    assert agent.alerts_of(MONITORING_ALERT) == []

    server.drop_all("wifi down")
    assert agent.state_of("presence_living.pir") is UNAVAILABLE
    clock.advance(2 * 3600.0)

    alerts = agent.alerts_of(MONITORING_ALERT)
    assert len(alerts) == 1
    assert alerts[0]["tier"] == AlertTier.SAFETY.value
    assert module.monitoring_live is False

    agent.detach()
