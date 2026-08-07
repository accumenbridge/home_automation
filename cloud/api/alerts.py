"""Alerts, and the chain of people who are told about them.

WHAT AN ALERT IS HERE
---------------------
A row that says a person has to be told something, plus the record of who was
told, through which channel, at what time, and whether it worked. It is never an
instruction: nothing in this module writes anything a house will read, because
the hub connects outbound only and control does not traverse the cloud. The
strongest thing the cloud can do about a burst pipe is wake somebody up.

THE ESCALATION CHAIN, AND WHY THE DELAY LIVES ON THE STEP
---------------------------------------------------------
An alert opens and the chain is *materialised* immediately into
``alert_notifications``: one row per step, each with a ``due_at`` of
``opened_at + after_s``. A dispatcher then sends whatever is due and not yet
sent. Two consequences, both deliberate:

* **Nothing is scheduled in memory.** A process that dies between the alert and
  the second step loses nothing -- the rows are in the database with their due
  times, and the next dispatcher run picks them up. An escalation chain that
  lives in a timer is an escalation chain that stops at the next deploy.
* **Acknowledging cancels the rest.** That is the whole meaning of escalation:
  the second person is called *because* the first did not answer. Cancellation
  is a state change on a row that stays in the table, so "we did not call the
  neighbour because the daughter acknowledged at 02:14" is answerable a year
  later.

WHEN NOBODY HAS CONFIGURED A CHAIN
----------------------------------
The dangerous answer is "then nobody is told", and it is dangerous because it is
silent -- the alert exists, the console shows it, and the customer learns about
the leak in the morning. So :func:`escalation_chain_for` falls back to the
people the *database* says are the customer: the users holding an ``owner`` or
``family`` grant that covers the hub. That fallback comes through
``role_assignments``, which means it inherits the time-window policy for free --
a guest whose weekend is over, or an owner whose grant was revoked, is not in
the chain, and no code here had to remember to check a date.

SEVERITY
--------
``info``, ``warning``, ``safety``, ``critical``. The hub's own vocabulary
(``safety`` / ``financial`` / ``informational``, from ``veyviz_agent.types``)
maps onto the first three; ``critical`` is the cloud's own tier for a failure of
the *service*, of which "we have stopped hearing from this house" is the only
one so far. A step may set ``min_severity`` so the integrator's 24h on-call
number is not rung about a fridge.

TENANCY
-------
The two app-facing routes take their session from ``cloud.api.auth.tenant_db``,
so the tenant of every query comes from the authenticated principal and from
nothing the client sent. Every statement in this module runs on a session
already bound to a tenant, and
every INSERT stamps ``tenant_id`` with ``veyviz_current_tenant()`` -- the
database's own idea of who is asking -- rather than with a value passed in from
the caller. There is therefore no tenant parameter anywhere below that a handler
could get wrong, and the reads carry no tenant predicate because the policy in
``050_events_alerts_heartbeat.sql`` is what applies it.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import (
    Any,
    Dict,
    Final,
    List,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
)
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from cloud.api.auth import Capability, Principal, requires, tenant_db

_LOG = logging.getLogger("veyviz.cloud.alerts")

__all__ = [
    "AlertRecord",
    "AlertView",
    "ChainStep",
    "CUSTOMER_ROLES",
    "Delivery",
    "FALLBACK_STEP_INTERVAL_S",
    "LoggingNotifier",
    "MAX_DELIVERY_ATTEMPTS",
    "MemoryNotifier",
    "Notifier",
    "SEVERITIES",
    "UnknownAlert",
    "UnknownHub",
    "acknowledge_alert",
    "default_notifier",
    "dispatch_due",
    "escalation_chain_for",
    "list_alerts",
    "notifications_for",
    "open_alert",
    "resolve_alert",
    "router",
    "set_default_notifier",
    "set_escalation_chain",
    "severity_at_least",
]

#: Ordered least to most urgent. The order is the comparison: a step with
#: ``min_severity = 'safety'`` is skipped for a ``warning``.
SEVERITIES: Final[Tuple[str, ...]] = ("info", "warning", "safety", "critical")
_SEVERITY_RANK: Final[Dict[str, int]] = {
    name: rank for rank, name in enumerate(SEVERITIES)
}

#: Channels the schema allows. ``push`` needs no address: the app registers the
#: device against the user, so a push step carries a ``user_id`` and no contact.
CHANNELS: Final[Tuple[str, ...]] = ("push", "sms", "voice", "email", "webhook")

#: Who counts as "the customer". Deliberately not ``caretaker``: paid help is
#: told about duties, not about the integrator's monitoring infrastructure, and
#: the heartbeat promise was made to the person who bought the system.
CUSTOMER_ROLES: Final[Tuple[str, ...]] = ("owner", "family")

#: Gap between the steps of the fallback chain. Five minutes: long enough that a
#: person reaching for their phone is not beaten to it by their own spouse's
#: notification, short enough that a leak is not left for an hour.
FALLBACK_STEP_INTERVAL_S: Final[int] = 300

#: Deliveries are retried this many times before the row is marked failed. The
#: chain does not wait for that: the next step's ``due_at`` arrives regardless of
#: how the previous one went, because "the SMS gateway is down" and "nobody
#: answered" are the same thing from the customer's side.
MAX_DELIVERY_ATTEMPTS: Final[int] = 3

#: How long a failed delivery waits before the dispatcher tries it again.
DELIVERY_RETRY_AFTER_S: Final[int] = 60


class UnknownHub(LookupError):
    """No hub with that id inside this tenant. Also what a foreign id looks like."""


class UnknownAlert(LookupError):
    """No alert with that id inside this tenant."""


def _utcnow() -> datetime:
    """The real instant.

    Unlike ``sim/`` and ``hub/``, the cloud *is* the real world's clock: an
    escalation step due at 02:14 is due at 02:14. Every public function here
    still takes ``now`` so that a test states the instant instead of waiting for
    it, and so a replay can be driven through history.
    """
    return datetime.now(timezone.utc)


def severity_at_least(severity: str, minimum: str) -> bool:
    """Is ``severity`` at or above ``minimum`` in the ordering above?"""
    return _SEVERITY_RANK.get(severity, 0) >= _SEVERITY_RANK.get(minimum, 0)


def _check_severity(severity: str) -> str:
    if severity not in _SEVERITY_RANK:
        raise ValueError(f"unknown severity {severity!r}; expected one of {SEVERITIES}")
    return severity


# ------------------------------------------------------------------ delivery


@dataclass(frozen=True)
class Delivery:
    """One attempt to put an alert in front of one person.

    Handed to a :class:`Notifier`. It carries no credential and no API key: a
    gateway's secret belongs to the gateway's own configuration, never to a
    value that is built per alert and logged when it fails.
    """

    notification_id: UUID
    alert_id: UUID
    tenant_id: UUID
    hub_id: UUID
    position: int
    channel: str
    to_customer: bool
    severity: str
    kind: str
    summary: str
    user_id: Optional[UUID] = None
    contact: Optional[str] = None
    detail: Mapping[str, Any] = field(default_factory=dict)

    @property
    def body(self) -> str:
        return self.summary


class Notifier(Protocol):
    """Whatever actually rings a phone.

    Implementations may block; they are called from a dispatcher, never from an
    ingest request handler that a hub is waiting on. They return ``False`` for a
    delivery failure rather than raising -- but a raise is caught and treated as
    a failure too, because a gateway client library that throws on a 502 must not
    take the rest of an escalation chain down with it.
    """

    def deliver(self, delivery: Delivery) -> bool: ...


class MemoryNotifier:
    """Records deliveries instead of sending them.

    Not only a test double: an integrator evaluating the product runs one of
    these so that the escalation chain is exercised end to end without a
    customer's phone ringing during a demo.
    """

    def __init__(self, *, accepting: bool = True) -> None:
        self.accepting = bool(accepting)
        self.delivered: List[Delivery] = []

    def deliver(self, delivery: Delivery) -> bool:
        if not self.accepting:
            return False
        self.delivered.append(delivery)
        return True

    def to_customer(self) -> List[Delivery]:
        """Just the deliveries that reached the customer, not the integrator."""
        return [delivery for delivery in self.delivered if delivery.to_customer]

    def clear(self) -> None:
        self.delivered.clear()


class LoggingNotifier:
    """The default. Writes the delivery to the log and reports success.

    A deployment wires a real gateway in with :func:`set_default_notifier`. This
    one exists so that a service which has not been wired up yet fails *visibly*
    -- there is a log line per alert with the recipient in it -- rather than
    silently dropping the one notification the customer was promised.
    """

    def deliver(self, delivery: Delivery) -> bool:
        _LOG.warning(
            "no notification gateway configured; %s alert %s for hub %s would have "
            "gone to %s via %s: %s",
            delivery.severity,
            delivery.kind,
            delivery.hub_id,
            delivery.contact or delivery.user_id,
            delivery.channel,
            delivery.summary,
        )
        return True


_default_notifier: Notifier = LoggingNotifier()


def set_default_notifier(notifier: Notifier) -> None:
    """Install the gateway every dispatcher uses when not given one."""
    global _default_notifier
    _default_notifier = notifier


def default_notifier() -> Notifier:
    return _default_notifier


# ------------------------------------------------------------------- records


@dataclass(frozen=True)
class AlertRecord:
    """The outcome of :func:`open_alert`.

    ``created`` is the interesting field: ``False`` means an alert with the same
    dedupe key was already live on this hub, which is the difference between one
    notification and one per sweep for a week.
    """

    id: UUID
    hub_id: UUID
    kind: str
    severity: str
    status: str
    dedupe_key: str
    created: bool
    notifications: int = 0


@dataclass(frozen=True)
class ChainStep:
    """One rung of an escalation chain, resolved against real people."""

    position: int
    after_s: int
    channel: str
    to_customer: bool
    user_id: Optional[UUID] = None
    contact: Optional[str] = None
    min_severity: str = "info"


@dataclass(frozen=True)
class AlertView:
    """An alert as the console and the app read it."""

    id: UUID
    hub_id: UUID
    kind: str
    severity: str
    status: str
    summary: str
    detail: Mapping[str, Any]
    opened_at: datetime
    acknowledged_at: Optional[datetime]
    resolved_at: Optional[datetime]


# ------------------------------------------------------------------- the chain


def set_escalation_chain(
    session: Session,
    steps: Sequence[Mapping[str, Any]],
    *,
    site_id: Optional[UUID] = None,
) -> List[UUID]:
    """Replace the chain for one site, or the tenant default when ``site_id`` is None.

    Replace rather than append: an escalation chain is a list somebody reads top
    to bottom during an incident, and an API that could only add to it would
    accumulate the phone number of every technician who ever worked there.

    Each mapping may carry ``after_s``, ``channel``, ``user_id``, ``contact``,
    ``min_severity``, ``is_customer`` and ``note``. Position is the order of the
    sequence, so the caller cannot number two steps the same.
    """
    session.execute(
        text(
            "DELETE FROM escalation_steps "
            "WHERE site_id IS NOT DISTINCT FROM CAST(:site_id AS uuid)"
        ),
        {"site_id": site_id},
    )
    created: List[UUID] = []
    for position, step in enumerate(steps, start=1):
        channel = str(step.get("channel", "push"))
        if channel not in CHANNELS:
            raise ValueError(f"unknown channel {channel!r}; expected one of {CHANNELS}")
        row = session.execute(
            text(
                """
                INSERT INTO escalation_steps
                    (tenant_id, site_id, position, after_s, channel, user_id,
                     contact, min_severity, is_customer, note)
                VALUES
                    (veyviz_current_tenant(), :site_id, :position, :after_s,
                     :channel, :user_id, :contact, :min_severity, :is_customer,
                     :note)
                RETURNING id
                """
            ),
            {
                "site_id": site_id,
                "position": position,
                "after_s": int(step.get("after_s", 0)),
                "channel": channel,
                "user_id": step.get("user_id"),
                "contact": step.get("contact"),
                "min_severity": _check_severity(str(step.get("min_severity", "info"))),
                "is_customer": bool(step.get("is_customer", False)),
                "note": step.get("note"),
            },
        ).one()
        created.append(row[0])
    return created


def escalation_chain_for(
    session: Session, *, hub_id: UUID, severity: str = "warning"
) -> List[ChainStep]:
    """Who gets told about a ``severity`` alert on this hub, in order.

    Most specific wins: the site's own chain, else the tenant's default chain,
    else -- and this is the branch that matters -- the customer, derived from
    role assignments. There is no fourth branch that returns an empty list
    quietly; if even that finds nobody, the caller logs it as the configuration
    failure it is.
    """
    _check_severity(severity)
    site_id = _site_of_hub(session, hub_id)

    for scope in (site_id, None):
        rows = session.execute(
            text(
                """
                SELECT s.position, s.after_s, s.channel, s.user_id, s.contact,
                       s.min_severity, s.is_customer, u.phone, u.email
                  FROM escalation_steps s
                  LEFT JOIN users u ON u.id = s.user_id
                 WHERE s.site_id IS NOT DISTINCT FROM CAST(:site_id AS uuid)
                 ORDER BY s.position
                """
            ),
            {"site_id": scope},
        ).all()
        if not rows:
            continue
        chain: List[ChainStep] = []
        for row in rows:
            if not severity_at_least(severity, str(row.min_severity)):
                continue
            chain.append(
                ChainStep(
                    position=len(chain) + 1,
                    after_s=int(row.after_s),
                    channel=str(row.channel),
                    to_customer=bool(row.is_customer),
                    user_id=row.user_id,
                    contact=row.contact or _address_for(row.channel, row.phone, row.email),
                    min_severity=str(row.min_severity),
                )
            )
        if chain:
            return chain

    return _customer_chain(session, hub_id=hub_id, site_id=site_id)


def _address_for(
    channel: str, phone: Optional[str], email: Optional[str]
) -> Optional[str]:
    """The address a channel actually uses, or None when the channel is push.

    Push needs no address here: the device token belongs to the app's own
    registration and putting it in this row would mean a stale token stored in
    two places.
    """
    if channel in ("sms", "voice"):
        return phone
    if channel == "email":
        return email
    return None


def _customer_chain(
    session: Session, *, hub_id: UUID, site_id: UUID
) -> List[ChainStep]:
    """The fallback: everyone the database says is this house's customer.

    The join goes through ``role_assignments``, so the time window is applied by
    the policy rather than by a predicate here -- an expired or revoked grant is
    not a row this query can see, and therefore not a phone this system can ring.
    Owners first, then family, oldest grant first, so the chain is stable between
    two alerts a minute apart.
    """
    rows = session.execute(
        text(
            """
            SELECT DISTINCT ON (u.id)
                   u.id AS user_id, u.phone, u.email,
                   ra.role::text AS role, ra.created_at
              FROM role_assignments ra
              JOIN users u ON u.id = ra.user_id
              JOIN hubs h ON h.id = :hub_id
              JOIN sites s ON s.id = h.site_id
             WHERE ra.role::text = ANY(CAST(:roles AS text[]))
               AND u.is_active
               AND (
                     ra.scope_type = 'tenant'
                  OR (ra.scope_type = 'site' AND ra.scope_id = h.site_id)
                  OR (ra.scope_type = 'hub' AND ra.scope_id = h.id)
                  OR (ra.scope_type = 'account' AND ra.scope_id = s.account_id)
               )
             ORDER BY u.id, (ra.role::text = 'owner') DESC, ra.created_at
            """
        ),
        {"hub_id": hub_id, "roles": list(CUSTOMER_ROLES)},
    ).all()

    ordered = sorted(
        rows,
        key=lambda row: (CUSTOMER_ROLES.index(row.role), row.created_at, str(row.user_id)),
    )
    chain: List[ChainStep] = []
    for index, row in enumerate(ordered):
        chain.append(
            ChainStep(
                position=index + 1,
                after_s=index * FALLBACK_STEP_INTERVAL_S,
                channel="push",
                to_customer=True,
                user_id=row.user_id,
                contact=None,
                min_severity="info",
            )
        )
    return chain


def _site_of_hub(session: Session, hub_id: UUID) -> UUID:
    """The hub's site, and the check that the hub is ours at all.

    A hub id belonging to another integrator is invisible to this query -- the
    policy, not a predicate -- so it raises :class:`UnknownHub` exactly as a
    made-up id does. The two are indistinguishable from outside on purpose.
    """
    row = session.execute(
        text("SELECT site_id FROM hubs WHERE id = :hub_id"), {"hub_id": hub_id}
    ).first()
    if row is None:
        raise UnknownHub(f"no hub {hub_id} in this tenant")
    return row.site_id


# -------------------------------------------------------------- opening alerts


def open_alert(
    session: Session,
    *,
    hub_id: UUID,
    kind: str,
    summary: str,
    severity: str = "warning",
    detail: Optional[Mapping[str, Any]] = None,
    dedupe_key: Optional[str] = None,
    event_id: Optional[UUID] = None,
    now: Optional[datetime] = None,
) -> AlertRecord:
    """Open an alert and materialise its escalation chain.

    Idempotent on ``(hub, dedupe_key)`` while the alert is live: the partial
    unique index in the migration is what enforces it, so two dispatchers racing
    on the same condition produce one alert and one chain rather than two of
    each. The second caller gets ``created=False`` and the existing id.

    Raises:
        UnknownHub: the hub is not in this tenant -- including when it is in
            somebody else's.
    """
    _check_severity(severity)
    at = now or _utcnow()
    key = dedupe_key or kind
    site_id = _site_of_hub(session, hub_id)  # existence check, and the chain's scope

    row = session.execute(
        text(
            """
            INSERT INTO alerts
                (tenant_id, hub_id, event_id, kind, severity, summary, detail,
                 status, dedupe_key, opened_at, created_at, updated_at)
            VALUES
                (veyviz_current_tenant(), :hub_id, :event_id, :kind, :severity,
                 :summary, CAST(:detail AS jsonb), 'open', :dedupe_key, :at,
                 :at, :at)
            ON CONFLICT (tenant_id, hub_id, dedupe_key) WHERE status <> 'resolved'
            DO NOTHING
            RETURNING id
            """
        ),
        {
            "hub_id": hub_id,
            "event_id": event_id,
            "kind": kind,
            "severity": severity,
            "summary": summary,
            "detail": json.dumps(dict(detail or {}), default=str),
            "dedupe_key": key,
            "at": at,
        },
    ).first()

    if row is None:
        existing = session.execute(
            text(
                "SELECT id, kind, severity, status FROM alerts "
                "WHERE hub_id = :hub_id AND dedupe_key = :dedupe_key "
                "AND status <> 'resolved'"
            ),
            {"hub_id": hub_id, "dedupe_key": key},
        ).one()
        return AlertRecord(
            id=existing.id,
            hub_id=hub_id,
            kind=str(existing.kind),
            severity=str(existing.severity),
            status=str(existing.status),
            dedupe_key=key,
            created=False,
        )

    alert_id: UUID = row.id
    planned = _materialise_chain(
        session, alert_id=alert_id, hub_id=hub_id, severity=severity, opened_at=at
    )
    if planned == 0:
        # Loud, because this is the failure the whole module exists to avoid: an
        # alert that exists and reaches nobody. The row is still there for the
        # console, and the sweep will not raise it twice.
        _LOG.error(
            "alert %s (%s, %s) on hub %s has no escalation chain and nobody will "
            "be told; site %s has no steps and the account has no active owner",
            alert_id,
            kind,
            severity,
            hub_id,
            site_id,
        )
    return AlertRecord(
        id=alert_id,
        hub_id=hub_id,
        kind=kind,
        severity=severity,
        status="open",
        dedupe_key=key,
        created=True,
        notifications=planned,
    )


def _materialise_chain(
    session: Session,
    *,
    alert_id: UUID,
    hub_id: UUID,
    severity: str,
    opened_at: datetime,
) -> int:
    """Write one ``alert_notifications`` row per step, with its due time.

    Snapshotting the target here rather than joining the chain at send time is
    what makes the table evidence: it keeps saying who we tried to reach after
    somebody edits the chain, and a support call six months later is exactly
    when that question gets asked.
    """
    steps = escalation_chain_for(session, hub_id=hub_id, severity=severity)
    for step in steps:
        session.execute(
            text(
                """
                INSERT INTO alert_notifications
                    (tenant_id, alert_id, position, channel, user_id, contact,
                     to_customer, due_at, state, created_at)
                VALUES
                    (veyviz_current_tenant(), :alert_id, :position, :channel,
                     :user_id, :contact, :to_customer, :due_at, 'pending', :now)
                """
            ),
            {
                "alert_id": alert_id,
                "position": step.position,
                "channel": step.channel,
                "user_id": step.user_id,
                "contact": step.contact,
                "to_customer": step.to_customer,
                "due_at": opened_at + timedelta(seconds=step.after_s),
                "now": opened_at,
            },
        )
    return len(steps)


# ---------------------------------------------------------------- dispatching


def dispatch_due(
    session: Session,
    *,
    now: Optional[datetime] = None,
    notifier: Optional[Notifier] = None,
    limit: int = 200,
) -> List[Delivery]:
    """Send every notification that is due, and record what happened.

    Only for alerts still ``open``: acknowledging cancels the pending rows, and
    this second check closes the window between the two. ``SKIP LOCKED`` means
    two dispatchers on two machines split the work instead of sending the same
    SMS twice.

    A failure is not the end of the chain. The row is retried up to
    :data:`MAX_DELIVERY_ATTEMPTS` and then marked failed, while the *next* step
    keeps its own due time -- from the customer's side "the gateway was down" and
    "nobody picked up" are the same event, and both should reach the next person.
    """
    at = now or _utcnow()
    gateway = notifier or default_notifier()
    rows = session.execute(
        text(
            """
            SELECT n.id, n.alert_id, n.tenant_id, n.position, n.channel,
                   n.user_id, n.contact, n.to_customer, n.attempts,
                   a.hub_id, a.kind, a.severity, a.summary, a.detail
              FROM alert_notifications n
              JOIN alerts a
                ON a.id = n.alert_id AND a.tenant_id = n.tenant_id
             WHERE n.state = 'pending'
               AND n.due_at <= :now
               AND a.status = 'open'
             ORDER BY n.due_at, n.position
             LIMIT :limit
             FOR UPDATE OF n SKIP LOCKED
            """
        ),
        {"now": at, "limit": limit},
    ).all()

    sent: List[Delivery] = []
    for row in rows:
        delivery = Delivery(
            notification_id=row.id,
            alert_id=row.alert_id,
            tenant_id=row.tenant_id,
            hub_id=row.hub_id,
            position=int(row.position),
            channel=str(row.channel),
            to_customer=bool(row.to_customer),
            severity=str(row.severity),
            kind=str(row.kind),
            summary=str(row.summary),
            user_id=row.user_id,
            contact=row.contact,
            detail=dict(row.detail or {}),
        )
        error: Optional[str] = None
        try:
            accepted = bool(gateway.deliver(delivery))
        except Exception as exc:  # a gateway client must not break the chain
            accepted = False
            error = f"{type(exc).__name__}: {exc}"
            _LOG.exception("notification gateway raised for alert %s", row.alert_id)
        else:
            if not accepted:
                error = "the gateway declined the delivery"

        attempts = int(row.attempts) + 1
        if accepted:
            session.execute(
                text(
                    "UPDATE alert_notifications SET state = 'sent', sent_at = :now, "
                    "attempts = :attempts, last_error = NULL WHERE id = :id"
                ),
                {"now": at, "attempts": attempts, "id": row.id},
            )
            sent.append(delivery)
        elif attempts >= MAX_DELIVERY_ATTEMPTS:
            session.execute(
                text(
                    "UPDATE alert_notifications SET state = 'failed', "
                    "attempts = :attempts, last_error = :error WHERE id = :id"
                ),
                {"attempts": attempts, "error": error, "id": row.id},
            )
        else:
            session.execute(
                text(
                    "UPDATE alert_notifications SET attempts = :attempts, "
                    "last_error = :error, due_at = :due WHERE id = :id"
                ),
                {
                    "attempts": attempts,
                    "error": error,
                    "due": at + timedelta(seconds=DELIVERY_RETRY_AFTER_S),
                    "id": row.id,
                },
            )
    return sent


# ------------------------------------------------------- acknowledge / resolve


def acknowledge_alert(
    session: Session,
    alert_id: UUID,
    *,
    user_id: Optional[UUID] = None,
    now: Optional[datetime] = None,
) -> bool:
    """A person says they have seen it. Stops the escalation.

    Returns False when the alert was already acknowledged or resolved, so a
    double tap in the app is not an error -- and so the caller can tell the
    difference between "you stopped the chain" and "somebody else already had".
    """
    at = now or _utcnow()
    result = session.execute(
        text(
            "UPDATE alerts SET status = 'acknowledged', acknowledged_at = :now, "
            "acknowledged_by = :user_id, updated_at = :now "
            "WHERE id = :id AND status = 'open'"
        ),
        {"now": at, "user_id": user_id, "id": alert_id},
    )
    if result.rowcount == 0:
        exists = session.execute(
            text("SELECT 1 FROM alerts WHERE id = :id"), {"id": alert_id}
        ).first()
        if exists is None:
            raise UnknownAlert(f"no alert {alert_id} in this tenant")
        return False
    _cancel_pending(session, alert_id)
    return True


def resolve_alert(
    session: Session,
    alert_id: UUID,
    *,
    resolution: Optional[str] = None,
    now: Optional[datetime] = None,
    notifier: Optional[Notifier] = None,
    tell_the_people_we_told: bool = False,
) -> List[Delivery]:
    """Close an alert, and optionally tell whoever was told it had opened.

    ``tell_the_people_we_told`` exists for exactly one case, and it is the case
    this whole subsystem is about: we told the customer that monitoring was down,
    so when it comes back the same people have to hear that too. Anything less
    leaves a customer believing their house is unwatched, which is the same
    silence the alert existed to break, just pointed the other way.

    Nobody new is contacted: the recipients are read from the notifications that
    were actually *sent*, so an escalation step that never fired does not get a
    "resolved" message for an alert it never heard about.
    """
    at = now or _utcnow()
    row = session.execute(
        text(
            "UPDATE alerts SET status = 'resolved', resolved_at = :now, "
            "resolution = :resolution, updated_at = :now "
            "WHERE id = :id AND status <> 'resolved' "
            "RETURNING hub_id, kind, severity, summary, detail"
        ),
        {"now": at, "resolution": resolution, "id": alert_id},
    ).first()
    if row is None:
        return []
    _cancel_pending(session, alert_id)
    if not tell_the_people_we_told:
        return []

    gateway = notifier or default_notifier()
    told = session.execute(
        text(
            "SELECT id, tenant_id, position, channel, user_id, contact, to_customer "
            "FROM alert_notifications WHERE alert_id = :id AND state = 'sent' "
            "ORDER BY position"
        ),
        {"id": alert_id},
    ).all()
    delivered: List[Delivery] = []
    for notification in told:
        delivery = Delivery(
            notification_id=notification.id,
            alert_id=alert_id,
            tenant_id=notification.tenant_id,
            hub_id=row.hub_id,
            position=int(notification.position),
            channel=str(notification.channel),
            to_customer=bool(notification.to_customer),
            severity="info",
            kind=f"{row.kind}.resolved",
            summary=resolution or f"Resolved: {row.summary}",
            user_id=notification.user_id,
            contact=notification.contact,
            detail=dict(row.detail or {}),
        )
        try:
            if gateway.deliver(delivery):
                delivered.append(delivery)
        except Exception:  # pragma: no cover - a gateway must not break a resolve
            _LOG.exception("could not deliver the resolution of alert %s", alert_id)
    return delivered


def _cancel_pending(session: Session, alert_id: UUID) -> int:
    """Cancel the rest of the chain. The rows stay: they are the audit trail."""
    result = session.execute(
        text(
            "UPDATE alert_notifications SET state = 'cancelled' "
            "WHERE alert_id = :id AND state = 'pending'"
        ),
        {"id": alert_id},
    )
    return int(result.rowcount)


# ------------------------------------------------------------------- reading


def list_alerts(
    session: Session,
    *,
    hub_id: Optional[UUID] = None,
    include_resolved: bool = False,
    limit: int = 100,
) -> List[AlertView]:
    """This tenant's alerts, newest first. No tenant predicate: see the policy."""
    rows = session.execute(
        text(
            """
            SELECT id, hub_id, kind, severity, status, summary, detail,
                   opened_at, acknowledged_at, resolved_at
              FROM alerts
             WHERE (CAST(:hub_id AS uuid) IS NULL OR hub_id = CAST(:hub_id AS uuid))
               AND (CAST(:include_resolved AS boolean) OR status <> 'resolved')
             ORDER BY opened_at DESC
             LIMIT :limit
            """
        ),
        {"hub_id": hub_id, "include_resolved": include_resolved, "limit": limit},
    ).all()
    return [
        AlertView(
            id=row.id,
            hub_id=row.hub_id,
            kind=str(row.kind),
            severity=str(row.severity),
            status=str(row.status),
            summary=str(row.summary),
            detail=dict(row.detail or {}),
            opened_at=row.opened_at,
            acknowledged_at=row.acknowledged_at,
            resolved_at=row.resolved_at,
        )
        for row in rows
    ]


def notifications_for(session: Session, alert_id: UUID) -> List[Dict[str, Any]]:
    """The materialised chain of one alert, in order. The evidence."""
    rows = session.execute(
        text(
            "SELECT position, channel, user_id, contact, to_customer, due_at, "
            "state, attempts, sent_at, last_error FROM alert_notifications "
            "WHERE alert_id = :id ORDER BY position"
        ),
        {"id": alert_id},
    ).all()
    return [dict(row._mapping) for row in rows]


# ------------------------------------------------------------------ the API
#
# Read and acknowledge. There is deliberately no endpoint here that creates an
# alert from outside: alerts are opened by ingest (something the house reported)
# and by the heartbeat sweep (something the house stopped reporting), and an
# externally creatable alert would be a way to make somebody's phone ring.


# Identity comes from ``cloud.api.auth`` and from nowhere else in this file.
# ``current_principal`` resolves the caller from a signed token and re-reads
# their grants on every request -- which is what makes a revoked or expired grant
# take effect immediately -- and ``tenant_db`` hands back a session bound to that
# principal's tenant. No route below reads a tenant from a path parameter, a
# query string or a header, because there is no code here that could.
#
# ``READ_TENANT`` is the capability that gates both routes. A Guest and a
# Caretaker hold nothing, so neither can read a household's alert history: a
# weekend visitor being able to enumerate what has gone wrong in the house is not
# something the person who let them in agreed to.
_reader = requires(Capability.READ_TENANT)


class AlertOut(BaseModel):
    """An alert as the app renders it. Nothing here is an instruction."""

    id: UUID
    hub_id: UUID
    kind: str
    severity: str
    status: str
    summary: str
    detail: Dict[str, Any] = Field(default_factory=dict)
    opened_at: datetime
    acknowledged_at: Optional[datetime] = None
    resolved_at: Optional[datetime] = None


class AcknowledgeIn(BaseModel):
    """Optional note from the person acknowledging."""

    note: Optional[str] = None


router = APIRouter(prefix="/v1", tags=["alerts"])


@router.get("/alerts", response_model=List[AlertOut])
def read_alerts(
    hub_id: Optional[UUID] = None,
    include_resolved: bool = False,
    limit: int = 100,
    principal: Principal = Depends(_reader),
    session: Session = Depends(tenant_db),
) -> List[AlertOut]:
    """This tenant's alerts.

    ``hub_id`` narrows the list and cannot widen it: a hub belonging to another
    integrator simply matches nothing, because the row is not visible to this
    session at all.
    """
    return [
        AlertOut(**vars(view))
        for view in list_alerts(
            session,
            hub_id=hub_id,
            include_resolved=include_resolved,
            limit=max(1, min(limit, 500)),
        )
    ]


@router.post("/alerts/{alert_id}/acknowledge", response_model=AlertOut)
def acknowledge(
    alert_id: UUID,
    body: Optional[AcknowledgeIn] = None,
    principal: Principal = Depends(_reader),
    session: Session = Depends(tenant_db),
) -> AlertOut:
    """Stop the escalation: a person has seen this.

    Acknowledging an alert that is already acknowledged is not an error -- two
    family members tapping the same notification is normal -- so the response is
    the alert's state either way.
    """
    try:
        acknowledge_alert(session, alert_id, user_id=principal.user_id)
    except UnknownAlert as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="no such alert"
        ) from exc
    if body is not None and body.note:
        # Into `detail`, not into `resolution`: "I am on my way" is not a
        # statement that the leak has been dealt with, and a column that
        # conflated the two would make the alert history unreadable.
        session.execute(
            text(
                "UPDATE alerts SET detail = detail || "
                "jsonb_build_object('acknowledgement_note', CAST(:note AS text)) "
                "WHERE id = :id"
            ),
            {"note": body.note, "id": alert_id},
        )
    views = list_alerts(session, include_resolved=True, limit=500)
    for view in views:
        if view.id == alert_id:
            return AlertOut(**vars(view))
    raise HTTPException(  # pragma: no cover - the row was found a moment ago
        status_code=status.HTTP_404_NOT_FOUND, detail="no such alert"
    )
