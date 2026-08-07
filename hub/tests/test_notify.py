"""Tests for :mod:`veyviz_agent.notify`.

The contract names one test here -- ``test_notification_cap_enforced`` -- and it
is the one this file is built around. The rest exist because of the specific
ways a notification policy fails in the field:

* :func:`test_a_module_that_forgot_the_cap_cannot_bypass_it` -- the cap is only
  worth anything if it cannot be routed around, so this one goes through
  ``agent.raise_alert`` exactly as a module would, never through ``submit``
  directly.
* :func:`test_the_cap_survives_a_reboot` -- a hub that rebooted on the 20th
  must not hand itself two fresh pushes for the rest of the month.
* :func:`test_safety_is_never_capped` -- the whole reason the cap exists is to
  keep the safety channel worth reading. A cap that swallowed a leak alert
  would have inverted its own purpose.
* :func:`test_a_capped_alert_is_still_recorded` -- the cap governs interruption,
  not knowledge. A slab warning that lost its push must still be in the
  monthly report.
* :func:`test_dismissal_never_silences_safety` -- there is no user interface
  that turns off a leak alert, and there is no code path either.

No test reads wall time: :class:`FakeClock` is a discrete-event scheduler over
an explicit epoch. No test makes a network call, and :func:`test_notify_makes_
no_network_call_and_never_actuates` reads the module's own AST to prove that it
could not.
"""

from __future__ import annotations

import ast
import heapq
import inspect
from datetime import datetime, timedelta
from typing import Any, Callable, List, Optional, Tuple

import pytest

from veyviz_agent import notify as notify_module
from veyviz_agent.agent import VeyvizAgent
from veyviz_agent.clock import IST
from veyviz_agent.notify import (
    DEFAULT_MONTHLY_PUSH_CAP,
    DISMISSALS_CONFIG_KEY,
    PUSH_EVENT,
    THRESHOLD_CONFIG_KEY,
    Channel,
    InAppPusher,
    Notification,
    NotifyModule,
)
from veyviz_agent.store import Store
from veyviz_agent.types import Alert, AlertTier

#: A Tuesday in the middle of a month, so a test can walk forwards several days
#: without falling out of the month by accident.
START = datetime(2025, 6, 10, 9, 0, 0, tzinfo=IST)

DAY = timedelta(days=1)

#: The customer's own "interrupt me above this" figure.
THRESHOLD = 300.0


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


# -------------------------------------------------------------------- harness


class RecordingPusher:
    """A pusher that can be told to fail, for the delivery-failure test."""

    def __init__(self, *, working: bool = True) -> None:
        self.sent: List[Notification] = []
        self.working = working

    def send(self, notification: Notification) -> bool:
        self.sent.append(notification)
        return self.working


class Harness:
    """An agent with a store and the notify module registered under its own name."""

    def __init__(
        self,
        start: datetime = START,
        *,
        store: Optional[Store] = None,
        pusher: Any = None,
        **settings: Any,
    ) -> None:
        self.clock = FakeClock(start)
        self.store = Store() if store is None else store
        self.agent = VeyvizAgent(site="test", clock=self.clock, store=self.store)
        self.pusher = pusher if pusher is not None else RecordingPusher()
        settings.setdefault("pusher", self.pusher)
        self.module = NotifyModule(**settings)
        # Registered under "notify" because that is the name raise_alert looks
        # for. Registering it under anything else would silently disable the
        # entire policy, which is worth having a test notice.
        self.agent.register("notify", self.module)
        self.agent.attach(clients={})

    @property
    def pushes(self) -> List[Notification]:
        return list(self.pusher.sent)

    def financial(self, rupees: Optional[float], at: datetime, **kw: Any) -> Alert:
        return Alert(
            type=kw.pop("type", "slab_crossing"),
            tier=AlertTier.FINANCIAL,
            message=kw.pop("message", "on course to cross 250 units"),
            at=at,
            rupees=rupees,
            **kw,
        )

    def safety(self, at: datetime, **kw: Any) -> Alert:
        return Alert(
            type=kw.pop("type", "leak"),
            tier=AlertTier.SAFETY,
            message=kw.pop("message", "water on the utility floor"),
            at=at,
            **kw,
        )

    def informational(self, at: datetime, **kw: Any) -> Alert:
        return Alert(
            type=kw.pop("type", "inverter_mode"),
            tier=AlertTier.INFORMATIONAL,
            message=kw.pop("message", "the house is on the inverter"),
            at=at,
            **kw,
        )


@pytest.fixture()
def harness() -> Harness:
    return Harness(rupee_threshold=THRESHOLD)


# ------------------------------------------------------------------- the cap


def test_notification_cap_enforced(harness: Harness) -> None:
    """Two non-critical pushes a month. The third is reported, not pushed.

    The mandatory test. Five financial alerts, every one of them over the
    customer's own rupee threshold and therefore push-worthy on its own terms;
    exactly two interrupt them.
    """
    at = START
    accepted = []
    for index in range(5):
        at = at + timedelta(hours=6)
        accepted.append(harness.module.submit(harness.financial(500.0 + index, at)))

    # Every one is accepted: the cap governs interruption, not knowledge.
    assert accepted == [True] * 5

    assert len(harness.pushes) == DEFAULT_MONTHLY_PUSH_CAP == 2
    channels = [n.channel for n in harness.module.history]
    assert channels == [Channel.PUSH, Channel.PUSH, Channel.REPORT, Channel.REPORT, Channel.REPORT]

    # And the reason a customer would be shown says which of the two it was.
    assert "threshold" in harness.module.history[0].reason
    assert "already been used" in harness.module.history[2].reason

    assert harness.module.pushes_this_month(at) == 2
    assert harness.module.budget_remaining(at) == 0


def test_a_module_that_forgot_the_cap_cannot_bypass_it(harness: Harness) -> None:
    """The cap holds on the path a module actually uses.

    ``agent.raise_alert`` is the only way a module gets an alert in front of a
    person, and it calls ``submit`` before it records anything. A module that
    has never heard of ``notify.py`` therefore still cannot push three times.
    """
    for index in range(4):
        harness.clock.advance(3600)
        harness.agent.raise_alert(harness.financial(900.0, harness.clock.now, type=f"cost_{index}"))

    assert len(harness.pushes) == 2
    # All four are in the agent's record; only two interrupted anybody.
    assert len(harness.agent.alerts()) == 4


def test_a_capped_alert_is_still_recorded(harness: Harness) -> None:
    """Losing the push must not lose the alert.

    Suppressing the record as well would hide a slab warning from the monthly
    report because two other things happened first -- a different and worse
    failure than the one the cap exists to prevent.
    """
    for index in range(3):
        harness.clock.advance(3600)
        harness.module.submit(
            harness.financial(400.0, harness.clock.now, type=f"cost_{index}")
        )

    report = harness.module.monthly_report(harness.clock.now)
    assert len(report["financial"]) == 3
    assert report["rupees_total"] == pytest.approx(1200.0)
    assert report["pushes_used"] == 2
    assert report["pushes_allowed"] == 2


def test_the_cap_resets_on_the_calendar_month(harness: Harness) -> None:
    """June's two pushes do not follow the customer into July."""
    for index in range(3):
        harness.clock.advance(3600)
        harness.module.submit(
            harness.financial(500.0, harness.clock.now, type=f"june_{index}")
        )
    assert len(harness.pushes) == 2

    july = datetime(2025, 7, 1, 10, 0, tzinfo=IST)
    harness.clock.advance_to(july)
    assert harness.module.budget_remaining(july) == 2
    harness.module.submit(harness.financial(500.0, july, type="july"))
    assert len(harness.pushes) == 3
    assert harness.module.pushes_this_month(july) == 1


def test_the_cap_survives_a_reboot() -> None:
    """A hub restarted on the 20th does not hand itself two fresh pushes.

    The ledger is the store's event log, not a counter in memory, precisely so
    that a firmware update in the middle of a month is not a way to be
    notified six times.
    """
    store = Store()
    first = Harness(store=store, rupee_threshold=THRESHOLD)
    for index in range(2):
        first.clock.advance(3600)
        first.module.submit(
            first.financial(500.0, first.clock.now, type=f"pre_reboot_{index}")
        )
    assert len(first.pushes) == 2

    rebooted = Harness(START + 5 * DAY, store=store, rupee_threshold=THRESHOLD)
    assert rebooted.module.pushes_this_month(rebooted.clock.now) == 2
    assert rebooted.module.budget_remaining(rebooted.clock.now) == 0

    rebooted.module.submit(rebooted.financial(900.0, rebooted.clock.now, type="after"))
    assert rebooted.pushes == []  # this hub pushed nothing at all


def test_a_hub_without_a_store_says_its_ledger_is_not_durable() -> None:
    """The cap still applies in memory, and the snapshot admits which one it is.

    A cap that silently stopped being enforced across reboots would be worse
    than one that was never claimed, so the distinction is surfaced rather than
    left for somebody to discover.
    """
    clock = FakeClock(START)
    agent = VeyvizAgent(site="test", clock=clock, store=None)
    module = NotifyModule(rupee_threshold=THRESHOLD, pusher=RecordingPusher())
    agent.register("notify", module)

    for index in range(3):
        clock.advance(3600)
        module.submit(
            Alert(
                type=f"cost_{index}",
                tier=AlertTier.FINANCIAL,
                message="money",
                at=clock.now,
                rupees=500.0,
            )
        )
    assert module.pushes_this_month(clock.now) == 2
    assert module.snapshot(clock.now)["durable_ledger"] is False


def test_config_may_lower_the_cap_but_never_raise_it() -> None:
    """The cap is a promise, and a config file is not entitled to raise it."""
    quiet = NotifyModule.from_config({"notify": {"cap": 1, "rupee_threshold": 100}})
    assert quiet.cap == 1
    assert quiet.rupee_threshold == 100.0

    with pytest.raises(ValueError, match="hard cap"):
        NotifyModule.from_config({"notify": {"cap": 10}})


def test_a_failed_push_does_not_consume_budget() -> None:
    """Nobody was interrupted, so nothing was spent."""
    harness = Harness(rupee_threshold=THRESHOLD, pusher=RecordingPusher(working=False))
    harness.clock.advance(60)
    accepted = harness.module.submit(harness.financial(500.0, harness.clock.now))

    assert accepted is True
    assert harness.module.pushes_this_month(harness.clock.now) == 0
    # It is still in the log, marked with what happened to it.
    assert harness.module.history[-1].channel is Channel.LOG
    assert "failed" in harness.module.history[-1].reason


# ----------------------------------------------------------------- the tiers


def test_safety_is_never_capped(harness: Harness) -> None:
    """The cap exists to protect the safety channel, not to ration it."""
    for index in range(3):
        harness.clock.advance(3600)
        harness.module.submit(
            harness.financial(500.0, harness.clock.now, type=f"cost_{index}")
        )
    assert harness.module.budget_remaining(harness.clock.now) == 0

    for index in range(4):
        harness.clock.advance(3600)
        harness.module.submit(
            harness.safety(harness.clock.now, type=f"leak_{index}")
        )

    safety_pushes = [n for n in harness.pushes if n.tier is AlertTier.SAFETY]
    assert len(safety_pushes) == 4
    # And they did not eat the non-critical budget either, which is counted
    # separately on purpose: a leak in the kitchen must not buy silence about
    # the bill.
    assert harness.module.pushes_this_month(harness.clock.now) == 2


def test_informational_is_never_pushed(harness: Harness) -> None:
    """"Never pushed, at any volume, for any reason" -- including with budget left."""
    assert harness.module.budget_remaining(START) == 2
    harness.clock.advance(60)
    accepted = harness.module.submit(harness.informational(harness.clock.now))

    assert accepted is True
    assert harness.pushes == []
    assert harness.module.history[-1].channel is Channel.LOG


def test_financial_without_a_threshold_goes_to_the_report() -> None:
    """A house that never set a threshold is never interrupted about money."""
    harness = Harness()  # no rupee_threshold
    for index in range(4):
        harness.clock.advance(3600)
        harness.module.submit(
            harness.financial(9999.0, harness.clock.now, type=f"cost_{index}")
        )
    assert harness.pushes == []
    assert all(n.channel is Channel.REPORT for n in harness.module.history)


def test_financial_below_the_threshold_is_not_pushed(harness: Harness) -> None:
    harness.clock.advance(60)
    harness.module.submit(harness.financial(THRESHOLD - 1.0, harness.clock.now))
    assert harness.pushes == []
    assert "below" in harness.module.history[-1].reason
    assert harness.module.budget_remaining(harness.clock.now) == 2


def test_financial_with_no_rupee_figure_is_not_pushed(harness: Harness) -> None:
    """Rule 5: a threshold is a comparison, and there is nothing to compare.

    Pushing on an alert with no figure would mean the threshold silently meant
    "push everything", which is the opposite of what the customer set it for.
    """
    harness.clock.advance(60)
    harness.module.submit(harness.financial(None, harness.clock.now))
    assert harness.pushes == []
    assert "no rupee figure" in harness.module.history[-1].reason


def test_an_unknown_tier_is_treated_as_the_quiet_one() -> None:
    """A tier this build does not recognise cannot mint an uncapped channel."""
    harness = Harness(rupee_threshold=THRESHOLD)
    alert = Alert(type="from_the_future", tier="emergency", message="?", at=START)  # type: ignore[arg-type]
    assert harness.module.submit(alert) is True
    assert harness.pushes == []
    assert harness.module.history[-1].channel is Channel.LOG


def test_a_repeated_safety_alert_is_not_pushed_forty_times(harness: Harness) -> None:
    """Uncapped is not unthrottled -- but the condition still gets through later.

    A leak sensor sitting in a puddle republishes every few seconds. Forty
    identical pushes is how somebody learns to swipe them away without reading,
    which is precisely the outcome the tiers exist to prevent.
    """
    for _ in range(5):
        harness.clock.advance(30)
        harness.module.submit(harness.safety(harness.clock.now))
    assert len(harness.pushes) == 1

    # Still wet a quarter of an hour later: that is worse news than it was at
    # the start, so it interrupts again.
    harness.clock.advance(harness.module.safety_repeat_s + 1.0)
    harness.module.submit(harness.safety(harness.clock.now))
    assert len(harness.pushes) == 2

    # A *different* safety condition never waits for anybody's window.
    harness.clock.advance(1.0)
    harness.module.submit(harness.safety(harness.clock.now, type="smoke"))
    assert len(harness.pushes) == 3


# ---------------------------------------------------------------- dismissals


class _Rebaselinable:
    """A module that can be told its baseline is worthless. Duck-typed, as vitals is."""

    def __init__(self) -> None:
        self.calls: List[Tuple[str, str]] = []

    def rebaseline(self, alert_class: str, reason: str) -> bool:
        self.calls.append((alert_class, reason))
        return alert_class.startswith("appliance_wear")


def test_dismiss_with_reason_suppresses_a_class_and_rebaselines(harness: Harness) -> None:
    """"We replaced the fridge" invalidates the baseline as well as the alert."""
    victim = _Rebaselinable()
    harness.agent.register("vitals", victim)

    wear = Alert(
        type="appliance_wear",
        tier=AlertTier.INFORMATIONAL,
        message="the fridge is drawing more than it used to",
        at=harness.clock.now,
        detail={"class": "appliance_wear:fridge"},
    )
    assert harness.module.submit(wear) is True

    dismissal = harness.module.dismiss("appliance_wear:fridge", "we replaced the fridge")
    assert dismissal.rebaselined is True
    assert victim.calls == [("appliance_wear:fridge", "we replaced the fridge")]

    # Said again next week: suppressed outright, and the agent records nothing.
    harness.clock.advance(7 * 86400)
    later = Alert(
        type="appliance_wear",
        tier=AlertTier.INFORMATIONAL,
        message="the fridge is drawing more than it used to",
        at=harness.clock.now,
        detail={"class": "appliance_wear:fridge"},
    )
    assert harness.module.submit(later) is False
    assert harness.agent.raise_alert(later) is None
    assert harness.agent.alerts_of("appliance_wear") == []


def test_a_dismissal_only_silences_its_own_class(harness: Harness) -> None:
    """"I know about the fridge" is not a statement about the geyser."""
    harness.module.dismiss("appliance_wear:fridge", "it is an old fridge")

    geyser = Alert(
        type="appliance_wear",
        tier=AlertTier.INFORMATIONAL,
        message="the geyser is drawing more than it used to",
        at=harness.clock.now,
        detail={"class": "appliance_wear:geyser"},
    )
    assert harness.module.submit(geyser) is True
    assert harness.module.history[-1].channel is Channel.LOG


def test_dismissal_never_silences_safety(harness: Harness) -> None:
    """There is no interface that turns off a leak alert, and no code path."""
    harness.module.dismiss("leak", "the floor was wet because we mopped it")
    harness.clock.advance(60)
    assert harness.module.submit(harness.safety(harness.clock.now)) is True
    assert len(harness.pushes) == 1


def test_dismissals_survive_a_reboot() -> None:
    """A customer should not have to dismiss the same thing after every update."""
    store = Store()
    first = Harness(store=store)
    first.module.dismiss("appliance_wear:fridge", "old fridge, we know")

    rebooted = Harness(START + DAY, store=store)
    assert rebooted.module.is_dismissed("appliance_wear:fridge")
    assert store.get_config(DISMISSALS_CONFIG_KEY)["appliance_wear:fridge"]["reason"] == (
        "old fridge, we know"
    )

    assert rebooted.module.undismiss("appliance_wear:fridge") is True
    assert rebooted.module.undismiss("appliance_wear:fridge") is False


def test_the_rupee_threshold_is_the_customers_and_is_durable() -> None:
    store = Store()
    first = Harness(store=store)
    assert first.module.rupee_threshold is None
    first.module.set_rupee_threshold(250.0)
    assert store.get_config(THRESHOLD_CONFIG_KEY) == 250.0

    rebooted = Harness(START + DAY, store=store, rupee_threshold=None)
    assert rebooted.module.rupee_threshold == 250.0

    rebooted.module.set_rupee_threshold(None)
    quiet = Harness(START + 2 * DAY, store=store, rupee_threshold=500.0)
    assert quiet.module.rupee_threshold is None


# ------------------------------------------------------------------ reporting


def test_the_monthly_report_only_sums_what_carried_a_figure(harness: Harness) -> None:
    """A total that treated "unknown" as zero would be a wrong number in rupees."""
    harness.clock.advance(60)
    harness.module.submit(harness.financial(120.0, harness.clock.now, type="a"))
    harness.clock.advance(60)
    harness.module.submit(harness.financial(None, harness.clock.now, type="b"))
    harness.clock.advance(60)
    harness.module.submit(harness.informational(harness.clock.now))
    harness.clock.advance(60)
    harness.module.submit(harness.safety(harness.clock.now))

    report = harness.module.monthly_report(harness.clock.now)
    assert report["month"] == "2025-06"
    assert report["rupees_total"] == pytest.approx(120.0)
    assert report["rupees_from"] == 1
    assert report["rupees_unpriced"] == 1
    assert len(report["informational"]) == 1
    assert len(report["safety"]) == 1


def test_the_default_pusher_queues_for_the_local_app() -> None:
    """A push is a handoff to the LAN, never a request over the internet."""
    harness = Harness(rupee_threshold=THRESHOLD, pusher=InAppPusher())
    harness.clock.advance(60)
    harness.module.submit(harness.safety(harness.clock.now))

    queued = harness.module.outbox()
    assert [n.type for n in queued] == ["leak"]
    assert harness.module.snapshot(harness.clock.now)["queued_for_app"] == 1
    assert [n.type for n in harness.pusher.drain()] == ["leak"]
    assert harness.module.outbox() == []


def test_every_push_is_written_to_the_ledger(harness: Harness) -> None:
    """The audit trail and the cap's memory are the same rows, deliberately."""
    harness.clock.advance(60)
    harness.module.submit(harness.safety(harness.clock.now))
    harness.clock.advance(60)
    harness.module.submit(harness.financial(500.0, harness.clock.now))

    events = harness.store.events(PUSH_EVENT)
    assert [event["type"] for event in events] == ["leak", "slab_crossing"]
    assert [event["critical"] for event in events] == [True, False]


def test_channel_for_decides_without_delivering(harness: Harness) -> None:
    """The policy can be shown to a customer without anything happening."""
    channel, reason = harness.module.channel_for(harness.financial(500.0, START))
    assert channel is Channel.PUSH
    assert "threshold" in reason
    assert harness.pushes == []
    assert harness.module.pushes_this_month(START) == 0


# -------------------------------------------------------------- architecture


def test_notify_makes_no_network_call_and_never_actuates() -> None:
    """Read the module's own AST rather than trusting the docstring.

    Two claims are being checked. The first is that a notification policy
    cannot switch a load -- there is no legitimate reason for this file to
    command anything, and a policy that could actuate would be a second
    actuation path outside ``rules.py``. The second is that a push never leaves
    the house from here: outbound sync is ``cloud.py``'s job precisely because
    it must queue rather than block, and a socket opened on this path would put
    the alerting system behind the internet connection.
    """
    tree = ast.parse(inspect.getsource(notify_module))

    forbidden_calls = {"command", "send_command", "switch_command", "execute_service"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in forbidden_calls, (
                f"notify.py calls {node.func.attr}() -- the notification policy "
                "must not be able to switch anything"
            )

    network = {"socket", "http", "https", "urllib", "requests", "httpx", "aiohttp", "ssl"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [(node.module or "").split(".")[0]]
        else:
            continue
        for name in names:
            assert name not in network, f"notify.py imports {name}"
            assert name != "sim", "the hub must never import sim"


def test_notify_never_reads_wall_time() -> None:
    """Every instant comes from the injected clock, including the month boundary."""
    tree = ast.parse(inspect.getsource(notify_module))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in {"now", "utcnow", "today", "time", "sleep"}, (
                f"notify.py calls {node.func.attr}()"
            )


def test_notify_without_a_clock_refuses_rather_than_guessing() -> None:
    """An unregistered module has no clock, and must not reach for one."""
    module = NotifyModule()
    with pytest.raises(RuntimeError, match="clock"):
        module.submit(Alert(type="leak", tier=AlertTier.SAFETY, message="water"))
