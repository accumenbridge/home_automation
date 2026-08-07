"""The notification policy: what is allowed to interrupt a person, and how often.

Every alert in the hub arrives here. ``VeyvizAgent.raise_alert`` calls
:meth:`NotifyModule.submit` before it records anything, so a module that has
never heard of this file still cannot push a customer twice a week about their
fridge. That inversion is the whole design: the cap is not a rule modules are
asked to respect, it is a gate they cannot route around.

THE THREE TIERS AND THE ONE ESCAPE HATCH
----------------------------------------
:class:`~veyviz_agent.types.AlertTier` already says what each tier is for. The
part that needs writing down is how they map to channels, because two of the
three never push at all:

===============  ==========================================================
SAFETY           Pushed immediately, uncapped. A leak, a promise that has
                 stopped being kept. If it is not worth waking somebody at
                 3am it is not SAFETY, and nothing here second-guesses that
                 judgement -- a dismissal cannot silence it and the monthly
                 cap cannot swallow it.
FINANCIAL        The monthly report. Money is not an interruption: a slab
                 warning at 22:40 on a Tuesday helps nobody.
INFORMATIONAL    The in-app log. Never pushed, at any volume, for any reason.
===============  ==========================================================

So where do the "two non-critical pushes a month" come from? From exactly one
place: **the customer's own rupee threshold.** A household that has said "tell
me if something is going to cost me more than 300 rupees" has asked to be
interrupted, and honouring that is different from us deciding to interrupt them.
Even then it is capped at :data:`DEFAULT_MONTHLY_PUSH_CAP` a month, because a
threshold set once in an onboarding flow is not informed consent to be pinged
every week, and the alerts that must get through are the safety ones.

A site with no threshold set gets no non-critical pushes at all. That is the
default, and it is deliberately the quiet one.

WHY THE CAP IS COUNTED FROM DISK
--------------------------------
A hub that reboots on the 20th must not hand itself two fresh pushes for the
rest of the month, so the ledger is the store's event log rather than a counter
in memory: one ``notify.push`` event per delivery, counted over the calendar
month the alert itself falls in. A hub with no store falls back to an in-memory
list and says so in :meth:`snapshot`, because a cap that silently stopped being
enforced would be worse than one that was never claimed.

DISMISS WITH REASON
-------------------
"Not interested" is data. :meth:`dismiss` suppresses one *class* of alert -- the
appliance, not the tier -- records why, and then asks every module that can
rebaseline to do so, through a duck-typed ``rebaseline(alert_class, reason)``
hook. A customer who dismisses "the fridge is drawing more than it used to"
because they replaced the fridge should not be told again next Tuesday, and the
learned baseline they just invalidated should be thrown away rather than argued
with.

Dismissals do not apply to SAFETY. There is no user interface anywhere that
lets somebody turn off a leak alert, and there is no code path here either.

NO NETWORK CALLS
----------------
This module never opens a socket. A push leaves the house through ``cloud.py``,
which is outbound-only and queues, so the pusher injected here is a handoff and
not a request. The default :class:`InAppPusher` simply queues into
:attr:`NotifyModule.outbox` for the local app to collect over the LAN, which
means the local path works with the internet unplugged -- and that a test never
touches the network by accident.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Mapping, Optional, Protocol, Tuple

from veyviz_agent.types import Alert, AlertTier

_LOG = logging.getLogger("veyviz.notify")

__all__ = [
    "Channel",
    "Notification",
    "Pusher",
    "InAppPusher",
    "Dismissal",
    "NotifyModule",
    "DEFAULT_MONTHLY_PUSH_CAP",
    "DEFAULT_SAFETY_REPEAT_S",
    "PUSH_EVENT",
    "SUPPRESSED_EVENT",
    "DISMISSED_EVENT",
    "PUSH_FAILED_EVENT",
    "DISMISSALS_CONFIG_KEY",
    "THRESHOLD_CONFIG_KEY",
    "alert_class",
]

#: Non-critical pushes allowed per calendar month. Hard: there is no override
#: parameter that raises it at runtime and no tier that is exempt except
#: SAFETY. Two is not a tuning knob, it is the product promise -- an alerting
#: system nobody trusts is an alerting system nobody reads.
DEFAULT_MONTHLY_PUSH_CAP = 2

#: A SAFETY alert of the same type inside this window is logged but not pushed
#: again. Uncapped does not mean unthrottled: a leak sensor sitting in a puddle
#: republishes every few seconds, and forty identical pushes is how somebody
#: learns to swipe them away without reading. A *different* safety type always
#: pushes immediately, and the same type pushes again once the window passes,
#: because a condition that is still true after fifteen minutes is worse news
#: than it was at the start.
DEFAULT_SAFETY_REPEAT_S = 900.0

#: Event kinds written to the store. The push ledger is the cap's memory.
PUSH_EVENT = "notify.push"
PUSH_FAILED_EVENT = "notify.push_failed"
SUPPRESSED_EVENT = "notify.suppressed"
DISMISSED_EVENT = "notify.dismissed"

#: Config keys. Both survive a reboot, because both are things the customer
#: said rather than things the hub worked out.
DISMISSALS_CONFIG_KEY = "notify.dismissals"
THRESHOLD_CONFIG_KEY = "notify.rupee_threshold"


class Channel(str, Enum):
    """Where an accepted alert actually goes."""

    #: Interrupts the customer now. SAFETY, or a financial figure over a
    #: threshold they set themselves.
    PUSH = "push"
    #: Held for the monthly report. Money, which is never an interruption.
    REPORT = "report"
    #: In-app log only.
    LOG = "log"
    #: Not delivered at all: the customer dismissed this class.
    SUPPRESSED = "suppressed"


def alert_class(alert: Alert) -> str:
    """The dismissable class of an alert.

    Defaults to :attr:`Alert.type`, but a module may narrow it by setting
    ``detail["class"]``. ``vitals`` sets ``"appliance_wear:fridge"`` so that
    dismissing the fridge's wear alert does not also silence the geyser's --
    a customer saying "I know about the fridge" has not said anything about
    anything else, and treating one dismissal as consent to go quiet about a
    different appliance is how a monitoring product stops monitoring.
    """
    detail = getattr(alert, "detail", None) or {}
    value = detail.get("class")
    if value:
        return str(value)
    return str(alert.type)


@dataclass(frozen=True)
class Notification:
    """One delivery decision, with the reason for it attached.

    The reason is not decoration. "Why didn't I get told?" is the support call
    this module generates, and an answer of "policy" is not an answer.
    """

    at: datetime
    type: str
    tier: AlertTier
    channel: Channel
    message: str
    reason: str
    alert_class: str
    rupees: Optional[float] = None
    site: Optional[str] = None
    room: Optional[str] = None
    detail: Dict[str, Any] = field(default_factory=dict)

    @property
    def pushed(self) -> bool:
        return self.channel is Channel.PUSH

    def as_dict(self) -> Dict[str, Any]:
        return {
            "at": self.at,
            "type": self.type,
            "tier": self.tier.value,
            "channel": self.channel.value,
            "message": self.message,
            "reason": self.reason,
            "class": self.alert_class,
            "rupees": self.rupees,
            "site": self.site,
            "room": self.room,
            "detail": dict(self.detail),
        }


class Pusher(Protocol):
    """Something that can put a notification in front of a person.

    Implementations must not block and must not raise on a delivery failure --
    return False. A control path never waits on this and neither does an alert.
    """

    def send(self, notification: Notification) -> bool: ...


class InAppPusher:
    """The default sink: queue it for the app on the local network.

    No network call, by construction. The app holds a WebSocket to the hub over
    the LAN and drains this queue; a site with cloud relay configured injects a
    pusher that also hands the notification to ``cloud.py``, which queues it
    outbound and never blocks. Delivery to a phone that is elsewhere is the
    cloud's problem, and it is allowed to be slow. It is not allowed to be in
    the way.
    """

    def __init__(self) -> None:
        self.queue: List[Notification] = []

    def send(self, notification: Notification) -> bool:
        self.queue.append(notification)
        return True

    def drain(self) -> List[Notification]:
        """Hand over everything queued and forget it."""
        out = list(self.queue)
        self.queue.clear()
        return out


@dataclass(frozen=True)
class Dismissal:
    """A customer saying "stop telling me this", and why.

    Attributes:
        alert_class: what was dismissed. See :func:`alert_class`.
        reason: the customer's own words. Stored because a dismissal with a
            reason is a fact about the house -- "we replaced the fridge" --
            and a dismissal without one is just a silenced alarm.
        at: when they said it.
        rebaselined: whether a module acted on it by throwing away what it had
            learned.
    """

    alert_class: str
    reason: str
    at: Optional[datetime] = None
    rebaselined: bool = False

    def as_dict(self) -> Dict[str, Any]:
        return {
            "class": self.alert_class,
            "reason": self.reason,
            "at": self.at,
            "rebaselined": self.rebaselined,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "Dismissal":
        at = payload.get("at")
        return cls(
            alert_class=str(payload["class"]),
            reason=str(payload.get("reason") or ""),
            at=at if isinstance(at, datetime) else None,
            rebaselined=bool(payload.get("rebaselined", False)),
        )


def _month_bounds(at: datetime) -> Tuple[datetime, datetime]:
    """First instant of ``at``'s calendar month, and of the next one.

    Calendar months, in the site's own timezone, rather than a rolling
    thirty-day window: a customer counting "you've already sent me two this
    month" is counting the month on their wall, and a rolling window would make
    the third push arrive on a date they cannot predict.
    """
    start = at.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if start.month == 12:
        nxt = start.replace(year=start.year + 1, month=1)
    else:
        nxt = start.replace(month=start.month + 1)
    return start, nxt


def _rupees(value: Any) -> Optional[float]:
    """A rupee figure from an alert, or None when there is not one."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class NotifyModule:
    """The notification policy, as an agent module.

    Registered under the name ``"notify"``, which is the name
    :meth:`VeyvizAgent.raise_alert` looks for::

        agent.register("notify", NotifyModule(rupee_threshold=300.0))

    Args:
        cap: non-critical pushes allowed per calendar month.
        rupee_threshold: the customer's own "tell me if it costs more than
            this" figure, in rupees. ``None`` -- the default -- means no
            financial alert is ever pushed, only reported.
        pusher: where a push goes. Defaults to :class:`InAppPusher`.
        safety_repeat_s: window in which a repeat of the same SAFETY type is
            logged rather than pushed again.
        history_limit: notifications kept in memory for the app.
    """

    #: Injected by ``agent.register``.
    agent: Any = None

    def __init__(
        self,
        *,
        cap: int = DEFAULT_MONTHLY_PUSH_CAP,
        rupee_threshold: Optional[float] = None,
        pusher: Optional[Pusher] = None,
        safety_repeat_s: float = DEFAULT_SAFETY_REPEAT_S,
        history_limit: int = 500,
    ) -> None:
        if cap < 0:
            raise ValueError("the non-critical push cap cannot be negative")
        self.cap = int(cap)
        self.rupee_threshold: Optional[float] = (
            None if rupee_threshold is None else float(rupee_threshold)
        )
        self.pusher: Pusher = pusher or InAppPusher()
        self.safety_repeat_s = float(safety_repeat_s)
        self.history_limit = int(history_limit)

        self._dismissals: Dict[str, Dismissal] = {}
        #: Every delivery decision, newest last. What the app's log renders.
        self.history: List[Notification] = []
        #: Pushes this process has made. Only consulted as the cap's ledger
        #: when there is no store to count from.
        self._pushes: List[Notification] = []
        self._last_safety_push: Dict[str, datetime] = {}

    # -------------------------------------------------------------- assembly

    @classmethod
    def from_config(cls, config: Mapping[str, Any], **kwargs: Any) -> "NotifyModule":
        """Build from a site config.

        The shape, which is the hub's own::

            notify:
              cap: 2
              rupee_threshold: 300
              safety_repeat_s: 900

        ``cap`` is accepted so an install can make the hub *quieter*; a value
        above the default is refused, because the promise is a maximum and a
        config file is not entitled to raise it.
        """
        section: Mapping[str, Any] = dict(config.get("notify") or {})
        if section.get("cap") is not None:
            cap = int(section["cap"])
            if cap > DEFAULT_MONTHLY_PUSH_CAP:
                raise ValueError(
                    f"notify.cap of {cap} exceeds the hard cap of "
                    f"{DEFAULT_MONTHLY_PUSH_CAP} non-critical pushes a month. "
                    "The cap may be lowered by an install, never raised."
                )
            kwargs.setdefault("cap", cap)
        if section.get("rupee_threshold") is not None:
            kwargs.setdefault("rupee_threshold", float(section["rupee_threshold"]))
        if section.get("safety_repeat_s") is not None:
            kwargs.setdefault("safety_repeat_s", float(section["safety_repeat_s"]))
        return cls(**kwargs)

    # ------------------------------------------------------- module protocol

    def start(self) -> None:
        """Reload what the customer told us before the last reboot.

        Dismissals and the rupee threshold are the customer's own settings, so
        they come back from the store rather than from the config file the
        installer left behind.
        """
        store = self._store()
        if store is None:
            return
        stored = store.get_config(DISMISSALS_CONFIG_KEY, None)
        if isinstance(stored, dict):
            for key, payload in stored.items():
                if isinstance(payload, dict):
                    try:
                        self._dismissals[str(key)] = Dismissal.from_dict(payload)
                    except (KeyError, TypeError, ValueError):  # pragma: no cover
                        _LOG.warning("ignoring unreadable dismissal %r", key)
        threshold = store.get_config(THRESHOLD_CONFIG_KEY, "unset")
        if threshold != "unset":
            self.rupee_threshold = None if threshold is None else float(threshold)

    def stop(self) -> None:
        """Nothing to tear down: this module owns no timers.

        Deliberately so. A notification policy that needed a running clock
        would be a policy that stopped applying while the hub was busy.
        """

    # ------------------------------------------------------------ the gate

    def submit(self, alert: Alert) -> bool:
        """Decide what happens to one alert. **The cap lives here.**

        Called by :meth:`VeyvizAgent.raise_alert` for every alert the hub
        raises, which is what makes the cap unbypassable: a module cannot get
        an alert in front of a customer without coming through this method, and
        this method counts.

        Args:
            alert: the alert being raised. ``at`` is normally already stamped
                from the injected clock by ``raise_alert``.

        Returns:
            True if the alert is accepted into the record -- pushed, reported
            or logged -- and False only when the customer has dismissed this
            class. **A capped alert still returns True**: the cap governs
            interruption, not knowledge. Suppressing the record as well would
            hide a slab warning from the monthly report because two other
            things happened first, which is a different and worse failure.
        """
        now = self._when(alert)
        klass = alert_class(alert)
        channel, reason = self.channel_for(alert, now=now)

        notification = Notification(
            at=now,
            type=str(alert.type),
            tier=self._tier(alert),
            channel=channel,
            message=str(alert.message),
            reason=reason,
            alert_class=klass,
            rupees=_rupees(alert.rupees),
            site=alert.site,
            room=alert.room,
            detail=dict(getattr(alert, "detail", None) or {}),
        )

        if channel is Channel.SUPPRESSED:
            self._remember(notification)
            self._log_event(
                SUPPRESSED_EVENT,
                now,
                type=notification.type,
                alert_class=klass,
                reason=reason,
            )
            _LOG.info("suppressed %s: %s", notification.type, reason)
            return False

        # Recorded before delivery, and recorded whatever the channel was. The
        # monthly report is assembled from this table, so an alert that was
        # capped out of a push must still be in it.
        self._record_alert(alert, now)

        if channel is Channel.PUSH:
            notification = self._deliver(notification)

        self._remember(notification)
        return True

    def channel_for(
        self, alert: Alert, *, now: Optional[datetime] = None
    ) -> Tuple[Channel, str]:
        """Where this alert goes, and why. Pure: decides nothing, delivers nothing.

        Split out from :meth:`submit` so the policy can be tested and displayed
        without a delivery happening. :meth:`submit` is the only caller that
        acts on the answer.
        """
        at = now or self._when(alert)
        tier = self._tier(alert)
        klass = alert_class(alert)

        if tier is AlertTier.SAFETY:
            # Dismissals are not consulted, on purpose. See the module
            # docstring: there is no route by which a customer turns off a
            # leak alert, so there is no branch here that could.
            last = self._last_safety_push.get(str(alert.type))
            if last is not None and (at - last).total_seconds() < self.safety_repeat_s:
                return (
                    Channel.LOG,
                    f"repeat of the same safety alert within "
                    f"{self.safety_repeat_s:.0f}s -- already pushed",
                )
            return Channel.PUSH, "safety alerts are pushed immediately and uncapped"

        dismissal = self._dismissals.get(klass)
        if dismissal is not None:
            return (
                Channel.SUPPRESSED,
                f"dismissed by the customer: {dismissal.reason}"
                if dismissal.reason
                else "dismissed by the customer",
            )

        if tier is AlertTier.INFORMATIONAL:
            return Channel.LOG, "informational alerts are never pushed"

        # FINANCIAL from here down. The monthly report is the default and the
        # threshold is the only thing that moves it.
        if self.rupee_threshold is None:
            return (
                Channel.REPORT,
                "financial alerts go in the monthly report; no rupee threshold "
                "has been set for this house",
            )
        rupees = _rupees(alert.rupees)
        if rupees is None:
            # Rule 5. A threshold is a comparison, and there is nothing here to
            # compare -- so it goes in the report rather than being pushed on a
            # figure nobody computed.
            return (
                Channel.REPORT,
                "no rupee figure on the alert, so the customer's threshold "
                "cannot be applied",
            )
        if rupees < self.rupee_threshold:
            return (
                Channel.REPORT,
                f"Rs {rupees:.0f} is below the customer's Rs "
                f"{self.rupee_threshold:.0f} threshold",
            )
        remaining = self.budget_remaining(at)
        if remaining <= 0:
            return (
                Channel.REPORT,
                f"the {self.cap} non-critical pushes for "
                f"{at.strftime('%B %Y')} have already been used",
            )
        return (
            Channel.PUSH,
            f"Rs {rupees:.0f} is over the customer's Rs "
            f"{self.rupee_threshold:.0f} threshold ({remaining} of {self.cap} "
            "non-critical pushes left this month)",
        )

    # ------------------------------------------------------------ the ledger

    def pushes_this_month(self, now: Optional[datetime] = None) -> int:
        """Non-critical pushes already made in ``now``'s calendar month.

        Counted from the store's event log when there is one, so a reboot does
        not reset the budget. SAFETY pushes are not counted: they are not
        capped, and counting them would let a leak in the kitchen buy silence
        about the bill.
        """
        at = now or self._now()
        start, end = _month_bounds(at)
        store = self._store()
        if store is not None:
            events = store.events(PUSH_EVENT, since=start, until=end)
            return sum(1 for event in events if not event.get("critical", False))
        return sum(
            1
            for notification in self._pushes
            if notification.tier is not AlertTier.SAFETY
            and start <= notification.at < end
        )

    def budget_remaining(self, now: Optional[datetime] = None) -> int:
        """Non-critical pushes still available this calendar month."""
        return max(0, self.cap - self.pushes_this_month(now))

    # ---------------------------------------------------------- dismissals

    def dismiss(
        self,
        alert_class_name: str,
        reason: str,
        *,
        at: Optional[datetime] = None,
        rebaseline: bool = True,
    ) -> Dismissal:
        """Suppress one class of alert, and rebaseline whatever produced it.

        Args:
            alert_class_name: the class to silence -- see :func:`alert_class`.
            reason: the customer's own words, kept because it is a fact about
                the house and not merely a preference.
            at: when they said it; defaults to the injected clock.
            rebaseline: ask every module with a ``rebaseline`` hook to throw
                away what it learned about this class. A customer dismissing
                "the fridge is drawing more than it used to" with "we replaced
                the fridge" has invalidated the baseline, and keeping it would
                mean re-raising the same alert against a machine that no longer
                exists.

        Returns:
            The stored :class:`Dismissal`.
        """
        when = at or self._now()
        rebaselined = self._rebaseline(alert_class_name, reason) if rebaseline else False
        dismissal = Dismissal(
            alert_class=str(alert_class_name),
            reason=str(reason),
            at=when,
            rebaselined=rebaselined,
        )
        self._dismissals[dismissal.alert_class] = dismissal
        self._persist_dismissals()
        self._log_event(
            DISMISSED_EVENT,
            when,
            alert_class=dismissal.alert_class,
            reason=dismissal.reason,
            rebaselined=rebaselined,
        )
        _LOG.info("dismissed %s: %s", dismissal.alert_class, dismissal.reason)
        return dismissal

    def undismiss(self, alert_class_name: str) -> bool:
        """Un-silence a class. Returns whether it was silenced."""
        existing = self._dismissals.pop(str(alert_class_name), None)
        if existing is None:
            return False
        self._persist_dismissals()
        return True

    def dismissals(self) -> Dict[str, Dismissal]:
        """Every class the customer has dismissed, by class name."""
        return dict(self._dismissals)

    def is_dismissed(self, alert_class_name: str) -> bool:
        return str(alert_class_name) in self._dismissals

    def _rebaseline(self, alert_class_name: str, reason: str) -> bool:
        """Ask every module that can rebaseline to do so. Duck-typed on purpose.

        ``notify`` must not import ``vitals`` -- the arrow points the other way,
        and a notification policy that knew about appliances would grow to know
        about everything. A module that can act on a dismissal advertises a
        ``rebaseline(alert_class, reason)`` method and one that cannot simply
        does not have one.
        """
        modules = getattr(self.agent, "modules", None) or {}
        acted = False
        for name, module in modules.items():
            if module is self:
                continue
            hook = getattr(module, "rebaseline", None)
            if hook is None:
                continue
            try:
                result = hook(alert_class_name, reason)
            except Exception:  # pragma: no cover - a module must not break a dismissal
                _LOG.exception("module %s failed to rebaseline", name)
                continue
            if result:
                acted = True
        return acted

    # ------------------------------------------------------------- settings

    def set_rupee_threshold(self, rupees: Optional[float]) -> None:
        """Set the customer's "interrupt me above this" figure, durably.

        ``None`` turns non-critical pushing off entirely, which is the default
        and always available.
        """
        self.rupee_threshold = None if rupees is None else float(rupees)
        store = self._store()
        if store is not None:
            store.put_config(THRESHOLD_CONFIG_KEY, self.rupee_threshold)

    # ------------------------------------------------------------ reporting

    def pushed(self) -> List[Notification]:
        """Notifications this process pushed, oldest first."""
        return list(self._pushes)

    def outbox(self) -> List[Notification]:
        """Whatever the default in-app pusher is holding for the app.

        Empty when a different pusher was injected -- the queue belongs to the
        pusher, not to the policy.
        """
        queue = getattr(self.pusher, "queue", None)
        return list(queue) if queue is not None else []

    def monthly_report(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        """Everything the month's report needs, in rupees.

        FINANCIAL alerts are the body of it -- that is what "monthly report
        only" means -- with the informational log and the push ledger alongside
        so the customer can see both what happened and how little of it was
        allowed to interrupt them.
        """
        at = now or self._now()
        start, end = _month_bounds(at)
        store = self._store()
        if store is not None:
            financial = store.alerts(tier=AlertTier.FINANCIAL, since=start, until=end)
            informational = store.alerts(
                tier=AlertTier.INFORMATIONAL, since=start, until=end
            )
            safety = store.alerts(tier=AlertTier.SAFETY, since=start, until=end)
        else:
            financial = self._local_alerts(AlertTier.FINANCIAL, start, end)
            informational = self._local_alerts(AlertTier.INFORMATIONAL, start, end)
            safety = self._local_alerts(AlertTier.SAFETY, start, end)

        total = 0.0
        counted = 0
        for row in financial:
            value = _rupees(row.get("rupees"))
            if value is not None:
                total += value
                counted += 1
        return {
            "month": start.strftime("%Y-%m"),
            "from": start,
            "to": end,
            "financial": financial,
            "informational": informational,
            "safety": safety,
            # Only the alerts that carried a figure are summed, and how many
            # did is stated -- a total that quietly treated "unknown" as zero
            # would be a wrong number wearing a rupee sign.
            "rupees_total": round(total, 2) if counted else None,
            "rupees_from": counted,
            "rupees_unpriced": len(financial) - counted,
            "pushes_used": self.pushes_this_month(at),
            "pushes_allowed": self.cap,
            "rupee_threshold": self.rupee_threshold,
            "dismissals": {k: v.as_dict() for k, v in self._dismissals.items()},
        }

    def snapshot(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        """Current policy state, for the app and for diagnostics."""
        at = now or self._now()
        return {
            "cap": self.cap,
            "pushes_used": self.pushes_this_month(at),
            "pushes_remaining": self.budget_remaining(at),
            "rupee_threshold": self.rupee_threshold,
            "safety_repeat_s": self.safety_repeat_s,
            # Stated rather than assumed: a hub with no store counts the cap in
            # memory, and a reboot would forgive the month's pushes. Anybody
            # reading this page should know which of the two they have.
            "durable_ledger": self._store() is not None,
            "dismissals": {k: v.as_dict() for k, v in self._dismissals.items()},
            "queued_for_app": len(self.outbox()),
        }

    # -------------------------------------------------------------- plumbing

    def _deliver(self, notification: Notification) -> Notification:
        """Hand a push to the pusher and write it to the ledger.

        A pusher that fails does not consume budget: the customer was not
        interrupted, so nothing was spent. It is logged as a failure rather
        than retried, because a notification worth retrying for hours is one
        whose moment has passed.
        """
        try:
            delivered = bool(self.pusher.send(notification))
        except Exception:  # pragma: no cover - a bad pusher must not lose alerts
            _LOG.exception("pusher raised on %s", notification.type)
            delivered = False
        if not delivered:
            self._log_event(
                PUSH_FAILED_EVENT,
                notification.at,
                type=notification.type,
                alert_class=notification.alert_class,
            )
            return Notification(
                at=notification.at,
                type=notification.type,
                tier=notification.tier,
                channel=Channel.LOG,
                message=notification.message,
                reason="push delivery failed; kept in the in-app log",
                alert_class=notification.alert_class,
                rupees=notification.rupees,
                site=notification.site,
                room=notification.room,
                detail=notification.detail,
            )

        critical = notification.tier is AlertTier.SAFETY
        if critical:
            self._last_safety_push[notification.type] = notification.at
        self._pushes.append(notification)
        self._log_event(
            PUSH_EVENT,
            notification.at,
            type=notification.type,
            tier=notification.tier.value,
            alert_class=notification.alert_class,
            # The flag the cap counts on. Written per row rather than derived
            # from the tier at read time so that a future tier cannot silently
            # become uncapped by being unrecognised.
            critical=critical,
            rupees=notification.rupees,
        )
        return notification

    def _remember(self, notification: Notification) -> None:
        self.history.append(notification)
        if len(self.history) > self.history_limit:
            del self.history[: len(self.history) - self.history_limit]

    def _record_alert(self, alert: Alert, now: datetime) -> None:
        store = self._store()
        if store is None or not hasattr(store, "log_alert"):
            return
        try:
            store.log_alert(alert, at=now)
        except Exception:  # pragma: no cover - a full disk must not lose the alert
            _LOG.exception("could not store alert %s", alert.type)

    def _local_alerts(
        self, tier: AlertTier, start: datetime, end: datetime
    ) -> List[Dict[str, Any]]:
        """Month's alerts from memory, for a hub running without a store."""
        return [
            {
                "type": n.type,
                "tier": n.tier.value,
                "message": n.message,
                "at": n.at,
                "rupees": n.rupees,
                "room": n.room,
                "site": n.site,
            }
            for n in self.history
            if n.tier is tier
            and n.channel is not Channel.SUPPRESSED
            and start <= n.at < end
        ]

    def _persist_dismissals(self) -> None:
        store = self._store()
        if store is None:
            return
        store.put_config(
            DISMISSALS_CONFIG_KEY,
            {key: value.as_dict() for key, value in self._dismissals.items()},
        )

    def _log_event(self, kind: str, at: datetime, **fields: Any) -> None:
        store = self._store()
        if store is None or not hasattr(store, "log_event"):
            return
        try:
            store.log_event(kind, at, **fields)
        except Exception:  # pragma: no cover - diagnostics must not break policy
            _LOG.exception("could not log %s", kind)

    @staticmethod
    def _tier(alert: Alert) -> AlertTier:
        """The alert's tier, with anything unrecognised treated as the quiet one.

        An alert carrying a tier this build does not know about is not given
        the benefit of the doubt: unknown means INFORMATIONAL, so a rename in a
        future version cannot accidentally mint an uncapped push channel.
        """
        tier = alert.tier
        if isinstance(tier, AlertTier):
            return tier
        try:
            return AlertTier(str(tier))
        except ValueError:
            _LOG.warning("unknown alert tier %r treated as informational", tier)
            return AlertTier.INFORMATIONAL

    def _store(self) -> Any:
        return getattr(self.agent, "store", None)

    def _now(self) -> datetime:
        clock = getattr(self.agent, "clock", None)
        if clock is None:
            raise RuntimeError(
                "notify has no clock: register it on the agent before using it. "
                "It must never read wall time to fill in a timestamp."
            )
        return clock.now

    def _when(self, alert: Alert) -> datetime:
        return alert.at if alert.at is not None else self._now()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        threshold = (
            "none" if self.rupee_threshold is None else f"Rs{self.rupee_threshold:g}"
        )
        return (
            f"<NotifyModule cap={self.cap}/month threshold={threshold} "
            f"dismissed={len(self._dismissals)}>"
        )
